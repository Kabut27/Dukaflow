"""Self-Service Wallet Top-Up persistence (mixed into Database)."""
from __future__ import annotations

import logging
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

from app.db_async import offload_db
from app.selcom import SELCOM, compute_tzs_amount

logger = logging.getLogger(__name__)


def _now_ts() -> int:
    return int(time.time())


def _to_units(amount: str | Decimal) -> int:
    return int((Decimal(str(amount)) * 10000).to_integral_value(ROUND_HALF_UP))


class TopupMixin:
    _conn: sqlite3.Connection

    @offload_db
    def create_wallet_topup(
        self,
        user_id: int,
        chat_id: int,
        amount_usdt: str | Decimal,
        payment_method: str,
        expire_minutes: int,
        grace_minutes: int = 120,
        max_unpaid: int = 5,
        unpaid_window_minutes: int = 30,
        default_tzs_rate: int = 2700,
        max_awaiting: int = 2,
    ) -> dict[str, Any]:
        from app.database import ManualApprovalLimit, OrderLimitReached

        raw_dec = Decimal(str(amount_usdt))
        if not raw_dec.is_finite():
            raise ValueError("Top-up amount must be a finite number")
        base_dec = raw_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if base_dec < Decimal("1.00") or base_dec > Decimal("500.00"):
            raise ValueError("Top-up amount must be between 1.00 and 500.00 USDT")

        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            now = _now_ts()
            is_manual = payment_method == SELCOM
            is_tzs = payment_method in (SELCOM, "DALIPAY")
            if is_manual:
                aw_o = cur.execute(
                    "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                    (int(user_id),),
                ).fetchone()[0]
                aw_t = cur.execute(
                    "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                    (int(user_id),),
                ).fetchone()[0]
                if (aw_o + aw_t) >= max_awaiting:
                    raise ManualApprovalLimit(f"{aw_o + aw_t} manual approvals waiting")

            recent_bad = cur.execute(
                """
                SELECT COUNT(*) FROM wallet_topups
                WHERE user_id = ? AND created_at > ? AND status IN ('EXPIRED', 'REJECTED')
                """,
                (int(user_id), now - unpaid_window_minutes * 60),
            ).fetchone()[0]
            if recent_bad >= max_unpaid:
                raise OrderLimitReached("Too many expired/rejected top-ups")
            recent_cancelled = cur.execute(
                """
                SELECT COUNT(*) FROM wallet_topups
                WHERE user_id = ? AND created_at > ? AND status = 'CANCELLED'
                """,
                (int(user_id), now - unpaid_window_minutes * 60),
            ).fetchone()[0]
            if (recent_bad + recent_cancelled) >= max(max_unpaid + 3, max_unpaid * 2):
                raise OrderLimitReached("Too many cancelled/unpaid top-ups")

            # Supersede older PENDING top-ups without attached TxID or active Dalipay push
            superseded = [
                dict(r)
                for r in cur.execute(
                    "SELECT * FROM wallet_topups WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
                    "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' "
                    "AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
                    (int(user_id),),
                ).fetchall()
            ]
            if superseded:
                cur.execute(
                    "UPDATE wallet_topups SET status = 'CANCELLED' "
                    "WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
                    "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' "
                    "AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
                    (int(user_id),),
                )

            expected_amount = f"{base_dec:.2f}"
            expected_units = 0 if is_tzs else _to_units(base_dec)

            amount_tzs: int | None = None
            if is_tzs:
                rate_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                try:
                    rate = int(rate_row["value"]) if rate_row and int(rate_row["value"]) > 0 else int(default_tzs_rate)
                except (TypeError, ValueError):
                    rate = int(default_tzs_rate)
                amount_tzs = compute_tzs_amount(base_dec, rate, None)

            expires_at = now + int(expire_minutes) * 60
            topup_id: int | None = None
            for attempt in range(5):
                tcode = f"TP{datetime.now(timezone.utc).strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"
                try:
                    cur.execute(
                        """
                        INSERT INTO wallet_topups (
                            topup_code, user_id, chat_id, amount_usdt, expected_amount, expected_amount_units,
                            expected_amount_tzs, payment_method, status, created_at, expires_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                        """,
                        (
                            tcode, int(user_id), int(chat_id), f"{base_dec:.2f}", expected_amount,
                            expected_units, amount_tzs, payment_method, now, expires_at,
                        ),
                    )
                    topup_id = int(cur.lastrowid)
                    break
                except sqlite3.IntegrityError:
                    if attempt == 4:
                        self._conn.rollback()
                        raise
            self._conn.commit()
            row = dict(cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (topup_id,)).fetchone())
            row["superseded"] = superseded
            return row
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def set_topup_payment_message_id(self, topup_id: int, message_id: int) -> None:
        self._conn.execute(
            "UPDATE wallet_topups SET payment_message_id = ? WHERE id = ?",
            (int(message_id), int(topup_id)),
        )
        self._conn.commit()

    @offload_db
    def get_topup(self, topup_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def cancel_topup(self, topup_id: int, user_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE wallet_topups SET status = 'CANCELLED' "
            "WHERE id = ? AND user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
            "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
            (int(topup_id), int(user_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def expire_overdue_topups(self) -> list[dict[str, Any]]:
        now = _now_ts()
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            rows = cur.execute(
                "SELECT * FROM wallet_topups WHERE status = 'PENDING' AND expires_at <= ? ORDER BY id ASC LIMIT 500",
                (now,),
            ).fetchall()
            if not rows:
                self._conn.rollback()
                return []
            ids = [int(r["id"]) for r in rows]
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                cur.execute(
                    f"UPDATE wallet_topups SET status = 'EXPIRED' WHERE id IN ({ph}) AND status = 'PENDING'",
                    chunk,
                )
            self._conn.commit()
            return [dict(r) for r in rows]
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_open_binance_topups(self, grace_minutes: int) -> list[dict[str, Any]]:
        cutoff = _now_ts() - max(0, int(grace_minutes)) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM wallet_topups
            WHERE payment_method IN ('BINANCE_PAY', 'BEP20')
              AND tx_uid IS NULL
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at > ?))
            ORDER BY created_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_awaiting_approval_topups(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM wallet_topups WHERE status = 'AWAITING_APPROVAL' ORDER BY proof_submitted_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def submit_tx_to_topup(
        self, topup_id: int, user_id: int, key: str, grace_minutes: int = 120
    ) -> str:
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            topup = cur.execute(
                "SELECT * FROM wallet_topups WHERE id = ? AND user_id = ?",
                (int(topup_id), int(user_id)),
            ).fetchone()
            now = _now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60
            is_open = bool(
                topup
                and topup["tx_uid"] is None
                and (
                    topup["status"] == "PENDING"
                    or (topup["status"] == "EXPIRED" and int(grace_minutes) > 0 and int(topup["expires_at"] or 0) > grace_cutoff)
                )
            )
            if not is_open:
                self._conn.rollback()
                return "closed"
            if (key.startswith("pay:") and topup["payment_method"] != "BINANCE_PAY") or (
                not key.startswith("pay:") and topup["payment_method"] != "BEP20"
            ):
                self._conn.rollback()
                return "closed"
            if topup["submitted_tx_id"] == key:
                self._conn.rollback()
                return "same"
            if key.startswith("pay:"):
                raw_k = key[4:]
                used = (
                    cur.execute("SELECT 1 FROM used_transactions WHERE raw_tx_id = ?", (raw_k,)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_id = ?", (raw_k,)).fetchone()
                    or cur.execute("SELECT 1 FROM orders WHERE submitted_tx_id = ?", (key,)).fetchone()
                )
            else:
                chain_uid = f"CHAIN:{key}"
                used = (
                    cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (chain_uid,)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (chain_uid,)).fetchone()
                    or cur.execute("SELECT 1 FROM orders WHERE submitted_tx_id = ?", (key,)).fetchone()
                )
            if used:
                self._conn.rollback()
                return "duplicate"
            cur.execute(
                "UPDATE wallet_topups SET submitted_tx_id = ?, submit_flag = NULL WHERE id = ? AND tx_uid IS NULL",
                (key, int(topup_id)),
            )
            self._conn.commit()
            return "ok"
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return "duplicate"
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def clear_topup_submitted_tx(self, topup_id: int) -> None:
        self._conn.execute(
            "UPDATE wallet_topups SET submitted_tx_id = NULL WHERE id = ? AND tx_uid IS NULL",
            (int(topup_id),),
        )
        self._conn.commit()

    @offload_db
    def set_topup_submit_flag(self, topup_id: int, flag: str | None) -> None:
        self._conn.execute("UPDATE wallet_topups SET submit_flag = ? WHERE id = ?", (flag, int(topup_id)))
        self._conn.commit()

    @offload_db
    def fulfill_topup_atomic(
        self,
        topup_id: int,
        tx_uid: str,
        raw_tx_id: str,
        credit_usdt: Decimal,
    ) -> dict[str, Any] | None:
        """Atomically record tx_uid on wallet_topups and credit buyer's wallet."""
        credit_dec = Decimal(str(credit_usdt)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        credit_units = _to_units(credit_dec)
        if credit_units <= 0:
            return None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            if cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone():
                self._conn.rollback()
                return None
            if cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone():
                self._conn.rollback()
                return None

            topup = cur.execute(
                "SELECT * FROM wallet_topups WHERE id = ? AND status IN ('PENDING', 'EXPIRED') AND tx_uid IS NULL",
                (int(topup_id),),
            ).fetchone()
            if not topup:
                self._conn.rollback()
                return None

            now = _now_ts()
            cur.execute(
                "UPDATE wallet_topups SET status = 'PAID', tx_uid = ?, tx_id = ?, paid_at = ? WHERE id = ?",
                (tx_uid, raw_tx_id, now, int(topup_id)),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (credit_units, now, int(topup["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'TOPUP', ?, ?)",
                (int(topup["user_id"]), credit_units, f"Top-Up #{topup['topup_code']} ({topup['payment_method']})", now),
            )
            cur.execute("DELETE FROM unmatched_deposits WHERE tx_uid = ?", (tx_uid,))
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(topup["user_id"]),)
            ).fetchone()
            updated = dict(cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone())
            self._conn.commit()
            return {
                "topup": updated,
                "credited_usdt": credit_dec,
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def submit_topup_proof(
        self,
        topup_id: int,
        user_id: int,
        file_id: str,
        max_awaiting: int = 2,
        unique_id: str = "",
        is_doc: bool = False,
        grace_minutes: int = 120,
    ) -> str:
        uid = (unique_id or "").strip() or None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _now_ts()
            if grace_minutes > 0:
                grace_cutoff = now - int(grace_minutes) * 60
                topup = cur.execute(
                    "SELECT * FROM wallet_topups WHERE id = ? AND user_id = ? AND payment_method = 'SELCOM_LIPA' "
                    "AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at > ?))",
                    (int(topup_id), int(user_id), grace_cutoff),
                ).fetchone()
            else:
                topup = cur.execute(
                    "SELECT * FROM wallet_topups WHERE id = ? AND user_id = ? AND payment_method = 'SELCOM_LIPA' "
                    "AND status = 'PENDING'",
                    (int(topup_id), int(user_id)),
                ).fetchone()
            if not topup:
                self._conn.rollback()
                return "closed"

            if uid:
                dup_o = cur.execute(
                    "SELECT 1 FROM orders WHERE proof_unique_id = ? "
                    "AND status IN ('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK') LIMIT 1",
                    (uid,),
                ).fetchone()
                dup_t = cur.execute(
                    "SELECT 1 FROM wallet_topups WHERE proof_unique_id = ? AND id != ? "
                    "AND status IN ('AWAITING_APPROVAL', 'PAID') LIMIT 1",
                    (uid, int(topup_id)),
                ).fetchone()
                if dup_o or dup_t:
                    self._conn.rollback()
                    return "duplicate"

            aw_o = cur.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            aw_t = cur.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            if (aw_o + aw_t) >= max_awaiting:
                self._conn.rollback()
                return "limit"

            cur.execute(
                "UPDATE wallet_topups SET status = 'AWAITING_APPROVAL', proof_file_id = ?, "
                "proof_unique_id = ?, proof_is_doc = ?, proof_submitted_at = ? "
                "WHERE id = ? AND status IN ('PENDING', 'EXPIRED')",
                (file_id, uid, 1 if is_doc else 0, now, int(topup_id)),
            )
            self._conn.commit()
            return "ok"
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return "duplicate"
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def approve_manual_topup_atomic(
        self, topup_id: int, admin_id: int, allow_self: bool = False
    ) -> dict[str, Any] | None:
        import re as _re
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            topup = cur.execute(
                "SELECT * FROM wallet_topups WHERE id = ? AND status = 'AWAITING_APPROVAL' "
                "AND payment_method = 'SELCOM_LIPA'",
                (int(topup_id),),
            ).fetchone()
            if not topup or (not allow_self and int(admin_id) > 0 and int(admin_id) == int(topup["user_id"])):
                self._conn.rollback()
                return None

            now = _now_ts()
            sms_tx_clean = ""
            sms_tx_uid = None
            cust_sms = (topup["customer_sms_text"] if "customer_sms_text" in topup.keys() else "") or ""
            if cust_sms.strip():
                m_tx = _re.search(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b", cust_sms)
                if m_tx:
                    sms_tx_clean = m_tx.group(1).strip().upper()
                    sms_tx_uid = f"SELCOM_SMS:{sms_tx_clean}"
                    if (
                        cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (sms_tx_uid,)).fetchone()
                        or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?)", (sms_tx_uid,)).fetchone()
                        or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?) AND id != ?", (sms_tx_uid, int(topup_id))).fetchone()
                        or cur.execute(
                            "SELECT 1 FROM selcom_sms_receipts WHERE UPPER(trans_id) = UPPER(?) AND status = 'MATCHED'",
                            (sms_tx_clean,),
                        ).fetchone()
                    ):
                        self._conn.rollback()
                        return None
                    cur.execute(
                        "UPDATE selcom_sms_receipts SET status = 'MATCHED', matched_topup_id = ? "
                        "WHERE UPPER(trans_id) = UPPER(?) AND matched_order_id IS NULL AND matched_topup_id IS NULL "
                        "AND status != 'MATCHED'",
                        (int(topup_id), sms_tx_clean),
                    )

            credit_dec = Decimal(str(topup["amount_usdt"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            credit_units = _to_units(credit_dec)
            cur.execute(
                "UPDATE wallet_topups SET status = 'PAID', paid_at = ?, reviewed_by = ?, reviewed_at = ?, "
                "tx_uid = COALESCE(tx_uid, ?), tx_id = COALESCE(tx_id, ?) "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (now, int(admin_id), now, sms_tx_uid, sms_tx_clean or None, int(topup_id)),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (credit_units, now, int(topup["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'TOPUP', ?, ?)",
                (int(topup["user_id"]), credit_units, f"Selcom Top-Up #{topup['topup_code']}", now),
            )
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(topup["user_id"]),)
            ).fetchone()
            updated = dict(cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone())
            self._conn.commit()
            return {
                "topup": updated,
                "credited_usdt": credit_dec,
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def reject_manual_topup(self, topup_id: int, admin_id: int) -> dict[str, Any] | None:
        now = _now_ts()
        cur = self._conn.execute(
            "UPDATE wallet_topups SET status = 'REJECTED', reviewed_by = ?, reviewed_at = ? "
            "WHERE id = ? AND status = 'AWAITING_APPROVAL' AND payment_method = 'SELCOM_LIPA'",
            (int(admin_id), now, int(topup_id)),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def approve_selcom_sms_topup_atomic(
        self,
        topup_id: int,
        receipt_id: int,
        trans_id: str,
        admin_id: int = 0,
        grace_minutes: int = 120,
        allow_self: bool = True,
    ) -> dict[str, Any] | None:
        """Atomically claim a Selcom SMS receipt and credit a SELCOM_LIPA Wallet Top-Up (C3)."""
        tx_clean = (trans_id or "").strip().upper()
        if not tx_clean:
            return None
        tx_uid = f"SELCOM_SMS:{tx_clean}"
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60

            rcpt = cur.execute(
                "SELECT id, status, amount_tzs, matched_order_id, matched_topup_id FROM selcom_sms_receipts WHERE id = ?",
                (int(receipt_id),),
            ).fetchone()
            if (
                not rcpt
                or rcpt["matched_order_id"] is not None
                or rcpt["matched_topup_id"] is not None
                or rcpt["status"] not in ("RECEIVED", "UNMATCHED", "AMBIGUOUS", "LOGGED_AUTO_OFF")
            ):
                self._conn.rollback()
                return None

            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            topup = cur.execute(
                """
                SELECT * FROM wallet_topups
                WHERE id = ?
                  AND payment_method = 'SELCOM_LIPA'
                  AND tx_uid IS NULL
                  AND (
                      status IN ('PENDING', 'AWAITING_APPROVAL')
                      OR (status = 'EXPIRED' AND expires_at >= ?)
                  )
                """,
                (int(topup_id), grace_cutoff),
            ).fetchone()
            exp_tzs = int(topup["expected_amount_tzs"] or 0) if topup else 0
            if (
                not topup
                or exp_tzs <= 0
                or int(rcpt["amount_tzs"] or 0) < exp_tzs
                or (not allow_self and int(admin_id) > 0 and int(admin_id) == int(topup["user_id"]))
            ):
                self._conn.rollback()
                return None

            upd_r = cur.execute(
                """
                UPDATE selcom_sms_receipts
                SET status = 'MATCHED', matched_topup_id = ?
                WHERE id = ?
                  AND matched_order_id IS NULL
                  AND matched_topup_id IS NULL
                  AND status IN ('RECEIVED', 'UNMATCHED', 'AMBIGUOUS', 'LOGGED_AUTO_OFF')
                """,
                (int(topup_id), int(receipt_id)),
            )
            if upd_r.rowcount != 1:
                self._conn.rollback()
                return None

            credit_dec = Decimal(str(topup["amount_usdt"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            credit_units = _to_units(credit_dec)
            cur.execute(
                """
                UPDATE wallet_topups
                SET status = 'PAID', tx_uid = ?, tx_id = ?, paid_at = ?, reviewed_by = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (tx_uid, tx_clean, now, int(admin_id), now, int(topup_id)),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (credit_units, now, int(topup["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'TOPUP', ?, ?)",
                (int(topup["user_id"]), credit_units, f"Selcom SMS Top-Up #{topup['topup_code']}", now),
            )
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(topup["user_id"]),)
            ).fetchone()
            updated = dict(cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone())
            self._conn.commit()
            return {
                "topup": updated,
                "credited_usdt": credit_dec,
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise


    @offload_db
    def record_dalipay_topup_push(
        self,
        topup_id: int,
        *,
        uuid: str,
        reference: str = "",
        external_id: str = "",
        provider: str = "",
        phone: str = "",
        status: str = "processing",
        error: str = "",
    ) -> dict[str, Any] | None:
        now = _now_ts()
        self._conn.execute(
            """
            UPDATE wallet_topups
            SET dalipay_uuid = ?, dalipay_reference = ?, dalipay_external_id = ?,
                dalipay_provider = ?, dalipay_phone = ?, dalipay_status = ?,
                dalipay_error = ?, dalipay_pushed_at = ?
            WHERE id = ? AND payment_method = 'DALIPAY' AND status = 'PENDING'
            """,
            (
                (uuid or "").strip(),
                (reference or "").strip(),
                (external_id or "").strip(),
                (provider or "").strip(),
                (phone or "").strip(),
                (status or "processing").strip().lower(),
                (error or "").strip()[:240],
                now,
                int(topup_id),
            ),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def mark_dalipay_topup_failed(self, topup_id: int, reason: str = "") -> None:
        self._conn.execute(
            """
            UPDATE wallet_topups
            SET dalipay_status = 'failed', dalipay_error = ?
            WHERE id = ? AND payment_method = 'DALIPAY' AND status = 'PENDING'
            """,
            ((reason or "").strip()[:240], int(topup_id)),
        )
        self._conn.commit()

    @offload_db
    def get_topup_by_dalipay_ref(self, *, uuid: str = "", external_id: str = "") -> dict[str, Any] | None:
        u = (uuid or "").strip()
        ext = (external_id or "").strip()
        row = None
        if u:
            row = self._conn.execute(
                "SELECT * FROM wallet_topups WHERE dalipay_uuid = ? ORDER BY id DESC LIMIT 1",
                (u,),
            ).fetchone()
        if not row and ext:
            row = self._conn.execute(
                "SELECT * FROM wallet_topups WHERE dalipay_external_id = ? ORDER BY id DESC LIMIT 1",
                (ext,),
            ).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_open_dalipay_topups(self, grace_minutes: int = 120) -> list[dict[str, Any]]:
        cutoff = _now_ts() - max(0, int(grace_minutes)) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM wallet_topups
            WHERE payment_method = 'DALIPAY'
              AND tx_uid IS NULL
              AND COALESCE(dalipay_uuid, '') != ''
              AND COALESCE(dalipay_status, 'processing') NOT IN ('success', 'failed')
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
            ORDER BY id ASC
            LIMIT 40
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def approve_dalipay_topup_atomic(
        self,
        topup_id: int,
        dalipay_uuid: str,
        *,
        reference: str = "",
        amount_tzs: int = 0,
        grace_minutes: int = 120,
    ) -> dict[str, Any] | None:
        u_clean = (dalipay_uuid or "").strip()
        if not u_clean:
            return None
        tx_uid = f"DALIPAY:{u_clean}"
        tx_ref = (reference or u_clean).strip()[:120]
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60

            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            topup = cur.execute(
                """
                SELECT * FROM wallet_topups
                WHERE id = ?
                  AND payment_method = 'DALIPAY'
                  AND tx_uid IS NULL
                  AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
                """,
                (int(topup_id), grace_cutoff),
            ).fetchone()
            exp_tzs = int(topup["expected_amount_tzs"] or 0) if topup else 0
            if not topup or exp_tzs <= 0 or int(amount_tzs or 0) < exp_tzs:
                self._conn.rollback()
                return None

            credit_dec = Decimal(str(topup["amount_usdt"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            credit_units = _to_units(credit_dec)
            cur.execute(
                """
                UPDATE wallet_topups
                SET status = 'PAID', tx_uid = ?, tx_id = ?, paid_at = ?,
                    dalipay_status = 'success',
                    dalipay_reference = CASE WHEN ? != '' THEN ? ELSE dalipay_reference END
                WHERE id = ?
                """,
                (tx_uid, tx_ref, now, tx_ref, tx_ref, int(topup_id)),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (credit_units, now, int(topup["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'TOPUP', ?, ?)",
                (int(topup["user_id"]), credit_units, f"Dalipay AutoPay Top-Up #{topup['topup_code']}", now),
            )
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(topup["user_id"]),)
            ).fetchone()
            updated = dict(cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone())
            self._conn.commit()
            return {
                "topup": updated,
                "credited_usdt": credit_dec,
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise
