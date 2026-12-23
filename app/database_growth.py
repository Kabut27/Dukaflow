"""Growth, Discovery, Gift Orders, Anonymous Order Chat & Channel Board DB persistence (mixed into Database)."""
from __future__ import annotations

import sqlite3
import time
from decimal import Decimal, ROUND_DOWN
from typing import Any

from app.db_async import offload_db

_Q_EXP_SQL = "AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER))"


def _g_now() -> int:
    return int(time.time())


class GrowthMixin:
    _conn: sqlite3.Connection

    def _init_growth_schema(self, cur: sqlite3.Cursor) -> None:
        o_cols = {r["name"] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
        if "is_gift" not in o_cols:
            cur.execute("ALTER TABLE orders ADD COLUMN is_gift INTEGER NOT NULL DEFAULT 0")
        for col, ddl in (("xui_client_email", "TEXT"), ("xui_config_uri", "TEXT")):
            if col not in o_cols:
                cur.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
        p_cols = {r["name"] for r in cur.execute("PRAGMA table_info(products)").fetchall()}
        for col, ddl in (
            ("xui_inbound_id", "INTEGER NOT NULL DEFAULT 0"),
            ("xui_gb_limit", "REAL NOT NULL DEFAULT 0"),
            ("xui_protocol", "TEXT NOT NULL DEFAULT 'vless'"),
        ):
            if col not in p_cols:
                cur.execute(f"ALTER TABLE products ADD COLUMN {col} {ddl}")
        q_cols = {r["name"] for r in cur.execute("PRAGMA table_info(qr_stock)").fetchall()}
        if "gift_order_id" not in q_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN gift_order_id INTEGER")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_gift_order ON qr_stock(gift_order_id) WHERE gift_order_id IS NOT NULL")

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS order_chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL REFERENCES orders(id),
                sender_role TEXT NOT NULL CHECK(sender_role IN ('BUYER', 'VENDOR')),
                sender_id INTEGER NOT NULL,
                msg_type TEXT NOT NULL DEFAULT 'TEXT',
                text TEXT NOT NULL DEFAULT '',
                file_id TEXT,
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ochat_order ON order_chat_messages(order_id, id DESC)")

    # ---------------------- Public Search & Ratings ----------------------
    @offload_db
    def search_public_products(self, query_text: str, limit: int = 20) -> list[dict[str, Any]]:
        term = (query_text or "").strip()[:80]
        if not term:
            return []
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self._conn.execute(
            f"""
            SELECT p.*,
                   CASE WHEN COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI') THEN 999
                        ELSE (SELECT COUNT(*) FROM qr_stock q
                              WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 {_Q_EXP_SQL})
                   END AS stock_count
            FROM products p
            LEFT JOIN vendors v ON v.id = p.vendor_id
            WHERE p.is_deleted = 0
              AND p.is_active = 1
              AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'
              AND (p.vendor_id IS NULL OR v.status = 'ACTIVE')
              AND (
                  p.name_en LIKE ? ESCAPE '\\'
                  OR p.name_sw LIKE ? ESCAPE '\\'
                  OR p.desc_en LIKE ? ESCAPE '\\'
                  OR p.desc_sw LIKE ? ESCAPE '\\'
                  OR COALESCE(p.category, '') LIKE ? ESCAPE '\\'
                  OR COALESCE(v.shop_name, '') LIKE ? ESCAPE '\\'
              )
            ORDER BY CASE WHEN stock_count > 0 THEN 0 ELSE 1 END, CAST(p.price_usdt AS REAL) ASC, p.id ASC
            LIMIT ?
            """,
            (like, like, like, like, like, like, int(limit)),
        ).fetchall()
        return [self._attach_local_tzs(dict(r)) for r in rows]

    @offload_db
    def list_public_vendor_products(self, vendor_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"""
            SELECT p.*,
                   CASE WHEN COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI') THEN 999
                        ELSE (SELECT COUNT(*) FROM qr_stock q
                              WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 {_Q_EXP_SQL})
                   END AS stock_count
            FROM products p
            JOIN vendors v ON v.id = p.vendor_id
            WHERE p.vendor_id = ?
              AND v.status = 'ACTIVE'
              AND p.is_deleted = 0
              AND p.is_active = 1
              AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'
            ORDER BY CAST(p.price_usdt AS REAL) ASC, p.id ASC
            LIMIT 45
            """,
            (int(vendor_id),),
        ).fetchall()
        return [self._attach_local_tzs(dict(r)) for r in rows]

    @offload_db
    def get_product_trust_stats(self, product_id: int) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS sold_count,
                SUM(CASE WHEN feedback_rating = 1 THEN 1 ELSE 0 END) AS good_cnt,
                SUM(CASE WHEN feedback_rating = -1 THEN 1 ELSE 0 END) AS bad_cnt
            FROM orders
            WHERE product_id = ? AND status = 'PAID' AND payment_method != 'REDEEM'
            """,
            (int(product_id),),
        ).fetchone()
        good = int(row["good_cnt"] or 0)
        bad = int(row["bad_cnt"] or 0)
        total_r = good + bad
        pct = int(round((good * 100.0) / total_r)) if total_r > 0 else 0
        return {"sold": int(row["sold_count"] or 0), "good": good, "bad": bad, "ratings": total_r, "pos_pct": pct}

    @offload_db
    def get_vendor_trust_stats(self, vendor_id: int) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT
                SUM(CASE WHEN o.status = 'PAID' AND o.refunded_at IS NULL THEN 1 ELSE 0 END) AS sold_count,
                SUM(CASE WHEN (o.feedback_rating = 1 OR (o.buyer_confirmed_at IS NOT NULL AND o.feedback_rating IS NULL))
                          AND COALESCE(o.submit_flag, '') != 'VENDOR_DISPUTE'
                          AND COALESCE(o.escrow_released, 0) != 3
                          AND o.refunded_at IS NULL
                         THEN 1 ELSE 0 END) AS good_cnt,
                SUM(CASE WHEN o.feedback_rating = -1 OR o.submit_flag = 'VENDOR_DISPUTE' OR o.escrow_released = 3 THEN 1 ELSE 0 END) AS bad_cnt
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE p.vendor_id = ? AND o.status IN ('PAID', 'CANCELLED')
              AND (o.status = 'PAID' OR o.escrow_released = 3)
            """,
            (int(vendor_id),),
        ).fetchone()
        good = int(row["good_cnt"] or 0)
        bad = int(row["bad_cnt"] or 0)
        total_r = good + bad
        pct = int(round((good * 100.0) / total_r)) if total_r > 0 else 0
        return {"sold": int(row["sold_count"] or 0), "good": good, "bad": bad, "ratings": total_r, "pos_pct": pct}

    # ---------------------- Vendor Self-Service Pro ----------------------
    @offload_db
    def toggle_vendor_product_active(self, vendor_id: int, product_id: int) -> bool | None:
        row = self._conn.execute(
            """
            SELECT is_active FROM products
            WHERE id = ? AND vendor_id = ? AND is_deleted = 0 AND approval_status = 'APPROVED'
            """,
            (int(product_id), int(vendor_id)),
        ).fetchone()
        if not row:
            return None
        new_val = 0 if int(row["is_active"]) else 1
        self._conn.execute("UPDATE products SET is_active = ? WHERE id = ?", (new_val, int(product_id)))
        self._conn.commit()
        return bool(new_val)

    @offload_db
    def list_vendor_sales_history(self, vendor_id: int, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT o.id, o.order_code, o.product_name_snapshot, o.vendor_net_units,
                   o.vendor_commission_units, o.fulfillment_mode, o.escrow_released,
                   o.paid_at, o.created_at
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE p.vendor_id = ? AND o.status = 'PAID' AND COALESCE(o.vendor_credited, 0) = 1
            ORDER BY COALESCE(o.paid_at, o.created_at) DESC, o.id DESC
            LIMIT ?
            """,
            (int(vendor_id), int(limit)),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["net_usdt"] = (Decimal(int(d["vendor_net_units"] or 0)) / Decimal(10000)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            out.append(d)
        return out

    # ---------------------- Gift Redeem Orders ----------------------
    @offload_db
    def get_gift_order_items(self, order_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM qr_stock WHERE gift_order_id = ? ORDER BY id ASC",
            (int(order_id),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["plain_code"] = self.redeem.decrypt(d.get("redeem_code_enc"))
            out.append(d)
        return out

    # ---------------------- Anonymous Buyer <-> Vendor Order Chat ----------------------
    @offload_db
    def get_order_chat_context(
        self,
        order_id: int,
        actor_user_id: int,
        *,
        is_admin: bool = False,
        store_name: str = "Admin Store",
        admin_chat_ids: tuple[int, ...] | list[int] = (),
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT o.id, o.order_code, o.user_id AS buyer_id, o.chat_id AS buyer_chat_id,
                   o.product_name_snapshot, o.status, o.fulfillment_mode, o.escrow_released,
                   v.id AS vendor_id, v.user_id AS vendor_user_id, v.shop_name
            FROM orders o
            JOIN products p ON p.id = o.product_id
            LEFT JOIN vendors v ON v.id = p.vendor_id
            WHERE o.id = ? AND o.status = 'PAID' AND o.fulfillment_mode = 'MANUAL'
            """,
            (int(order_id),),
        ).fetchone()
        if not row:
            return None
        uid = int(actor_user_id)
        is_admin_manual = row["vendor_id"] is None
        esc_state = int(row["escrow_released"] or 0)
        if not is_admin_manual:
            if uid == int(row["buyer_id"]):
                role = "BUYER"
                peer_id = int(row["vendor_user_id"])
                peer_chat_id = int(row["vendor_user_id"])
            elif uid == int(row["vendor_user_id"]):
                role = "VENDOR"
                peer_id = int(row["buyer_id"])
                peer_chat_id = int(row["buyer_chat_id"])
            else:
                return None
            return {
                "order_id": int(row["id"]),
                "order_code": str(row["order_code"]),
                "product_name": str(row["product_name_snapshot"]),
                "shop_name": str(row["shop_name"]),
                "vendor_id": int(row["vendor_id"]),
                "is_admin_manual": False,
                "role": role,
                "peer_user_id": peer_id,
                "peer_chat_id": peer_chat_id,
                "peer_chat_ids": [peer_chat_id],
                "escrow_released": esc_state,
                "is_open": esc_state in (0, 2),
            }

        adm_list = [int(a) for a in admin_chat_ids if int(a) > 0]
        if uid == int(row["buyer_id"]):
            if not adm_list:
                return None
            role = "BUYER"
            peer_id = adm_list[0]
            peer_chat_id = adm_list[0]
            peer_chat_ids = adm_list
        elif is_admin:
            role = "VENDOR"
            peer_id = int(row["buyer_id"])
            peer_chat_id = int(row["buyer_chat_id"])
            peer_chat_ids = [peer_chat_id]
        else:
            return None
        return {
            "order_id": int(row["id"]),
            "order_code": str(row["order_code"]),
            "product_name": str(row["product_name_snapshot"]),
            "shop_name": str(store_name or "Admin Store"),
            "vendor_id": None,
            "is_admin_manual": True,
            "role": role,
            "peer_user_id": peer_id,
            "peer_chat_id": peer_chat_id,
            "peer_chat_ids": peer_chat_ids,
            "escrow_released": esc_state,
            "is_open": esc_state in (0, 2),
        }

    @offload_db
    def mark_admin_manual_delivered(self, order_id: int, admin_id: int) -> bool:
        """Mark an admin-owned MANUAL order as delivered and complete."""
        now = int(time.time())
        cur = self._conn.execute(
            """
            UPDATE orders
            SET delivered_at = COALESCE(delivered_at, ?),
                vendor_delivered_at = ?,
                escrow_released = 1
            WHERE id = ?
              AND status = 'PAID'
              AND fulfillment_mode = 'MANUAL'
              AND product_id IN (SELECT id FROM products WHERE vendor_id IS NULL)
            """,
            (now, now, int(order_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def add_order_chat_message(
        self,
        order_id: int,
        sender_role: str,
        sender_id: int,
        text: str = "",
        msg_type: str = "TEXT",
        file_id: str | None = None,
    ) -> int:
        role = "VENDOR" if str(sender_role).upper() == "VENDOR" else "BUYER"
        mt = (msg_type or "TEXT").upper()[:16]
        cur = self._conn.execute(
            """
            INSERT INTO order_chat_messages (order_id, sender_role, sender_id, msg_type, text, file_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (int(order_id), role, int(sender_id), mt, (text or "")[:2000], file_id, _g_now()),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    @offload_db
    def list_order_chat_messages(self, order_id: int, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM order_chat_messages WHERE order_id = ? ORDER BY id DESC LIMIT ?",
            (int(order_id), int(limit)),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ---------------------- Daily Sales & Profit Time-Series ----------------------
    @offload_db
    def get_daily_sales_series(
        self,
        days: int = 7,
        default_tzs_rate: int = 2700,
        tz_name: str = "UTC",
    ) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        n_days = max(3, min(30, int(days)))
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            tz = timezone.utc

        r_row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
        try:
            tzs_rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else max(1, int(default_tzs_rate))
        except (TypeError, ValueError):
            tzs_rate = max(1, int(default_tzs_rate))

        today = datetime.now(tz).date()
        start_day = today - timedelta(days=n_days - 1)
        start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=tz)
        start_ts = int(start_dt.timestamp())

        buckets: dict[str, dict[str, Any]] = {}
        ordered_keys: list[str] = []
        for i in range(n_days):
            d_obj = start_day + timedelta(days=i)
            dk = d_obj.isoformat()
            ordered_keys.append(dk)
            buckets[dk] = {
                "date": dk,
                "label": d_obj.strftime("%d/%m"),
                "orders": 0,
                "rev_usdt": Decimal("0"),
                "cost_usdt": Decimal("0"),
                "profit_usdt": Decimal("0"),
                "tzs": 0,
            }

        rows = self._conn.execute(
            """
            SELECT o.payment_method, o.expected_amount_units, o.expected_amount_tzs,
                   o.vendor_id, o.vendor_commission_units, p.vendor_id AS prod_vendor_id,
                   COALESCE(o.paid_at, o.created_at) AS eff_ts,
                   COALESCE(qc.order_cost_units, 0) AS cost_units
            FROM orders o
            LEFT JOIN products p ON p.id = o.product_id
            LEFT JOIN (
                SELECT COALESCE(gift_order_id, order_id) AS eff_oid,
                       SUM(COALESCE(cost_units, 0)) AS order_cost_units
                FROM qr_stock
                WHERE disabled = 0
                  AND (gift_order_id IS NOT NULL OR (status = 'SOLD' AND order_id IS NOT NULL))
                GROUP BY COALESCE(gift_order_id, order_id)
            ) qc ON qc.eff_oid = o.id
            WHERE o.status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(o.stats_cleared, 0) = 0
              AND o.payment_method != 'REDEEM'
              AND o.refunded_at IS NULL AND COALESCE(o.stats_cleared, 0) = 0
              AND o.replacement_for_order_id IS NULL
              AND COALESCE(o.paid_at, o.created_at) >= ?
            """,
            (start_ts,),
        ).fetchall()

        tot_orders = 0
        tot_rev = Decimal("0")
        tot_cost = Decimal("0")
        tot_tzs = 0

        for r in rows:
            dk = datetime.fromtimestamp(int(r["eff_ts"]), tz=tz).date().isoformat()
            if dk not in buckets:
                continue
            b = buckets[dk]
            is_vendor = r["vendor_id"] is not None or r["prod_vendor_id"] is not None
            if is_vendor:
                o_rev = Decimal(int(r["vendor_commission_units"] or 0)) / Decimal(10000)
                o_cost = Decimal("0")
            elif r["payment_method"] in ("SELCOM_LIPA", "DALIPAY"):
                tzs_amt = int(r["expected_amount_tzs"] or 0)
                o_rev = Decimal(tzs_amt) / Decimal(tzs_rate)
                o_cost = Decimal(int(r["cost_units"] or 0)) / Decimal(10000)
                b["tzs"] += tzs_amt
                tot_tzs += tzs_amt
            else:
                o_rev = Decimal(int(r["expected_amount_units"] or 0)) / Decimal(10000)
                o_cost = Decimal(int(r["cost_units"] or 0)) / Decimal(10000)

            b["orders"] += 1
            b["rev_usdt"] += o_rev
            b["cost_usdt"] += o_cost
            b["profit_usdt"] += (o_rev - o_cost)
            tot_orders += 1
            tot_rev += o_rev
            tot_cost += o_cost

        series = []
        for dk in ordered_keys:
            b = buckets[dk]
            series.append({
                "date": b["date"],
                "label": b["label"],
                "orders": b["orders"],
                "rev_usdt": b["rev_usdt"].quantize(Decimal("0.01")),
                "cost_usdt": b["cost_usdt"].quantize(Decimal("0.01")),
                "profit_usdt": b["profit_usdt"].quantize(Decimal("0.01")),
                "tzs": b["tzs"],
            })

        return {
            "days": n_days,
            "tzs_rate": tzs_rate,
            "series": series,
            "total_orders": tot_orders,
            "total_rev_usdt": tot_rev.quantize(Decimal("0.01")),
            "total_cost_usdt": tot_cost.quantize(Decimal("0.01")),
            "total_profit_usdt": (tot_rev - tot_cost).quantize(Decimal("0.01")),
            "total_tzs": tot_tzs,
        }
