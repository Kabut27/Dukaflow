"""Redeem-code persistence (mixed into Database): generation, regeneration, reservation,
brute-force tracking and the atomic claim."""
from __future__ import annotations

import secrets
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from app.db_async import offload_db
from app.redeem import RedeemCrypto, generate_code, normalize_code

# Brute-force protection
REDEEM_FAIL_LIMIT = 5            # failures ...
REDEEM_FAIL_WINDOW_S = 15 * 60   # ... inside this window ...
REDEEM_LOCK_S = 45 * 60          # ... lock the user for this long


def _now() -> int:
    return int(time.time())


class RedeemMixin:
    # Provided by Database
    _conn: sqlite3.Connection
    redeem: RedeemCrypto

    def _sellable_count_unlocked(self, cur: sqlite3.Cursor, product_id: int) -> int:
        return int(
            cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (product_id,),
            ).fetchone()[0]
        )

    def _new_code_unlocked(self) -> tuple[str, str, str]:
        """-> (display code, hmac hash, encrypted token). Guaranteed unique hash."""
        for _ in range(20):
            display = generate_code()
            canonical = normalize_code(display)
            assert canonical is not None
            h = self.redeem.hash_code(canonical)
            if not self._conn.execute("SELECT 1 FROM qr_stock WHERE redeem_code_hash = ?", (h,)).fetchone():
                return display, h, self.redeem.encrypt(canonical)
        raise RuntimeError("Could not generate a unique redeem code")

    def _expiry_ts(self, valid_days: int) -> int | None:
        return _now() + valid_days * 86400 if valid_days > 0 else None

    # ---------------------------------------------------------------- admin side
    @offload_db
    def get_redeem_code_plain(self, item_id: int) -> str | None:
        row = self._conn.execute("SELECT redeem_code_enc FROM qr_stock WHERE id = ?", (item_id,)).fetchone()
        return self.redeem.decrypt(row["redeem_code_enc"]) if row else None

    @offload_db
    def regenerate_redeem_code(self, item_id: int, valid_days: int = 0) -> str | None:
        """New code for an UNSOLD, unredeemed eSIM. The old code stops working immediately."""
        row = self._conn.execute(
            "SELECT id FROM qr_stock WHERE id = ? AND status = 'AVAILABLE' AND redeem_used_at IS NULL AND gift_order_id IS NULL",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        display, h, enc = self._new_code_unlocked()
        self._conn.execute(
            "UPDATE qr_stock SET redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = ?, "
            "welcome_gifted_to = NULL, welcome_gifted_at = NULL WHERE id = ?",
            (h, enc, self._expiry_ts(valid_days), item_id),
        )
        self._conn.commit()
        return display

    @offload_db
    def set_reserve_for_redeem(self, item_id: int, reserve: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE qr_stock SET reserve_for_redeem = ? "
            "WHERE id = ? AND status = 'AVAILABLE' AND gift_order_id IS NULL AND welcome_gifted_to IS NULL",
            (1 if reserve else 0, item_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------------------------------------------------------- brute-force tracking
    @offload_db
    def peek_redeem_product(self, code_hash: str, user_id: int | None = None) -> dict[str, Any] | None:
        """Look up an available redeem code's product & Country Lock without consuming it."""
        now = _now()
        row = self._conn.execute(
            """
            SELECT q.id AS item_id, q.product_id, q.redeem_expires_at, q.expires_at, q.welcome_gifted_to,
                   p.name_en, p.name_sw, p.allowed_country_prefixes
            FROM qr_stock q
            JOIN products p ON p.id = q.product_id
            WHERE q.redeem_code_hash = ?
              AND q.status = 'AVAILABLE'
              AND q.disabled = 0
              AND q.redeem_used_at IS NULL
              AND p.is_deleted = 0
            LIMIT 1
            """,
            (code_hash,),
        ).fetchone()
        if not row:
            return None
        if row["redeem_expires_at"] and int(row["redeem_expires_at"]) <= now:
            return None
        if row["expires_at"] and int(row["expires_at"]) <= now:
            return None
        if user_id is not None and row["welcome_gifted_to"] is not None and int(row["welcome_gifted_to"]) != int(user_id):
            return None
        return dict(row)

    @offload_db
    def redeem_lock_remaining(self, user_id: int) -> int:
        """Seconds the user is still locked out (0 = not locked)."""
        row = self._conn.execute("SELECT until FROM redeem_locks WHERE user_id = ?", (user_id,)).fetchone()
        return max(0, int(row["until"]) - _now()) if row else 0

    @offload_db
    def redeem_record_failure(self, user_id: int) -> dict[str, Any]:
        now = _now()
        self._conn.execute("INSERT INTO redeem_attempts (user_id, ts, ok) VALUES (?, ?, 0)", (user_id, now))
        self._conn.execute("DELETE FROM redeem_attempts WHERE ts < ?", (now - 86400,))
        self._conn.execute("DELETE FROM redeem_locks WHERE until <= ?", (now,))
        failures = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM redeem_attempts WHERE user_id = ? AND ok = 0 AND ts > ?",
                (user_id, now - REDEEM_FAIL_WINDOW_S),
            ).fetchone()[0]
        )
        locked_now = False
        if failures >= REDEEM_FAIL_LIMIT:
            self._conn.execute(
                "INSERT INTO redeem_locks (user_id, until) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET until = excluded.until",
                (user_id, now + REDEEM_LOCK_S),
            )
            # start counting from zero after the lock so one more typo does not instantly re-lock
            self._conn.execute("DELETE FROM redeem_attempts WHERE user_id = ?", (user_id,))
            locked_now = True
        self._conn.commit()
        return {"failures": failures, "locked_now": locked_now, "lock_seconds": REDEEM_LOCK_S if locked_now else 0}

    @offload_db
    def redeem_clear_failures(self, user_id: int) -> None:
        self._conn.execute("DELETE FROM redeem_attempts WHERE user_id = ?", (user_id,))
        self._conn.commit()

    # ---------------------------------------------------------------- the claim
    @offload_db
    def redeem_claim(self, code_hash: str, user_id: int, chat_id: int, lang: str = "en") -> dict[str, Any] | None:
        """Atomic claim (BEGIN IMMEDIATE): find by hash, verify, mark SOLD + create a PAID order.

        Returns None for EVERY failure reason (unknown / used / disabled / expired / sold on Binance) so the
        caller can show one generic message."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _now()
            row = cur.execute("SELECT * FROM qr_stock WHERE redeem_code_hash = ?", (code_hash,)).fetchone()
            if (
                not row
                or row["status"] != "AVAILABLE"
                or row["disabled"]
                or row["redeem_used_at"] is not None
                or (row["welcome_gifted_to"] is not None and int(row["welcome_gifted_to"]) != int(user_id))
                or (row["redeem_expires_at"] is not None and int(row["redeem_expires_at"]) <= now)
                or ("expires_at" in row.keys() and row["expires_at"] is not None and int(row["expires_at"]) <= now)
            ):
                self._conn.rollback()
                return None

            prod = cur.execute("SELECT * FROM products WHERE id = ? AND is_deleted = 0", (row["product_id"],)).fetchone()
            if not prod:
                self._conn.rollback()
                return None
            p_rule = str((prod["allowed_country_prefixes"] if "allowed_country_prefixes" in prod.keys() else "") or "").strip()
            if p_rule:
                from app.country_lock import phone_matches_prefixes
                vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                if not vphone or not phone_matches_prefixes(vphone, p_rule):
                    self._conn.rollback()
                    return None
            snap = prod["name_sw"] if lang == "sw" else prod["name_en"]

            order_id = None
            for _ in range(5):
                code = f"ES{datetime.now(timezone.utc).strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"
                try:
                    c2 = cur.execute(
                        """
                        INSERT INTO orders (order_code, user_id, product_id, product_name_snapshot,
                            base_price_usdt, expected_amount, expected_amount_units, payment_method,
                            status, qr_stock_id, chat_id, created_at, expires_at, paid_at)
                        VALUES (?, ?, ?, ?, ?, '0.00', 0, 'REDEEM', 'PAID', ?, ?, ?, ?, ?)
                        """,
                        (code, user_id, prod["id"], snap, prod["price_usdt"], row["id"], chat_id, now, now, now),
                    )
                    order_id = int(c2.lastrowid)
                    break
                except sqlite3.IntegrityError:
                    continue
            if order_id is None:
                self._conn.rollback()
                return None

            upd = cur.execute(
                """
                UPDATE qr_stock
                SET status = 'SOLD', sold_at = ?, redeem_used_at = ?, redeemed_by = ?, order_id = ?
                WHERE id = ? AND status = 'AVAILABLE' AND disabled = 0 AND redeem_used_at IS NULL
                """,
                (now, now, user_id, order_id, row["id"]),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return None

            order = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            item = dict(cur.execute("SELECT * FROM qr_stock WHERE id = ?", (row["id"],)).fetchone())
            remaining = self._sellable_count_unlocked(cur, int(prod["id"]))
            self._conn.commit()
            return {"order": order, "qr_item": item, "remaining_stock": remaining, "product": dict(prod)}
        except Exception:
            self._conn.rollback()
            raise
