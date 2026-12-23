"""Lifecycle, Batch Tagging, Bundle Tiers, Post-Purchase Feedback & Renew persistence (mixed into Database)."""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from app.db_async import offload_db
from app.pricing import parse_bundle_tiers


def _ts_now() -> int:
    return int(time.time())


class LifecycleMixin:
    _conn: sqlite3.Connection

    def _get_bundle_tiers_unlocked(self) -> list[tuple[int, int]]:
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'bundle_tiers'").fetchone()
        return parse_bundle_tiers(str(row["value"]) if row else "")

    @offload_db
    def get_bundle_tiers(self) -> list[tuple[int, int]]:
        return self._get_bundle_tiers_unlocked()

    def _get_flash_sale_unlocked(self) -> dict[str, Any] | None:
        from app.pricing import parse_flash_sale
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'flash_sale_cfg'").fetchone()
        return parse_flash_sale(str(row["value"]) if row else "")

    def _get_active_flash_pct_unlocked(
        self, product_id: int | None = None, category: str | None = None
    ) -> int:
        from app.pricing import active_flash_pct
        return active_flash_pct(self._get_flash_sale_unlocked(), product_id=product_id, category=category)

    @offload_db
    def get_flash_sale(self) -> dict[str, Any] | None:
        return self._get_flash_sale_unlocked()

    @offload_db
    def set_flash_sale(self, cfg: dict[str, Any] | None) -> None:
        import json
        if not cfg:
            self._conn.execute("DELETE FROM bot_settings WHERE key = 'flash_sale_cfg'")
        else:
            raw = json.dumps(cfg, separators=(",", ":"))
            self._conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES ('flash_sale_cfg', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (raw,),
            )
        self._conn.commit()

    @offload_db
    def get_active_flash_pct(self, product_id: int | None = None, category: str | None = None) -> int:
        return self._get_active_flash_pct_unlocked(product_id=product_id, category=category)

    # ---------------------- Loyalty Tiers & Auto-Cashback (F10) ----------------------
    def _get_loyalty_tiers_unlocked(self) -> list[tuple[Any, int]]:
        from app.pricing import parse_loyalty_tiers
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'loyalty_tiers'").fetchone()
        return parse_loyalty_tiers(str(row["value"]) if row else "")

    @offload_db
    def get_loyalty_tiers(self) -> list[tuple[Any, int]]:
        return self._get_loyalty_tiers_unlocked()

    @offload_db
    def set_loyalty_tiers(self, raw_tiers: str) -> list[tuple[Any, int]]:
        from app.pricing import format_loyalty_tiers, parse_loyalty_tiers
        tiers = parse_loyalty_tiers(raw_tiers)
        if not tiers:
            self._conn.execute("DELETE FROM bot_settings WHERE key = 'loyalty_tiers'")
            self._conn.execute("DELETE FROM bot_settings WHERE key = 'loyalty_enabled_at'")
        else:
            val = format_loyalty_tiers(tiers)
            self._conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES ('loyalty_tiers', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (val,),
            )
            prev_ts = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'loyalty_enabled_at'").fetchone()
            if not prev_ts or not str(prev_ts["value"]).isdigit():
                self._conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES ('loyalty_enabled_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(_ts_now()),),
                )
        self._conn.commit()
        return tiers

    def _user_lifetime_spend_unlocked(self, cur: sqlite3.Cursor, user_id: int, default_tzs_rate: int = 2700):
        from decimal import Decimal, ROUND_HALF_UP
        r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
        fallback_rate = max(1, int(default_tzs_rate))
        try:
            tzs_rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback_rate
        except (TypeError, ValueError):
            tzs_rate = fallback_rate

        row = cur.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN payment_method NOT IN ('REDEEM', 'SELCOM_LIPA', 'DALIPAY') THEN expected_amount_units ELSE 0 END), 0) AS usdt_units,
                COALESCE(SUM(CASE WHEN payment_method IN ('SELCOM_LIPA', 'DALIPAY') THEN COALESCE(expected_amount_tzs, 0) ELSE 0 END), 0) AS tzs_sum
            FROM orders
            WHERE user_id = ? AND status IN ('PAID', 'PAID_NO_STOCK') AND payment_method != 'REDEEM' AND refunded_at IS NULL AND replacement_for_order_id IS NULL
            """,
            (int(user_id),),
        ).fetchone()
        usdt_part = Decimal(int(row["usdt_units"] or 0)) / Decimal(10000)
        tzs_part = Decimal(int(row["tzs_sum"] or 0)) / Decimal(tzs_rate)
        return (usdt_part + tzs_part).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), tzs_rate

    @offload_db
    def get_user_loyalty_status(self, user_id: int, default_tzs_rate: int = 2700) -> dict[str, Any]:
        from app.pricing import resolve_loyalty_tier
        tiers = self._get_loyalty_tiers_unlocked()
        if not tiers:
            return {"enabled": False}
        spend, _ = self._user_lifetime_spend_unlocked(self._conn.cursor(), user_id, default_tzs_rate)
        res = resolve_loyalty_tier(spend, tiers)
        res["enabled"] = True
        return res

    @offload_db
    def credit_loyalty_cashback(self, order_id: int, default_tzs_rate: int = 2700) -> dict[str, Any] | None:
        """Atomically credit Loyalty Cashback once for a fresh-money PAID order (excludes REDEEM & WALLET)."""
        from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
        from app.pricing import resolve_loyalty_tier

        tiers = self._get_loyalty_tiers_unlocked()
        if not tiers:
            return None

        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                """
                SELECT o.* FROM orders o JOIN products p ON p.id = o.product_id
                WHERE o.id = ? AND o.status = 'PAID' AND o.refunded_at IS NULL
                  AND o.payment_method NOT IN ('REDEEM', 'WALLET')
                  AND COALESCE(o.cashback_credited, 0) = 0
                  AND o.vendor_id IS NULL AND p.vendor_id IS NULL
                """,
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None

            uid = int(order["user_id"])
            spend, tzs_rate = self._user_lifetime_spend_unlocked(cur, uid, default_tzs_rate)
            tier_info = resolve_loyalty_tier(spend, tiers)
            pct = int(tier_info["cashback_pct"] or 0)

            base_units = int(order["expected_amount_units"] or 0)
            if base_units <= 0:
                if order["payment_method"] in ("SELCOM_LIPA", "DALIPAY") and int(order["expected_amount_tzs"] or 0) > 0:
                    eq_usdt = (Decimal(int(order["expected_amount_tzs"])) / Decimal(tzs_rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    base_units = int((eq_usdt * 10000).to_integral_value(ROUND_HALF_UP))
                else:
                    base_units = int((Decimal(str(order["expected_amount"])) * 10000).to_integral_value(ROUND_HALF_UP))

            cb_units = (base_units * pct) // 100 if pct > 0 else 0
            # Round down to whole cents (>= 0.01 USDT = 100 units)
            cb_units = (cb_units // 100) * 100

            cur.execute("UPDATE orders SET cashback_credited = 1 WHERE id = ?", (int(order_id),))
            if cb_units < 100:
                self._conn.commit()
                return None

            now = _ts_now()
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (cb_units, now, uid),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'CASHBACK', ?, ?)",
                (uid, cb_units, f"Loyalty {tier_info['tier_name']} #{order['order_code']} ({pct}%)", now),
            )
            bal_row = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (uid,)).fetchone()
            self._conn.commit()
            return {
                "user_id": uid,
                "chat_id": int(order["chat_id"]),
                "order_code": str(order["order_code"]),
                "badge": tier_info["badge"],
                "tier_name": tier_info["tier_name"],
                "pct": pct,
                "spend_usdt": spend,
                "cashback_usdt": (Decimal(cb_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_uncredited_cashback_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        """Paid orders created/paid after loyalty_enabled_at whose cashback was missed (crash recovery)."""
        if not self._get_loyalty_tiers_unlocked():
            return []
        en_row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'loyalty_enabled_at'").fetchone()
        if not en_row or not str(en_row["value"]).isdigit():
            return []
        since_ts = int(en_row["value"])
        rows = self._conn.execute(
            """
            SELECT o.* FROM orders o JOIN products p ON p.id = o.product_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.payment_method NOT IN ('REDEEM', 'WALLET')
              AND COALESCE(o.cashback_credited, 0) = 0
              AND o.vendor_id IS NULL AND p.vendor_id IS NULL
              AND COALESCE(o.paid_at, o.created_at) >= ?
            ORDER BY paid_at ASC
            LIMIT ?
            """,
            (since_ts, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_loyalty_summary(self, default_tzs_rate: int = 2700) -> dict[str, Any]:
        from decimal import Decimal, ROUND_HALF_UP
        from app.pricing import resolve_loyalty_tier

        tiers = self._get_loyalty_tiers_unlocked()
        cur = self._conn.cursor()
        cb_row = cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_units), 0) FROM wallet_transactions WHERE tx_type = 'CASHBACK'"
        ).fetchone()
        cb_cnt = int(cb_row[0] or 0)
        cb_usdt = (Decimal(int(cb_row[1] or 0)) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        tier_counts: dict[str, int] = {}
        if tiers:
            r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
            fallback_rate = max(1, int(default_tzs_rate))
            try:
                tzs_rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback_rate
            except (TypeError, ValueError):
                tzs_rate = fallback_rate
            spends = cur.execute(
                """
                SELECT user_id,
                       COALESCE(SUM(CASE WHEN payment_method NOT IN ('REDEEM', 'SELCOM_LIPA', 'DALIPAY') THEN expected_amount_units ELSE 0 END), 0) AS usdt_units,
                       COALESCE(SUM(CASE WHEN payment_method IN ('SELCOM_LIPA', 'DALIPAY') THEN COALESCE(expected_amount_tzs, 0) ELSE 0 END), 0) AS tzs_sum
                FROM orders
                WHERE status IN ('PAID', 'PAID_NO_STOCK') AND payment_method != 'REDEEM' AND refunded_at IS NULL AND replacement_for_order_id IS NULL
                GROUP BY user_id
                """
            ).fetchall()
            for r in spends:
                sp = Decimal(int(r["usdt_units"] or 0)) / Decimal(10000) + Decimal(int(r["tzs_sum"] or 0)) / Decimal(tzs_rate)
                ti = resolve_loyalty_tier(sp, tiers)
                if ti["cashback_pct"] > 0:
                    lbl = f"{ti['badge']} {ti['tier_name']}"
                    tier_counts[lbl] = tier_counts.get(lbl, 0) + 1

        return {
            "enabled": bool(tiers),
            "tiers": tiers,
            "cashback_tx_count": cb_cnt,
            "total_cashback_usdt": cb_usdt,
            "tier_counts": tier_counts,
        }

    @offload_db
    def update_xui_product_config(
        self,
        product_id: int,
        inbound_id: int,
        gb_limit: float,
        protocol: str = "vless",
        host: str = "",
        sni: str = "",
        port: int = 0,
    ) -> bool:
        ib = max(0, int(inbound_id))
        gb = max(0.0, min(10000.0, float(gb_limit)))
        pr = (protocol or "vless").strip().lower()
        if pr not in ("vless", "vmess", "trojan"):
            pr = "vless"
        h_val = (host or "").strip()[:180]
        s_val = (sni or "").strip()[:180]
        pt_val = int(port or 0)
        if pt_val < 0 or pt_val > 65535:
            pt_val = 0
        cur = self._conn.execute(
            "UPDATE products SET xui_inbound_id = ?, xui_gb_limit = ?, xui_protocol = ?, xui_host = ?, xui_sni = ?, xui_port = ? "
            "WHERE id = ?",
            (ib, gb, pr, h_val, s_val, pt_val, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0
    @offload_db
    def mark_xui_order_delivered(self, order_id: int) -> None:
        """Mark XUI order delivered ONLY after Telegram accepts the customer message."""
        import time as _t
        self._conn.execute(
            "UPDATE orders SET delivered_at = COALESCE(delivered_at, ?) WHERE id = ?",
            (int(_t.time()), int(order_id)),
        )
        self._conn.commit()

    @offload_db
    def update_product_validity_days(self, product_id: int, days: int) -> bool:
        val = max(0, min(3650, int(days)))
        cur = self._conn.execute(
            "UPDATE products SET validity_days = ? WHERE id = ? AND is_deleted = 0",
            (val, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------------- Supplier Batch Tagging ----------------------
    @offload_db
    def set_stock_batch_tag(self, item_ids: list[int], batch_tag: str) -> int:
        clean = (batch_tag or "").strip()[:48]
        ids = [int(i) for i in item_ids if int(i) > 0]
        if not clean or not ids:
            return 0
        updated = 0
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            cur = self._conn.execute(
                f"UPDATE qr_stock SET batch_tag = ? WHERE id IN ({ph})",
                [clean, *chunk],
            )
            updated += cur.rowcount
        self._conn.commit()
        return updated

    @offload_db
    def list_stock_batches(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT q.batch_tag,
                   COUNT(*) AS total,
                   SUM(CASE WHEN q.status = 'AVAILABLE' AND q.disabled = 0 THEN 1 ELSE 0 END) AS avail,
                   SUM(CASE WHEN q.status = 'SOLD' AND q.disabled = 0 THEN 1 ELSE 0 END) AS sold,
                   SUM(CASE WHEN q.disabled = 1 THEN 1 ELSE 0 END) AS dis,
                   MAX(q.created_at) AS last_added,
                   MIN(CASE WHEN q.status = 'AVAILABLE' AND q.disabled = 0 THEN q.expires_at END) AS next_exp,
                   MAX(COALESCE(q.cost_units, 0)) AS cost_units,
                   MIN(p.name_en) AS product_name
            FROM qr_stock q
            JOIN products p ON p.id = q.product_id
            WHERE q.batch_tag IS NOT NULL AND TRIM(q.batch_tag) != ''
            GROUP BY q.batch_tag
            ORDER BY last_added DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def disable_stock_batch(self, batch_tag: str) -> int:
        clean = (batch_tag or "").strip()[:48]
        if not clean:
            return 0
        now = _ts_now()
        cur = self._conn.execute(
            "UPDATE qr_stock SET disabled = 1, disabled_at = ? "
            "WHERE batch_tag = ? AND status = 'AVAILABLE' AND disabled = 0",
            (now, clean),
        )
        self._conn.commit()
        return int(cur.rowcount)

    @offload_db
    def set_batch_expiry(self, batch_tag: str, expires_at: int | None) -> int:
        """F6: Set or clear expires_at (UTC unix ts) on all AVAILABLE items in a supplier batch."""
        clean = (batch_tag or "").strip()[:48]
        if not clean:
            return 0
        cur = self._conn.execute(
            "UPDATE qr_stock SET expires_at = ? "
            "WHERE batch_tag = ? AND status = 'AVAILABLE' AND disabled = 0",
            (int(expires_at) if expires_at else None, clean),
        )
        self._conn.commit()
        return int(cur.rowcount)

    @offload_db
    def set_batch_cost(self, batch_tag: str, cost_usdt: str | float | int) -> int:
        """F7: Set unit cost (in USDT, stored as 1/10000 integer units) on all items in a supplier batch."""
        from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
        clean = (batch_tag or "").strip()[:48]
        if not clean:
            return 0
        try:
            dec = Decimal(str(cost_usdt).strip().replace(",", "."))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Invalid cost") from exc
        if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("100000"):
            raise ValueError("Cost must be between 0 and 100000 USDT")
        units = int((dec * 10000).to_integral_value(ROUND_HALF_UP))
        cur = self._conn.execute(
            "UPDATE qr_stock SET cost_units = ? WHERE batch_tag = ?",
            (units, clean),
        )
        self._conn.commit()
        return int(cur.rowcount)

    @offload_db
    def get_profit_report(self, default_tzs_rate: int = 2700) -> dict[str, Any]:
        """F7: Compute revenue, COGS, net profit, margin %, gift COGS, inventory capital & top batches."""
        import os
        from datetime import datetime, timezone
        from decimal import Decimal, ROUND_HALF_UP
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        tz_name = os.getenv("DISPLAY_TIMEZONE", "Africa/Dar_es_Salaam").strip() or "Africa/Dar_es_Salaam"
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            tz = timezone.utc
        now_dt = datetime.now(tz)
        day_ts = int(now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        month_ts = int(now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())

        cur = self._conn.cursor()
        r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
        fallback_rate = max(1, int(default_tzs_rate))
        try:
            tzs_rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback_rate
        except (TypeError, ValueError):
            tzs_rate = fallback_rate

        def _period_stats(since_ts: int | None) -> dict[str, Any]:
            where = "o.status IN ('PAID', 'PAID_NO_STOCK') AND o.refunded_at IS NULL AND COALESCE(o.stats_cleared, 0) = 0 AND o.replacement_for_order_id IS NULL"
            params: list[Any] = []
            if since_ts is not None:
                where += " AND o.paid_at >= ?"
                params.append(since_ts)
            rows = cur.execute(
                f"""
                SELECT o.payment_method, o.expected_amount_units, o.expected_amount_tzs,
                       o.vendor_id, o.vendor_commission_units, p.vendor_id AS prod_vendor_id,
                       COALESCE(qc.order_cost_units, 0) AS cost_units,
                       COALESCE(qc.costed_items, 0) AS costed_items,
                       COALESCE(qc.sold_items, 0) AS sold_items
                FROM orders o
                LEFT JOIN products p ON p.id = o.product_id
                LEFT JOIN (
                    SELECT COALESCE(gift_order_id, order_id) AS eff_oid,
                           COUNT(*) AS sold_items,
                           SUM(COALESCE(cost_units, 0)) AS order_cost_units,
                           SUM(CASE WHEN COALESCE(cost_units, 0) > 0 THEN 1 ELSE 0 END) AS costed_items
                    FROM qr_stock
                    WHERE disabled = 0
                      AND (gift_order_id IS NOT NULL OR (status = 'SOLD' AND order_id IS NOT NULL))
                    GROUP BY COALESCE(gift_order_id, order_id)
                ) qc ON qc.eff_oid = o.id
                WHERE {where}
                """,
                params,
            ).fetchall()

            rev_total = Decimal("0")
            cogs_total = Decimal("0")
            costed_rev = Decimal("0")
            costed_cogs = Decimal("0")
            gift_cogs = Decimal("0")
            paid_orders = 0
            costed_orders = 0

            for r in rows:
                c_dec = Decimal(int(r["cost_units"] or 0)) / Decimal(10000)
                if r["payment_method"] == "REDEEM":
                    gift_cogs += c_dec
                    continue
                paid_orders += 1
                is_v = r["vendor_id"] is not None or r["prod_vendor_id"] is not None
                if is_v:
                    o_rev = Decimal(int(r["vendor_commission_units"] or 0)) / Decimal(10000)
                    c_dec = Decimal("0")
                elif r["payment_method"] in ("SELCOM_LIPA", "DALIPAY"):
                    o_rev = Decimal(int(r["expected_amount_tzs"] or 0)) / Decimal(tzs_rate)
                else:
                    o_rev = Decimal(int(r["expected_amount_units"] or 0)) / Decimal(10000)
                rev_total += o_rev
                cogs_total += c_dec
                if is_v or int(r["costed_items"] or 0) > 0:
                    costed_orders += 1
                    costed_rev += o_rev
                    costed_cogs += c_dec

            q2 = Decimal("0.01")
            costed_profit = (costed_rev - costed_cogs).quantize(q2, rounding=ROUND_HALF_UP)
            margin_pct = (
                ((costed_rev - costed_cogs) * Decimal(100) / costed_rev).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                if costed_rev > 0
                else Decimal("0.0")
            )
            return {
                "paid_orders": paid_orders,
                "costed_orders": costed_orders,
                "rev_usdt": rev_total.quantize(q2, rounding=ROUND_HALF_UP),
                "cogs_usdt": cogs_total.quantize(q2, rounding=ROUND_HALF_UP),
                "costed_rev_usdt": costed_rev.quantize(q2, rounding=ROUND_HALF_UP),
                "profit_usdt": costed_profit,
                "margin_pct": margin_pct,
                "gift_cogs_usdt": gift_cogs.quantize(q2, rounding=ROUND_HALF_UP),
            }

        inv_units = int(
            cur.execute(
                "SELECT COALESCE(SUM(cost_units), 0) FROM qr_stock WHERE status = 'AVAILABLE' AND disabled = 0 "
                "AND gift_order_id IS NULL AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))"
            ).fetchone()[0]
            or 0
        )
        inv_cost = (Decimal(inv_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        batch_rows = cur.execute(
            """
            SELECT q.batch_tag,
                   MIN(p.name_en) AS product_name,
                   MAX(COALESCE(q.cost_units, 0)) AS unit_cost_units,
                   SUM(CASE WHEN q.status = 'AVAILABLE' AND q.disabled = 0 THEN 1 ELSE 0 END) AS avail,
                   SUM(CASE WHEN q.status = 'SOLD' AND q.disabled = 0 THEN 1 ELSE 0 END) AS sold,
                   SUM(CASE WHEN q.status = 'SOLD' AND q.disabled = 0 AND o.status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(o.stats_cleared, 0) = 0 AND o.payment_method != 'REDEEM' THEN COALESCE(q.cost_units, 0) ELSE 0 END) AS sold_cogs_units,
                   SUM(CASE WHEN q.status = 'SOLD' AND q.disabled = 0 AND o.status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(o.stats_cleared, 0) = 0 AND o.payment_method NOT IN ('REDEEM', 'SELCOM_LIPA', 'DALIPAY') AND o.vendor_id IS NULL AND p.vendor_id IS NULL
                            THEN CASE WHEN COALESCE(o.quantity, 1) > 0 THEN CAST(o.expected_amount_units AS REAL) / o.quantity ELSE o.expected_amount_units END
                            ELSE 0 END) AS rev_usdt_units,
                   SUM(CASE WHEN q.status = 'SOLD' AND q.disabled = 0 AND o.status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(o.stats_cleared, 0) = 0 AND o.payment_method IN ('SELCOM_LIPA', 'DALIPAY') AND o.vendor_id IS NULL AND p.vendor_id IS NULL
                            THEN CASE WHEN COALESCE(o.quantity, 1) > 0 THEN CAST(COALESCE(o.expected_amount_tzs, 0) AS REAL) / o.quantity ELSE COALESCE(o.expected_amount_tzs, 0) END
                            ELSE 0 END) AS rev_tzs
            FROM qr_stock q
            JOIN products p ON p.id = q.product_id
            LEFT JOIN orders o ON o.id = COALESCE(q.gift_order_id, q.order_id) AND o.refunded_at IS NULL AND COALESCE(o.stats_cleared, 0) = 0 AND o.replacement_for_order_id IS NULL
            WHERE q.batch_tag IS NOT NULL AND TRIM(q.batch_tag) != ''
            GROUP BY q.batch_tag
            ORDER BY MAX(q.created_at) DESC
            LIMIT 10
            """
        ).fetchall()
        batches = []
        for b in batch_rows:
            u_cost = (Decimal(int(b["unit_cost_units"] or 0)) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            b_rev = (
                Decimal(int(b["rev_usdt_units"] or 0)) / Decimal(10000)
                + Decimal(int(b["rev_tzs"] or 0)) / Decimal(tzs_rate)
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            b_cogs = (Decimal(int(b["sold_cogs_units"] or 0)) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            batches.append({
                "batch_tag": str(b["batch_tag"]),
                "product_name": str(b["product_name"]),
                "unit_cost": u_cost,
                "avail": int(b["avail"] or 0),
                "sold": int(b["sold"] or 0),
                "rev_usdt": b_rev,
                "cogs_usdt": b_cogs,
                "profit_usdt": (b_rev - b_cogs).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            })

        return {
            "tzs_rate": tzs_rate,
            "today": _period_stats(day_ts),
            "month": _period_stats(month_ts),
            "all": _period_stats(None),
            "inventory_cost_usdt": inv_cost,
            "batches": batches,
        }

    @offload_db
    def disable_expired_stock(self) -> list[dict[str, Any]]:
        """F6: Auto-disable any AVAILABLE stock item whose expires_at has passed. Returns summary by product/batch."""
        now = _ts_now()
        rows = self._conn.execute(
            """
            SELECT q.id, q.product_id, COALESCE(NULLIF(TRIM(q.batch_tag), ''), 'untagged') AS batch_tag,
                   p.name_en AS product_name
            FROM qr_stock q
            JOIN products p ON p.id = q.product_id
            WHERE q.status = 'AVAILABLE' AND q.disabled = 0
              AND q.expires_at IS NOT NULL AND q.expires_at <= ?
            """,
            (now,),
        ).fetchall()
        if not rows:
            return []
        ids = [int(r["id"]) for r in rows]
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            self._conn.execute(
                f"UPDATE qr_stock SET disabled = 1, disabled_at = ? WHERE id IN ({ph}) AND status = 'AVAILABLE' AND disabled = 0",
                [now, *chunk],
            )
        self._conn.commit()
        summary: dict[tuple[str, str], int] = {}
        for r in rows:
            k = (str(r["product_name"]), str(r["batch_tag"]))
            summary[k] = summary.get(k, 0) + 1
        return [{"product_name": k[0], "batch_tag": k[1], "count": v} for k, v in summary.items()]

    @offload_db
    def get_expiring_soon_stock(
        self, within_seconds: int = 3 * 86400, cooldown_s: int = 24 * 3600
    ) -> list[dict[str, Any]]:
        """F6: Return available batches/products expiring within `within_seconds`, respecting 24h cooldown."""
        now = _ts_now()
        horizon = now + max(3600, int(within_seconds))
        rows = self._conn.execute(
            """
            SELECT q.product_id,
                   COALESCE(NULLIF(TRIM(q.batch_tag), ''), 'untagged') AS batch_tag,
                   p.name_en AS product_name,
                   COUNT(*) AS cnt,
                   MIN(q.expires_at) AS min_exp
            FROM qr_stock q
            JOIN products p ON p.id = q.product_id
            WHERE q.status = 'AVAILABLE' AND q.disabled = 0
              AND q.expires_at IS NOT NULL AND q.expires_at > ? AND q.expires_at <= ?
            GROUP BY q.product_id, COALESCE(NULLIF(TRIM(q.batch_tag), ''), 'untagged')
            ORDER BY min_exp ASC
            LIMIT 20
            """,
            (now, horizon),
        ).fetchall()
        alerts: list[dict[str, Any]] = []
        for r in rows:
            key = f"exp_soon_alert:{r['product_id']}:{r['batch_tag']}"
            prev = self._conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            last_ts = int(prev["value"]) if prev and str(prev["value"]).isdigit() else 0
            if now - last_ts >= cooldown_s:
                self._conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(now)),
                )
                alerts.append({
                    "product_name": str(r["product_name"]),
                    "batch_tag": str(r["batch_tag"]),
                    "count": int(r["cnt"]),
                    "min_exp": int(r["min_exp"]),
                })
        if alerts:
            self._conn.commit()
        return alerts

    # ---------------------- Post-Purchase Feedback ----------------------
    @offload_db
    def get_feedback_candidates(
        self, min_age_seconds: int = 86400, max_age_seconds: int = 259200, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Orders delivered 24h-72h ago that haven't received a feedback check-in yet."""
        now = _ts_now()
        lo = now - int(max_age_seconds)
        hi = now - int(min_age_seconds)
        rows = self._conn.execute(
            """
            SELECT o.id, o.order_code, o.user_id, o.chat_id, o.product_name_snapshot,
                   COALESCE(u.lang, 'en') AS lang
            FROM orders o
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'PAID'
              AND o.delivered_at IS NOT NULL
              AND o.delivered_at BETWEEN ? AND ?
              AND o.feedback_sent_at IS NULL
              AND COALESCE(u.is_banned, 0) = 0
              AND COALESCE(u.is_blocked, 0) = 0
            ORDER BY o.delivered_at ASC
            LIMIT ?
            """,
            (lo, hi, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_feedback_sent(self, order_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE orders SET feedback_sent_at = ? WHERE id = ? AND feedback_sent_at IS NULL",
            (_ts_now(), int(order_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def record_order_feedback(self, order_id: int, user_id: int, rating: int) -> dict[str, Any] | None:
        val = 1 if int(rating) > 0 else -1
        cur = self._conn.execute(
            "UPDATE orders SET feedback_rating = ? WHERE id = ? AND user_id = ? AND feedback_rating IS NULL",
            (val, int(order_id), int(user_id)),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_feedback_stats(self) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT
              SUM(CASE WHEN feedback_rating = 1 THEN 1 ELSE 0 END) AS good,
              SUM(CASE WHEN feedback_rating = -1 THEN 1 ELSE 0 END) AS issue
            FROM orders
            """
        ).fetchone()
        return {"good": int(row["good"] or 0), "issue": int(row["issue"] or 0)}

    # ---------------------- Renew / Upsell Reminders (F9) ----------------------
    @offload_db
    def get_renew_candidates(self, limit: int = 20) -> list[dict[str, Any]]:
        """Delivered orders nearing their product's validity_days where user hasn't already renewed."""
        now = _ts_now()
        rows = self._conn.execute(
            """
            SELECT o.id, o.order_code, o.user_id, o.chat_id, o.product_id, o.product_name_snapshot,
                   o.delivered_at, o.xui_client_uuid, o.renew_target_order_id,
                   p.validity_days, p.name_en, p.name_sw,
                   COALESCE(u.lang, 'en') AS lang
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.delivered_at IS NOT NULL
              AND o.renew_reminded_at IS NULL
              AND p.validity_days > 0
              AND p.is_active = 1
              AND p.is_deleted = 0
              AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'
              AND (p.vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = p.vendor_id AND v.status = 'ACTIVE'))
              AND COALESCE(u.is_banned, 0) = 0
              AND COALESCE(u.is_blocked, 0) = 0
              AND (
                  COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI')
                  OR EXISTS (
                      SELECT 1 FROM qr_stock q
                      WHERE q.product_id = p.id AND q.status = 'AVAILABLE'
                        AND q.disabled = 0 AND q.reserve_for_redeem = 0
                        AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER))
                  )
              )
              AND ? >= o.delivered_at + (
                  CASE WHEN p.validity_days >= 2 THEN (p.validity_days - 1) * 86400 ELSE 64800 END
              )
              AND ? <= o.delivered_at + (p.validity_days + 2) * 86400
              AND NOT EXISTS (
                  SELECT 1 FROM orders o2
                  WHERE o2.user_id = o.user_id
                    AND o2.product_id = o.product_id
                    AND o2.id != o.id
                    AND o2.created_at > o.delivered_at
                    AND o2.status IN ('PAID', 'PAID_NO_STOCK', 'PENDING', 'AWAITING_APPROVAL')
              )
            ORDER BY o.delivered_at ASC
            LIMIT ?
            """,
            (now, now, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_renew_reminded(self, order_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE orders SET renew_reminded_at = ? WHERE id = ? AND renew_reminded_at IS NULL",
            (_ts_now(), int(order_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------------- Wave 8: Ops Resilience & Data Retention (L14) ----------------------
    @offload_db
    def count_open_selcom_items(self) -> int:
        """Count open SELCOM_LIPA orders + wallet top-ups waiting for payment or approval."""
        cur = self._conn.cursor()
        o_cnt = int(
            cur.execute(
                "SELECT COUNT(*) FROM orders WHERE payment_method = 'SELCOM_LIPA' "
                "AND status IN ('PENDING', 'AWAITING_APPROVAL')"
            ).fetchone()[0]
            or 0
        )
        t_cnt = int(
            cur.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE payment_method = 'SELCOM_LIPA' "
                "AND status IN ('PENDING', 'AWAITING_APPROVAL')"
            ).fetchone()[0]
            or 0
        )
        return o_cnt + t_cnt

    @offload_db
    def run_retention_purge(self, retention_days: int = 180) -> dict[str, int]:
        """Safely purge old non-financial logs/messages & scrub old SMS PII (>retention_days).
        Never touches orders, wallet_transactions, used_transactions, users, qr_stock, or matched trans_ids."""
        now = _ts_now()
        days = max(30, int(retention_days))
        cutoff = now - days * 86400
        short_cutoff = now - 30 * 86400
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            audit_del = int(
                cur.execute("DELETE FROM audit_logs WHERE created_at < ?", (cutoff,)).rowcount or 0
            )
            sup_del = int(
                cur.execute(
                    """
                    DELETE FROM support_messages
                    WHERE created_at < ?
                      AND user_id IN (SELECT user_id FROM support_threads WHERE status = 'CLOSED')
                    """,
                    (cutoff,),
                ).rowcount
                or 0
            )
            unm_del = int(
                cur.execute("DELETE FROM unmatched_deposits WHERE first_seen_at < ?", (cutoff,)).rowcount or 0
            )
            qr_del = int(
                cur.execute("DELETE FROM qr_sent WHERE created_at < ?", (cutoff,)).rowcount or 0
            )
            cur.execute("DELETE FROM redeem_attempts WHERE ts < ?", (short_cutoff,))
            cur.execute("DELETE FROM redeem_locks WHERE until <= ?", (now,))
            rev_del = int(
                cur.execute(
                    """
                    DELETE FROM manual_review_msgs
                    WHERE order_id NOT IN (SELECT id FROM orders WHERE status = 'AWAITING_APPROVAL')
                      AND order_id NOT IN (SELECT -id FROM wallet_topups WHERE status = 'AWAITING_APPROVAL')
                    """
                ).rowcount
                or 0
            )
            sms_scrubbed = int(
                cur.execute(
                    """
                    UPDATE selcom_sms_receipts
                    SET raw_text = '', payer = ''
                    WHERE received_at < ?
                      AND (COALESCE(raw_text, '') != '' OR COALESCE(payer, '') != '')
                    """,
                    (cutoff,),
                ).rowcount
                or 0
            )
            for _sms_tbl in ("orders", "wallet_topups"):
                try:
                    sms_scrubbed += int(
                        cur.execute(
                            f"""
                            UPDATE {_sms_tbl}
                            SET customer_sms_text = NULL
                            WHERE created_at < ?
                              AND status IN ('PAID', 'CANCELLED', 'EXPIRED', 'REJECTED')
                              AND customer_sms_text IS NOT NULL
                            """,
                            (cutoff,),
                        ).rowcount
                        or 0
                    )
                except sqlite3.OperationalError:
                    pass
            sms_del = int(
                cur.execute(
                    """
                    DELETE FROM selcom_sms_receipts
                    WHERE received_at < ?
                      AND status IN ('IGNORED', 'UNMATCHED', 'LOGGED_AUTO_OFF')
                      AND matched_order_id IS NULL
                      AND matched_topup_id IS NULL
                    """,
                    (cutoff,),
                ).rowcount
                or 0
            )
            ochat_del = 0
            try:
                ochat_del = int(
                    cur.execute(
                        """
                        DELETE FROM order_chat_messages
                        WHERE created_at < ?
                          AND order_id IN (
                              SELECT id FROM orders WHERE status != 'PAID' OR COALESCE(escrow_released, 0) IN (1, 3)
                          )
                        """,
                        (cutoff,),
                    ).rowcount
                    or 0
                )
            except sqlite3.OperationalError:
                pass
            # Purge truly dead, untouched, zero-money ghost orders older than dead_order_purge_days (default 14d).
            # Never deletes orders with any tx/proof/payment/SMS/stock/review/chat linkage.
            dead_days_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'dead_order_purge_days'").fetchone()
            try:
                dead_days = max(3, min(365, int(dead_days_row["value"]) if dead_days_row else 14))
            except (TypeError, ValueError):
                dead_days = 14
            dead_cutoff = now - dead_days * 86400
            o_cols = {r[1] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
            extra_guards = []
            if "proof_unique_id" in o_cols:
                extra_guards.append("AND proof_unique_id IS NULL")
            if "refunded_at" in o_cols:
                extra_guards.append("AND refunded_at IS NULL")
            if "customer_sms_text" in o_cols:
                extra_guards.append("AND COALESCE(customer_sms_text, '') = ''")
            if "dalipay_status" in o_cols:
                extra_guards.append("AND COALESCE(dalipay_status, '') != 'processing'")
            if "vendor_credited" in o_cols:
                extra_guards.append("AND COALESCE(vendor_credited, 0) = 0")
            tables_set = {
                r[0]
                for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "order_chat_messages" in tables_set:
                extra_guards.append("AND NOT EXISTS (SELECT 1 FROM order_chat_messages WHERE order_id = orders.id)")
            if "selcom_sms_receipts" in tables_set:
                extra_guards.append("AND NOT EXISTS (SELECT 1 FROM selcom_sms_receipts WHERE matched_order_id = orders.id)")
            if "manual_review_msgs" in tables_set:
                extra_guards.append("AND NOT EXISTS (SELECT 1 FROM manual_review_msgs WHERE order_id = orders.id)")
            if "used_transactions" in tables_set:
                extra_guards.append("AND NOT EXISTS (SELECT 1 FROM used_transactions WHERE order_id = orders.id)")
            if "qr_stock" in tables_set:
                extra_guards.append("AND NOT EXISTS (SELECT 1 FROM qr_stock WHERE order_id = orders.id)")
                q_cols = {r[1] for r in cur.execute("PRAGMA table_info(qr_stock)").fetchall()}
                if "gift_order_id" in q_cols:
                    extra_guards.append("AND NOT EXISTS (SELECT 1 FROM qr_stock WHERE gift_order_id = orders.id)")
            dead_orders_del = int(
                cur.execute(
                    f"""
                    DELETE FROM orders
                    WHERE status IN ('EXPIRED', 'CANCELLED', 'REJECTED')
                      AND paid_at IS NULL
                      AND tx_uid IS NULL
                      AND submitted_tx_id IS NULL
                      AND proof_file_id IS NULL
                      AND qr_stock_id IS NULL
                      AND created_at < ?
                      AND COALESCE(expires_at, created_at) < ?
                      {' '.join(extra_guards)}
                    """,
                    (dead_cutoff, dead_cutoff),
                ).rowcount
                or 0
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

        try:
            self._conn.execute("PRAGMA optimize")
        except sqlite3.Error:
            pass

        total = audit_del + sup_del + unm_del + qr_del + rev_del + sms_del + ochat_del + dead_orders_del
        return {
            "audit_logs": audit_del,
            "support_messages": sup_del,
            "unmatched_deposits": unm_del,
            "qr_sent": qr_del,
            "review_msgs": rev_del,
            "order_chat_deleted": ochat_del,
            "dead_orders_deleted": dead_orders_del,
            "sms_scrubbed": sms_scrubbed,
            "sms_deleted": sms_del,
            "total": total,
        }


    @offload_db
    def toggle_order_auto_renew(self, order_id: int, user_id: int) -> dict[str, Any]:
        """Toggle opt-in Wallet Auto-Renew for any eligible paid non-manual, non-gift order with validity_days > 0."""
        cur = self._conn.cursor()
        row = cur.execute(
            """
            SELECT o.id, o.user_id, o.status, o.refunded_at, o.is_gift,
                   COALESCE(o.auto_renew, 0) AS auto_renew,
                   COALESCE(p.validity_days, 0) AS validity_days,
                   COALESCE(p.product_type, 'ESIM') AS product_type,
                   COALESCE(p.local_price_only, 0) AS local_price_only
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE o.id = ?
            """,
            (int(order_id),),
        ).fetchone()
        if not row or int(row["user_id"]) != int(user_id):
            return {"ok": False, "error": "not_found"}
        if str(row["status"] or "").upper() != "PAID" or row["refunded_at"]:
            return {"ok": False, "error": "not_paid"}
        if int(row["is_gift"] or 0) == 1:
            return {"ok": False, "error": "gift_not_eligible"}
        if int(row["local_price_only"] or 0) == 1:
            return {"ok": False, "error": "local_only"}
        if str(row["product_type"] or "ESIM").upper() == "MANUAL":
            return {"ok": False, "error": "manual_not_eligible"}
        if int(row["validity_days"] or 0) <= 0:
            return {"ok": False, "error": "no_validity"}
        new_val = 0 if int(row["auto_renew"] or 0) == 1 else 1
        cur.execute(
            "UPDATE orders SET auto_renew = ?, auto_renew_warned_at = CASE WHEN ? = 1 THEN NULL ELSE auto_renew_warned_at END WHERE id = ?",
            (new_val, new_val, int(order_id)),
        )
        self._conn.commit()
        return {"ok": True, "auto_renew": bool(new_val)}

    @offload_db
    def get_auto_renew_candidates(self, limit: int = 12) -> list[dict[str, Any]]:
        """Paid orders with auto_renew=1 nearing expiry (within 6h before to 48h after validity_days)."""
        now = _ts_now()
        rows = self._conn.execute(
            """
            SELECT o.id, o.order_code, o.user_id, o.chat_id, o.product_id, o.product_name_snapshot,
                   o.delivered_at, o.paid_at, o.xui_client_email, o.xui_client_uuid, o.xui_inbound_id,
                   o.renew_target_order_id, o.auto_renew_warned_at,
                   p.validity_days, p.name_en, p.name_sw, p.price_usdt,
                   COALESCE(p.product_type, 'ESIM') AS product_type,
                   COALESCE(u.lang, 'en') AS lang
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND COALESCE(o.is_gift, 0) = 0
              AND COALESCE(o.auto_renew, 0) = 1
              AND o.auto_renewed_at IS NULL
              AND o.delivered_at IS NOT NULL
              AND p.validity_days > 0
              AND p.is_active = 1
              AND p.is_deleted = 0
              AND COALESCE(p.local_price_only, 0) = 0
              AND COALESCE(p.product_type, 'ESIM') != 'MANUAL'
              AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'
              AND (p.vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = p.vendor_id AND v.status = 'ACTIVE'))
              AND COALESCE(u.is_banned, 0) = 0
              AND ? >= o.delivered_at + (p.validity_days * 86400) - 21600
              AND ? <= o.delivered_at + (p.validity_days * 86400) + 172800
            ORDER BY o.delivered_at ASC
            LIMIT ?
            """,
            (now, now, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_order_auto_renewed(self, order_id: int, new_order_id: int | None = None) -> bool:
        """Mark old order auto-renewed and carry auto_renew=1 forward to the newly created order."""
        now = _ts_now()
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE orders SET auto_renewed_at = ?, auto_renew = 0 WHERE id = ? AND auto_renewed_at IS NULL",
            (now, int(order_id)),
        )
        changed = cur.rowcount > 0
        if changed and new_order_id:
            cur.execute("UPDATE orders SET auto_renew = 1 WHERE id = ?", (int(new_order_id),))
        self._conn.commit()
        return changed

    @offload_db
    def mark_order_auto_renew_warned(self, order_id: int, cooldown_s: int = 86400) -> bool:
        """Throttle insufficient-balance/OOS warnings to once per cooldown_s."""
        now = _ts_now()
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE orders SET auto_renew_warned_at = ? WHERE id = ? AND (auto_renew_warned_at IS NULL OR auto_renew_warned_at <= ?)",
            (now, int(order_id), now - int(cooldown_s)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def record_xui_server_switch(
        self,
        order_id: int,
        new_email: str,
        new_uuid: str,
        new_inbound_id: int,
        new_uri: str,
        new_product_id: int | None = None,
        new_product_name: str | None = None,
    ) -> bool:
        """Persist new 3x-ui server/SNI client details and record switch timestamp for 24h cooldown."""
        now = _ts_now()
        cur = self._conn.cursor()
        row = cur.execute("SELECT id, renew_target_order_id FROM orders WHERE id = ?", (int(order_id),)).fetchone()
        if not row:
            return False
        ids_to_update = [int(order_id)]
        parent_id = int(row["renew_target_order_id"] or 0)
        if parent_id > 0 and parent_id != int(order_id):
            ids_to_update.append(parent_id)
        for tid in ids_to_update:
            if new_product_id and new_product_name and tid == int(order_id):
                cur.execute(
                    """
                    UPDATE orders
                    SET xui_client_email = ?, xui_client_uuid = ?, xui_inbound_id = ?, xui_config_uri = ?,
                        xui_last_switched_at = ?, product_id = ?, product_name_snapshot = ?
                    WHERE id = ?
                    """,
                    (new_email, new_uuid, int(new_inbound_id), new_uri, now, int(new_product_id), new_product_name, tid),
                )
            else:
                cur.execute(
                    """
                    UPDATE orders
                    SET xui_client_email = ?, xui_client_uuid = ?, xui_inbound_id = ?, xui_config_uri = ?,
                        xui_last_switched_at = ?
                    WHERE id = ?
                    """,
                    (new_email, new_uuid, int(new_inbound_id), new_uri, now, tid),
                )
        self._conn.commit()
        return True
