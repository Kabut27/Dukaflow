"""Extended operations persistence (mixed into Database): Reseller Bulk Purchase & Fraud Metrics."""
from __future__ import annotations

import logging
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

from app.db_async import offload_db
from app.pricing import resolve_qty_pricing

logger = logging.getLogger(__name__)


def _now_ts() -> int:
    return int(time.time())


def _to_units(amount: str | Decimal) -> int:
    return int((Decimal(str(amount)) * 10000).to_integral_value(ROUND_HALF_UP))


class OpsExtMixin:
    _conn: sqlite3.Connection

    @offload_db
    def reseller_bulk_purchase_atomic(
        self,
        user_id: int,
        chat_id: int,
        product_id: int,
        quantity: int,
        lang: str = "en",
        expected_units: int | None = None,
    ) -> dict[str, Any]:
        """Atomically deduct wallet balance and claim up to 50 FIFO stock items for a VIP reseller."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            u_row = cur.execute(
                "SELECT wallet_units, reseller_discount_pct FROM users WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
            vip_pct = max(0, min(80, int(u_row["reseller_discount_pct"] or 0) if u_row else 0))
            if vip_pct <= 0:
                self._conn.rollback()
                return {"ok": False, "error": "not_reseller"}

            prod = cur.execute(
                "SELECT * FROM products WHERE id = ? AND is_active = 1 AND is_deleted = 0 "
                "AND vendor_id IS NULL AND COALESCE(local_price_only, 0) = 0 AND COALESCE(product_type, 'ESIM') NOT IN ('MANUAL', 'XUI', 'XUI_FILE', 'SSH_FILE')",
                (int(product_id),),
            ).fetchone()
            if not prod:
                self._conn.rollback()
                return {"ok": False, "error": "not_found"}
            p_rule = str((prod["allowed_country_prefixes"] if "allowed_country_prefixes" in prod.keys() else "") or "").strip()
            if p_rule:
                from app.country_lock import phone_matches_prefixes
                vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                if not vphone or not phone_matches_prefixes(vphone, p_rule):
                    self._conn.rollback()
                    return {"ok": False, "error": "country_blocked"}

            qty = max(1, min(50, int(quantity)))
            qr_rows = cur.execute(
                """
                SELECT * FROM qr_stock
                WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                  AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(product_id), qty),
            ).fetchall()
            if len(qr_rows) < qty:
                self._conn.rollback()
                return {"ok": False, "error": "out_of_stock", "available": len(qr_rows)}

            p_cat = prod["category"] if "category" in prod.keys() else "Global"
            fl_pct = self._get_active_flash_pct_unlocked(int(prod["id"]), p_cat)
            pr_res = resolve_qty_pricing(
                prod["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=self._get_bundle_tiers_unlocked(), flash_pct=fl_pct
            )
            final_price = pr_res.subtotal_usdt
            cost_units = _to_units(final_price)
            if expected_units is not None and cost_units != int(expected_units):
                self._conn.rollback()
                return {"ok": False, "error": "price_changed", "needed_usdt": final_price}
            bal_units = int(u_row["wallet_units"] or 0)
            if bal_units < cost_units:
                self._conn.rollback()
                return {
                    "ok": False,
                    "error": "insufficient_balance",
                    "balance_usdt": (Decimal(bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                    "needed_usdt": final_price,
                    "short_usdt": (Decimal(cost_units - bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_CEILING),
                }

            now = _now_ts()
            snap_name = prod["name_sw"] if lang == "sw" else prod["name_en"]
            if qty > 1:
                snap_name = f"{snap_name} (x{qty})"

            order_id: int | None = None
            order_code = ""
            for _ in range(5):
                order_code = f"ES{datetime.now(timezone.utc).strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"
                try:
                    cur.execute(
                        """
                        INSERT INTO orders (
                            order_code, user_id, product_id, product_name_snapshot,
                            base_price_usdt, expected_amount, expected_amount_units, payment_method, status,
                            tx_uid, tx_id, qr_stock_id, chat_id, created_at, expires_at, paid_at,
                            currency, quantity
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'WALLET', 'PAID', ?, ?, ?, ?, ?, ?, ?, 'USDT', ?)
                        """,
                        (
                            order_code, int(user_id), int(product_id), snap_name,
                            prod["price_usdt"], f"{final_price:.2f}", cost_units,
                            f"WALLET:{order_code}", f"WALLET:{order_code}",
                            int(qr_rows[0]["id"]), int(chat_id), now, now, now, qty,
                        ),
                    )
                    order_id = int(cur.lastrowid)
                    _sc_r = cur.execute("SELECT source_channel FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                    if _sc_r and _sc_r["source_channel"]:
                        cur.execute("UPDATE orders SET source_channel = ? WHERE id = ?", (_sc_r["source_channel"], order_id))
                    break
                except sqlite3.IntegrityError:
                    continue
            if order_id is None:
                self._conn.rollback()
                raise RuntimeError("Could not allocate unique reseller order code")

            for qr_r in qr_rows:
                cur.execute(
                    "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                    (order_id, now, int(qr_r["id"])),
                )
            new_units = bal_units - cost_units
            cur.execute(
                "UPDATE users SET wallet_units = ?, updated_at = ? WHERE user_id = ?",
                (new_units, now, int(user_id)),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'PURCHASE', ?, ?)",
                (int(user_id), -cost_units, f"Reseller Bulk #{order_code} (x{qty})", now),
            )
            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (int(product_id),),
            ).fetchone()[0]
            order_dict = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            qr_items = [dict(r) for r in qr_rows]
            return {
                "ok": True,
                "order": order_dict,
                "qr_items": qr_items,
                "remaining_stock": int(remaining),
                "new_balance_usdt": (Decimal(new_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_reseller_orders_export(self, user_id: int, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT order_code, product_name_snapshot, quantity, expected_amount, expected_amount_tzs,
                   payment_method, status, created_at, paid_at, refunded_at
            FROM orders
            WHERE user_id = ? AND status IN ('PAID', 'PAID_NO_STOCK')
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(user_id), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_fraud_metrics(self) -> dict[str, Any]:
        """Compute security / velocity metrics for the Owner Fraud & Abuse Monitor (F5)."""
        now = _now_ts()
        h1 = now - 3600
        h24 = now - 86400
        cur = self._conn.cursor()

        def _val(sql: str, params: tuple = ()) -> int:
            return int(cur.execute(sql, params).fetchone()[0] or 0)

        def _setting(k: str, d: str = "0") -> str:
            r = cur.execute("SELECT value FROM bot_settings WHERE key = ?", (k,)).fetchone()
            return str(r["value"]) if r else d

        return {
            "new_users_1h": _val("SELECT COUNT(*) FROM users WHERE created_at >= ?", (h1,)),
            "new_users_24h": _val("SELECT COUNT(*) FROM users WHERE created_at >= ?", (h24,)),
            "rejected_24h": _val("SELECT COUNT(*) FROM orders WHERE status = 'REJECTED' AND created_at >= ?", (h24,)),
            "expired_24h": _val("SELECT COUNT(*) FROM orders WHERE status = 'EXPIRED' AND created_at >= ?", (h24,)),
            "cancelled_24h": _val("SELECT COUNT(*) FROM orders WHERE status = 'CANCELLED' AND created_at >= ?", (h24,)),
            "redeem_fails_24h": _val("SELECT COUNT(*) FROM redeem_attempts WHERE ok = 0 AND ts >= ?", (h24,)),
            "active_redeem_locks": _val("SELECT COUNT(*) FROM redeem_locks WHERE until > ?", (now,)),
            "dup_proof_hashes": _val(
                "SELECT COUNT(*) FROM (SELECT dhash FROM proof_hashes GROUP BY dhash HAVING COUNT(DISTINCT order_code) > 1)"
            ),
            "unmatched_deposits": _val("SELECT COUNT(*) FROM unmatched_deposits"),
            "banned_users": _val("SELECT COUNT(*) FROM users WHERE is_banned = 1"),
            "awaiting_orders": _val("SELECT COUNT(*) FROM orders WHERE status = 'AWAITING_APPROVAL'"),
            "awaiting_topups": _val("SELECT COUNT(*) FROM wallet_topups WHERE status = 'AWAITING_APPROVAL'"),
            "welcome_gift_on": _setting("new_user_auto_redeem", "0").strip().lower() in ("1", "true", "on", "yes"),
            "store_locked": _setting("locked", "0") == "1",
        }
