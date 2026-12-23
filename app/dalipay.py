"""Dalipay AutoPay API client, phone/provider helpers & HMAC-SHA256 webhook verifier.

Supports live hot-reload of credentials configured inside Telegram (/admin -> Setup).
Docs reference:
  - Auth headers: X-Public-Key, X-Secret-Key
  - Initiate USSD Push: POST /api/v1/collections
  - Status Polling:     GET  /api/v1/collections/{uuid}/status
  - Signed Webhooks:    X-Signature = HMAC-SHA256(raw_body, callback_secret) hex
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote, urlsplit

logger = logging.getLogger(__name__)

DALIPAY = "DALIPAY"
DALIPAY_DEFAULT_BASE_URL = "https://app.dalipay.co.tz"

# Canonical Dalipay API provider names paired with clear UI labels
DALIPAY_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("Mpesa", "🔴 Vodacom M-Pesa"),
    ("Tigo", "🔵 Mixx by Yas (Tigo)"),
    ("Airtel", "🔴 Airtel Money"),
    ("Halopesa", "🟠 HaloPesa"),
    ("Azampesa", "🟢 AzamPesa"),
)

_PROVIDER_MAP: dict[str, str] = {
    "mpesa": "Mpesa",
    "m-pesa": "Mpesa",
    "vodacom": "Mpesa",
    "tigo": "Tigo",
    "tigopesa": "Tigo",
    "tigo pesa": "Tigo",
    "mixx": "Tigo",
    "yas": "Tigo",
    "airtel": "Airtel",
    "airtelmoney": "Airtel",
    "airtel money": "Airtel",
    "halopesa": "Halopesa",
    "halotel": "Halopesa",
    "azampesa": "Azampesa",
    "azam": "Azampesa",
}

_EXT_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")


def normalize_base_url(raw: str | None) -> str:
    url = (raw or "").strip().rstrip("/")
    if not url:
        return DALIPAY_DEFAULT_BASE_URL
    if url.startswith("http://"):
        host = (urlsplit(url).hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            url = "https://" + url[len("http://"):]
    elif not url.startswith("https://"):
        url = "https://" + url
    for suffix in ("/api/v1/collections", "/api/v1", "/api"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url or DALIPAY_DEFAULT_BASE_URL


def normalize_provider(raw: str | None) -> str | None:
    key = (raw or "").strip().lower()
    return _PROVIDER_MAP.get(key)


def provider_display_name(provider: str | None) -> str:
    canon = normalize_provider(provider)
    for code, label in DALIPAY_PROVIDERS:
        if code == canon:
            return label
    return str(provider or "-")


def normalize_tz_phone(raw: str | None) -> str | None:
    """Normalize Tanzanian mobile number to Dalipay's 10-digit local format (07XXXXXXXX / 06XXXXXXXX)."""
    digits = re.sub(r"\D+", "", str(raw or ""))
    if not digits:
        return None
    if digits.startswith("00255") and len(digits) == 14:
        digits = "0" + digits[5:]
    elif digits.startswith("255") and len(digits) == 12:
        digits = "0" + digits[3:]
    elif len(digits) == 9 and digits[0] in ("6", "7"):
        digits = "0" + digits
    if len(digits) == 10 and digits[:2] in ("06", "07"):
        return digits
    return None


def mask_phone(phone: str | None) -> str:
    p = (phone or "").strip()
    if len(p) < 6:
        return p or "-"
    return f"{p[:4]}***{p[-3:]}"


def detect_environment(public_key: str, secret_key: str) -> str:
    pk = (public_key or "").strip()
    sk = (secret_key or "").strip()
    if not pk or not sk:
        return "UNCONFIGURED"
    if pk.startswith("gw_pk_test_") or sk.startswith("gw_sk_test_"):
        return "TEST"
    if pk.startswith("gw_pk_production_") or sk.startswith("gw_sk_production_"):
        return "LIVE"
    return "CUSTOM"


def make_external_id(prefix: str, code: str, attempt: int = 0) -> str:
    """Build a unique Dalipay external_id strictly <= 30 chars."""
    p = _EXT_ID_CLEAN_RE.sub("", prefix.upper())[:4] or "DK"
    c = _EXT_ID_CLEAN_RE.sub("", str(code or "").upper())[:18]
    if attempt > 0:
        tag = f"R{int(attempt)}"
        return f"{p}-{c}-{tag}"[:30]
    ts_tail = str(int(time.time()))[-4:]
    return f"{p}-{c}-{ts_tail}"[:30]


def verify_webhook_signature(raw_body: bytes, signature_header: str | None, callback_secret: str | None) -> bool:
    """Constant-time HMAC-SHA256 verification of Dalipay's X-Signature header (fail-closed)."""
    secret = (callback_secret or "").strip()
    sig = (signature_header or "").strip()
    if not secret or not sig or not isinstance(raw_body, (bytes, bytearray)):
        return False
    if sig.lower().startswith("sha256="):
        sig = sig.split("=", 1)[1].strip()
    expected = hmac.new(secret.encode("utf-8"), bytes(raw_body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), sig.lower())


def _parse_int_amount(val: Any) -> int:
    if val is None or val == "":
        return 0
    try:
        dec = Decimal(str(val).replace(",", "").strip())
        if not dec.is_finite():
            return 0
        return int(dec)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return 0


def parse_webhook_payload(raw_body: bytes) -> dict[str, Any] | None:
    """Parse Dalipay collection webhook JSON into normalized fields."""
    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    event = str(payload.get("event") or "").strip().lower()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    uuid = str(data.get("uuid") or data.get("id") or data.get("collection_uuid") or "").strip()
    reference = str(data.get("reference") or data.get("transaction_reference") or "").strip()
    external_id = str(data.get("external_id") or "").strip()
    raw_status = str(data.get("status") or "").strip().lower()
    currency = str(data.get("currency") or "TZS").strip().upper()
    amount_tzs = _parse_int_amount(data.get("amount"))
    provider = normalize_provider(data.get("provider")) or str(data.get("provider") or "").strip()
    account_number = str(data.get("account_number") or data.get("phone") or "").strip()
    reason = str(data.get("message") or data.get("reason") or data.get("failure_reason") or "").strip()

    if any(tok in event for tok in ("refund", "revers", "chargeback")):
        raw_status = "refunded"
    elif not raw_status:
        if event in ("collection.success", "collection.completed", "payment.success"):
            raw_status = "success"
        elif event in ("collection.failed", "payment.failed"):
            raw_status = "failed"
    elif raw_status in ("completed", "paid", "successful", "succeeded"):
        raw_status = "success"
    elif raw_status in ("error", "rejected", "cancelled", "canceled", "expired"):
        raw_status = "failed"
    elif raw_status in ("pending", "initiated", "queued", "processing"):
        raw_status = "processing"

    if not uuid and not external_id:
        return None

    return {
        "event": event or f"collection.{raw_status or 'unknown'}",
        "uuid": uuid,
        "reference": reference,
        "external_id": external_id,
        "status": raw_status,
        "amount_tzs": amount_tzs,
        "currency": currency,
        "provider": provider,
        "account_number": account_number,
        "reason": reason[:200],
        "raw": payload,
    }


class DalipayClient:
    """Thread-safe, hot-reloadable HTTP client for Dalipay Collections API."""

    def __init__(
        self,
        base_url: str = DALIPAY_DEFAULT_BASE_URL,
        public_key: str = "",
        secret_key: str = "",
        callback_secret: str = "",
        timeout: float = 20.0,
    ) -> None:
        self._lock = threading.Lock()
        self.base_url = normalize_base_url(base_url)
        self.public_key = (public_key or "").strip()
        self.secret_key = (secret_key or "").strip()
        self.callback_secret = (callback_secret or "").strip()
        self.timeout = float(timeout)
        self._ssl_ctx = ssl.create_default_context()

    def update_credentials(
        self,
        base_url: str = "",
        public_key: str = "",
        secret_key: str = "",
        callback_secret: str = "",
    ) -> None:
        with self._lock:
            self.base_url = normalize_base_url(base_url)
            self.public_key = (public_key or "").strip()
            self.secret_key = (secret_key or "").strip()
            self.callback_secret = (callback_secret or "").strip()

    def _creds_snapshot(self) -> tuple[str, str, str, str]:
        with self._lock:
            return self.base_url, self.public_key, self.secret_key, self.callback_secret

    @property
    def is_configured(self) -> bool:
        _, pk, sk, _ = self._creds_snapshot()
        return bool(pk and sk)

    @property
    def environment(self) -> str:
        _, pk, sk, _ = self._creds_snapshot()
        return detect_environment(pk, sk)

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        base_url, public_key, secret_key, _ = self._creds_snapshot()
        if not (public_key and secret_key):
            return 0, {}, "Dalipay API keys are not configured"
        url = f"{base_url}{path}"
        headers = {
            "X-Public-Key": public_key,
            "X-Secret-Key": secret_key,
            "Accept": "application/json",
            "User-Agent": "DukaBot-Dalipay/1.0",
        }
        data_bytes: bytes | None = None
        if payload is not None:
            data_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
                return None

        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self._ssl_ctx),
            _NoRedirect(),
        )
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                status = int(getattr(resp, "status", 200))
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            raw_text = exc.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            return 0, {}, f"Network error: {exc.reason}"
        except TimeoutError:
            return 0, {}, "Request timed out"
        except Exception as exc:  # noqa: BLE001
            return 0, {}, str(exc)

        parsed: dict[str, Any] = {}
        try:
            obj = json.loads(raw_text)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            pass
        return status, parsed, raw_text[:300]

    @staticmethod
    def _extract_error(parsed: dict[str, Any], raw_text: str, status: int) -> str:
        msg = str(parsed.get("message") or parsed.get("error") or "").strip()
        errs = parsed.get("errors")
        if isinstance(errs, dict) and errs:
            flat = "; ".join(
                f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}"
                for k, v in list(errs.items())[:3]
            )
            msg = f"{msg} ({flat})" if msg else flat
        return (msg or raw_text or f"HTTP {status}")[:220]

    def initiate_collection(
        self,
        *,
        account_number: str,
        amount_tzs: int,
        provider: str,
        external_id: str,
        customer_name: str = "",
    ) -> dict[str, Any]:
        phone = normalize_tz_phone(account_number)
        if not phone:
            return {"ok": False, "error": "Invalid Tanzanian phone number", "http_status": 0}
        canon_provider = normalize_provider(provider)
        if not canon_provider:
            return {"ok": False, "error": f"Unsupported provider: {provider}", "http_status": 0}
        amt = int(amount_tzs)
        if amt < 100:
            return {"ok": False, "error": "Amount must be at least 100 TZS", "http_status": 0}

        body: dict[str, Any] = {
            "account_number": phone,
            "amount": amt,
            "currency": "TZS",
            "provider": canon_provider,
            "external_id": str(external_id)[:30],
        }
        if (customer_name or "").strip():
            body["customer_name"] = customer_name.strip()[:80]

        status, parsed, raw_text = self._request_json("POST", "/api/v1/collections", body)
        if status in (200, 201, 202) and parsed.get("success", True) is not False:
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
            uuid = str(data.get("uuid") or data.get("id") or "").strip()
            ref = str(data.get("reference") or "").strip()
            st = str(data.get("status") or "processing").strip().lower()
            if st in ("completed", "paid", "successful", "succeeded"):
                st = "success"
            elif st in ("pending", "initiated", "queued", "processing"):
                st = "processing"
            if uuid:
                return {
                    "ok": True,
                    "uuid": uuid,
                    "reference": ref,
                    "status": st,
                    "amount_tzs": _parse_int_amount(data.get("amount")) or amt,
                    "currency": str(data.get("currency") or "TZS").strip().upper(),
                    "external_id": str(data.get("external_id") or body["external_id"]),
                    "provider": canon_provider,
                    "account_number": phone,
                    "http_status": status,
                    "raw": parsed,
                }
        return {
            "ok": False,
            "error": self._extract_error(parsed, raw_text, status),
            "http_status": status,
            "raw": parsed,
        }

    def check_collection_status(self, collection_uuid: str) -> dict[str, Any]:
        uid = (collection_uuid or "").strip()
        if not uid:
            return {"ok": False, "error": "Missing collection UUID", "http_status": 0}
        status, parsed, raw_text = self._request_json("GET", f"/api/v1/collections/{quote(uid, safe='')}/status")
        if status == 200 and parsed.get("success", True) is not False:
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
            st = str(data.get("status") or "").strip().lower()
            if st in ("completed", "paid", "successful", "succeeded"):
                st = "success"
            elif st in ("error", "rejected", "cancelled", "canceled", "expired"):
                st = "failed"
            return {
                "ok": True,
                "uuid": str(data.get("uuid") or uid),
                "reference": str(data.get("reference") or ""),
                "external_id": str(data.get("external_id") or ""),
                "status": st or "processing",
                "amount_tzs": _parse_int_amount(data.get("amount")),
                "currency": str(data.get("currency") or "TZS").upper(),
                "reason": str(data.get("message") or data.get("failure_reason") or "").strip()[:200],
                "http_status": status,
                "raw": parsed,
            }
        return {
            "ok": False,
            "error": self._extract_error(parsed, raw_text, status),
            "http_status": status,
            "raw": parsed,
        }

    def test_connection(self) -> tuple[bool, str]:
        """Verify reachability & API key authentication without initiating any real charge."""
        base_url, pk, sk, cb = self._creds_snapshot()
        if not (pk and sk):
            return False, "Public Key na Secret Key hazijawekwa bado."
        probe_uuid = "00000000-0000-0000-0000-000000000000"
        status, parsed, raw_text = self._request_json("GET", f"/api/v1/collections/{probe_uuid}/status")
        env_lbl = detect_environment(pk, sk)
        if status == 0:
            return False, f"Imeshindwa kuwasiliana na {base_url}: {raw_text}"
        if status == 401:
            return False, f"Funguo zimekataliwa (HTTP 401 — {self._extract_error(parsed, raw_text, status)})."
        if status == 403:
            return False, f"Ruhusa imekataliwa / IP Whitelist au KYC (HTTP 403 — {self._extract_error(parsed, raw_text, status)})."
        if status in (200, 404, 422):
            cb_note = "Callback Secret ✅" if cb else "Callback Secret ⚠️ haijawekwa"
            return True, f"Muunganisho uko SAWA ({env_lbl}) · {base_url} · {cb_note}"
        return False, f"HTTP {status}: {self._extract_error(parsed, raw_text, status)}"

    async def ainitiate_collection(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.initiate_collection, **kwargs)

    async def acheck_collection_status(self, collection_uuid: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.check_collection_status, collection_uuid)

    async def atest_connection(self) -> tuple[bool, str]:
        return await asyncio.to_thread(self.test_connection)
