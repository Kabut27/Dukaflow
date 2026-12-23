from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import requests

from app.txid import normalize_binance_txid

logger = logging.getLogger(__name__)

BINANCE_BASE_URL = "https://api.binance.com"

PAY_PAGE_LIMIT = 100        # Binance Pay history page size (API maximum)
DEPOSIT_PAGE_LIMIT = 1000   # deposit history page size (API maximum)
MAX_PAGES = 10


@dataclass(frozen=True)
class IncomingTx:
    tx_uid: str          # Globally unique: "PAY:<id>" or "CHAIN:<canonical txid>"
    raw_tx_id: str       # Displayable TX ID
    source: str          # "BINANCE_PAY" | "BEP20"
    amount: Decimal      # Received USDT amount
    timestamp_ms: int    # Milliseconds epoch
    sender_info: str = ""
    address: str = ""            # Deposit address (on-chain only)
    status: int = 1              # Deposit status: 0 pending, 6 credited, 1 success
    transfer_type: int = 0       # 0 external, 1 Binance internal transfer
    payer_ids: tuple[str, ...] = ()   # Binance Pay: every id the payer is known by
    alt_ids: tuple[str, ...] = ()     # Binance Pay: other ids a customer may copy (order id, ...)
    canonical_id: str = ""       # On-chain: canonical txid key (see app.txid)
    note: str = ""               # Binance Pay: optional payment note/remark


class BinanceAPIError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class BinanceRateLimited(BinanceAPIError):
    """Binance asked us to slow down (HTTP 429 / 418)."""


class BinanceClient:
    """Thread-safe Read-Only Binance Personal Account API client.

    All network methods are synchronous and must be executed via `asyncio.to_thread`.
    Shared state (`_time_offset_ms`, `_blocked_until`) is guarded by a lock and every worker
    thread gets its OWN `requests.Session` (a Session is not safe to share between threads).
    """

    def __init__(self, api_key: str, api_secret: str, timeout: int = 15) -> None:
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip().encode("utf-8")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._time_offset_ms: int = 0
        self._blocked_until: float = 0.0
        self._used_weight_1m: int | None = None
        self._sessions: list[requests.Session] = []
        self._local = threading.local()
        self._cred_version: int = 0

    def get_used_weight_1m(self) -> int | None:
        with self._lock:
            return self._used_weight_1m

    def close(self) -> None:
        with self._lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ internals
    def update_credentials(self, api_key: str, api_secret: str) -> None:
        with self._lock:
            self.api_key = (api_key or "").strip()
            self.api_secret = (api_secret or "").strip().encode("utf-8")
            self._cred_version += 1

    def _creds_snapshot(self) -> tuple[str, bytes, int]:
        with self._lock:
            return self.api_key, self.api_secret, self._cred_version

    def _session(self, api_key: str | None = None, cred_ver: int | None = None) -> requests.Session:
        if api_key is None or cred_ver is None:
            api_key, _, cred_ver = self._creds_snapshot()
        sess = getattr(self._local, "session", None)
        ver = getattr(self._local, "cred_version", -1)
        if sess is None or ver != cred_ver:
            if sess is not None:
                try:
                    sess.close()
                except Exception:  # noqa: BLE001
                    pass
            sess = requests.Session()
            sess.max_redirects = 0
            sess.headers.update({"X-MBX-APIKEY": api_key})
            with self._lock:
                self._sessions.append(sess)
            self._local.session = sess
            self._local.cred_version = cred_ver
        return sess

    def test_connection(self) -> tuple[bool, str]:
        api_key, api_secret, _ = self._creds_snapshot()
        if not api_key or not api_secret:
            return False, "Binance API Key / Secret hazijawekwa."
        try:
            offset = self.sync_server_time(raise_on_error=True)
            data = self._signed_get("/sapi/v1/account/status")
            if isinstance(data, dict) and data.get("code") not in (None, 0):
                return False, f"Binance error {data.get('code')}: {data.get('msg') or 'unknown'}"
            w = self.get_used_weight_1m()
            w_txt = f" · Weight: {w}/1200" if w is not None else ""
            return True, f"Server time synced (offset={offset}ms) · API key verified{w_txt}."
        except BinanceAPIError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            return False, f"Connection error: {type(exc).__name__}"

    def sync_server_time(self, raise_on_error: bool = False) -> int:
        """Synchronize local clock offset with Binance server time."""
        try:
            resp = self._session().get(f"{BINANCE_BASE_URL}/api/v3/time", timeout=self.timeout)
            resp.raise_for_status()
            server_time = int(resp.json()["serverTime"])
            local_time = int(time.time() * 1000)
            with self._lock:
                self._time_offset_ms = server_time - local_time
                offset = self._time_offset_ms
            logger.info("Synced Binance server time (offset=%dms)", offset)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to sync Binance server time: %s", type(exc).__name__)
            if raise_on_error:
                raise
        with self._lock:
            return self._time_offset_ms

    def _now_ms(self) -> int:
        with self._lock:
            return int(time.time() * 1000) + self._time_offset_ms

    def _sign_params(self, params: dict[str, Any], api_secret: bytes | None = None) -> str:
        if api_secret is None:
            _, api_secret, _ = self._creds_snapshot()
        query_string = urlencode(params, doseq=True)
        signature = hmac.new(api_secret, query_string.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{query_string}&signature={signature}"

    def _signed_get(self, path: str, params: dict[str, Any] | None = None, retry_time: bool = True) -> Any:
        with self._lock:
            wait = self._blocked_until - time.monotonic()
        if wait > 0:
            raise BinanceRateLimited(f"Binance rate limit active, retry in {int(wait)}s")

        api_key, api_secret, cred_ver = self._creds_snapshot()
        payload = dict(params or {})
        payload["recvWindow"] = 10000
        payload["timestamp"] = self._now_ms()
        signed_qs = self._sign_params(payload, api_secret=api_secret)
        url = f"{BINANCE_BASE_URL}{path}?{signed_qs}"

        try:
            resp = self._session(api_key=api_key, cred_ver=cred_ver).get(
                url, timeout=self.timeout, allow_redirects=False
            )
        except requests.RequestException as exc:
            # Never put the URL (it contains the signature) in the error text.
            raise BinanceAPIError(f"Network error talking to Binance: {type(exc).__name__}") from None

        raw_w = resp.headers.get("X-MBX-USED-WEIGHT-1M") or resp.headers.get("x-mbx-used-weight-1m")
        if raw_w and str(raw_w).strip().isdigit():
            with self._lock:
                self._used_weight_1m = int(str(raw_w).strip())

        if resp.status_code in (418, 429):
            retry_after = 60
            try:
                retry_after = int(resp.headers.get("Retry-After", "60"))
            except ValueError:
                pass
            retry_after = max(30, min(retry_after, 900))
            with self._lock:
                self._blocked_until = time.monotonic() + retry_after
            raise BinanceRateLimited(f"Binance rate limit (HTTP {resp.status_code}); backing off {retry_after}s")

        try:
            data = resp.json()
        except ValueError:
            raise BinanceAPIError(f"Non-JSON response from Binance (HTTP {resp.status_code})") from None

        is_api_err = False
        if isinstance(data, dict):
            code_v = data.get("code")
            if isinstance(code_v, int) and code_v < 0:
                is_api_err = True
            elif isinstance(code_v, str) and code_v.strip() and code_v.strip() not in ("0", "000000"):
                is_api_err = True
            elif data.get("success") is False:
                is_api_err = True
        if resp.status_code >= 400 or is_api_err:
            err_code = data.get("code") if isinstance(data, dict) else resp.status_code
            err_msg = (data.get("msg") or data.get("message")) if isinstance(data, dict) else "unknown"
            if err_code == -1021 and retry_time:
                logger.warning("Binance -1021 timestamp error; resyncing server time and retrying...")
                self.sync_server_time()
                return self._signed_get(path, params=params, retry_time=False)
            raise BinanceAPIError(f"Binance API error {err_code}: {err_msg}", code=err_code)

        return data

    # ------------------------------------------------------------------ Binance Pay
    @staticmethod
    def _parse_pay_item(item: dict[str, Any]) -> IncomingTx | None:
        if str(item.get("currency", "")).upper() != "USDT":
            return None
        try:
            amount = Decimal(str(item.get("amount")))
        except (InvalidOperation, TypeError):
            return None
        # Positive amount = incoming payment; negative = outgoing transfer
        if not amount.is_finite() or amount <= Decimal("0"):
            return None
        tx_id = str(item.get("transactionId") or "").strip()
        if not tx_id:
            return None

        payer = item.get("payerInfo") or {}
        if not isinstance(payer, dict):
            payer = {}
        payer_ids: list[str] = []
        # Which of these holds the id the customer sees in the app (UID vs Pay ID) must be confirmed
        # once with a real transaction (see README) - so every known id field is accepted.
        for key in ("binanceId", "accountId", "uid"):
            val = str(payer.get(key) or "").strip()
            if val and val not in payer_ids:
                payer_ids.append(val)

        alt: list[str] = []
        for key in ("orderId", "transactionId"):
            val = str(item.get(key) or "").strip()
            if val and val not in alt:
                alt.append(val)

        return IncomingTx(
            tx_uid=f"PAY:{tx_id}",
            raw_tx_id=tx_id,
            source="BINANCE_PAY",
            amount=amount,
            timestamp_ms=int(item.get("transactionTime") or 0),
            sender_info=str(payer.get("name") or payer.get("binanceId") or "").strip(),
            payer_ids=tuple(payer_ids),
            alt_ids=tuple(alt),
            note=str(item.get("note") or "").strip(),
        )

    def fetch_binance_pay_incoming_usdt(
        self, start_time_ms: int, end_time_ms: int | None = None, max_pages: int = MAX_PAGES
    ) -> list[IncomingTx]:
        """Incoming USDT Binance Pay transactions (GET /sapi/v1/pay/transactions), with pagination
        so nothing is lost when more than 100 transactions fall inside the window."""
        found: dict[str, IncomingTx] = {}
        win_start = int(start_time_ms)
        win_end = int(end_time_ms) if end_time_ms is not None else None

        for _ in range(max_pages):
            params: dict[str, Any] = {"startTime": win_start, "limit": PAY_PAGE_LIMIT}
            if win_end is not None:
                params["endTime"] = win_end
            data = self._signed_get("/sapi/v1/pay/transactions", params=params)
            records = data.get("data") if isinstance(data, dict) else None
            if not isinstance(records, list) or not records:
                break

            times: list[int] = []
            for item in records:
                if not isinstance(item, dict):
                    continue
                ts = int(item.get("transactionTime") or 0)
                if ts > 0:
                    times.append(ts)
                tx = self._parse_pay_item(item)
                if tx:
                    found[tx.tx_uid] = tx

            if len(records) < PAY_PAGE_LIMIT or not times:
                break
            # Page was full: slide the window (works for newest-first and oldest-first ordering).
            descending = times[0] >= times[-1]
            if descending:
                new_end = min(times)
                if win_end is not None and new_end >= win_end:
                    break
                win_end = new_end
            else:
                new_start = max(times)
                if new_start <= win_start:
                    break
                win_start = new_start
        return list(found.values())

    # ------------------------------------------------------------------ on-chain (BEP20)
    def fetch_onchain_usdt_deposits(
        self,
        start_time_ms: int,
        end_time_ms: int | None = None,
        status: int | None = None,
        max_pages: int = 5,
    ) -> list[IncomingTx]:
        """USDT BEP20 deposits via GET /sapi/v1/capital/deposit/hisrec.

        status=None returns every status (0 pending, 6 credited, 1 success) so the bot can tell a
        customer "still confirming" apart from "never arrived"; status=1 returns confirmed only."""
        found: dict[str, IncomingTx] = {}
        ref_end_ms = int(end_time_ms) if end_time_ms is not None else self._now_ms()
        clamped_start = max(int(start_time_ms), ref_end_ms - 85 * 86400 * 1000)
        offset = 0
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "coin": "USDT",
                "startTime": clamped_start,
                "limit": DEPOSIT_PAGE_LIMIT,
                "offset": offset,
            }
            if status is not None:
                params["status"] = int(status)
            if end_time_ms is not None:
                params["endTime"] = int(end_time_ms)

            records = self._signed_get("/sapi/v1/capital/deposit/hisrec", params=params)
            if not isinstance(records, list) or not records:
                break

            for item in records:
                tx = self._parse_deposit_item(item) if isinstance(item, dict) else None
                if tx:
                    found[tx.tx_uid] = tx
            if len(records) < DEPOSIT_PAGE_LIMIT:
                break
            offset += len(records)
        return list(found.values())

    @staticmethod
    def _parse_deposit_item(item: dict[str, Any]) -> IncomingTx | None:
        if str(item.get("coin", "")).upper() != "USDT":
            return None
        network = str(item.get("network", "")).upper()
        try:
            transfer_type = int(item.get("transferType") or 0)
        except (TypeError, ValueError):
            transfer_type = 0
        # An internal (Binance -> Binance) transfer carries no real blockchain network.
        if network not in ("BSC", "BEP20") and transfer_type != 1:
            return None
        try:
            amount = Decimal(str(item.get("amount")))
            status = int(item.get("status", -1))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not amount.is_finite() or amount <= Decimal("0"):
            return None

        raw = str(item.get("txId") or item.get("id") or "").strip()
        if not raw:
            return None
        canonical = normalize_binance_txid(raw)
        return IncomingTx(
            tx_uid=f"CHAIN:{canonical}",
            raw_tx_id=raw,
            source="BEP20",
            amount=amount,
            timestamp_ms=int(item.get("insertTime") or 0),
            sender_info=network,
            address=str(item.get("address") or "").strip(),
            status=status,
            transfer_type=transfer_type,
            canonical_id=canonical,
        )
