"""Multi-vendor Marketplace persistence (mixed into Database): Shops, Product Approvals, 10% Commission & Payouts."""
from __future__ import annotations

import logging
import sqlite3
import time
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

from app.db_async import offload_db
from app.product_types import normalize_type

logger = logging.getLogger(__name__)


def _v_now() -> int:
    return int(time.time())


def _v_units(amount: str | Decimal) -> int:
    return int((Decimal(str(amount)) * 10000).to_integral_value(ROUND_HALF_UP))


class VendorMixin:
    _conn: sqlite3.Connection

    def _init_vendor_schema(self, cur: sqlite3.Cursor) -> None:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS vendors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE REFERENCES users(user_id),
                shop_name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'General',
                description TEXT NOT NULL DEFAULT '',
                payout_info TEXT NOT NULL DEFAULT '',
                commission_pct INTEGER NOT NULL DEFAULT 10,
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REJECTED')),
                balance_units INTEGER NOT NULL DEFAULT 0,
                pending_units INTEGER NOT NULL DEFAULT 0,
                total_earned_units INTEGER NOT NULL DEFAULT 0,
                total_sales_count INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                reviewed_by INTEGER,
                reviewed_at INTEGER
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_vendors_status ON vendors(status, id DESC)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS vendor_payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vendor_id INTEGER NOT NULL REFERENCES vendors(id),
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                amount_units INTEGER NOT NULL,
                payout_info TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'PAID', 'REJECTED')),
                created_at INTEGER NOT NULL,
                reviewed_by INTEGER,
                reviewed_at INTEGER,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_vpayouts_status ON vendor_payouts(status, id DESC)")

        p_cols = {r["name"] for r in cur.execute("PRAGMA table_info(products)").fetchall()}
        if "vendor_id" not in p_cols:
            cur.execute("ALTER TABLE products ADD COLUMN vendor_id INTEGER")
        if "approval_status" not in p_cols:
            cur.execute("ALTER TABLE products ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'APPROVED'")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_products_vendor ON products(vendor_id, approval_status)")

        v_cols = {r["name"] for r in cur.execute("PRAGMA table_info(vendors)").fetchall()}
        if "pending_units" not in v_cols:
            cur.execute("ALTER TABLE vendors ADD COLUMN pending_units INTEGER NOT NULL DEFAULT 0")

        o_cols = {r["name"] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
        for col, ddl in (
            ("vendor_id", "INTEGER"),
            ("vendor_credited", "INTEGER NOT NULL DEFAULT 0"),
            ("vendor_commission_units", "INTEGER NOT NULL DEFAULT 0"),
            ("vendor_net_units", "INTEGER NOT NULL DEFAULT 0"),
            ("fulfillment_mode", "TEXT NOT NULL DEFAULT 'AUTO'"),
            ("vendor_delivered_at", "INTEGER"),
            ("vendor_delivery_note", "TEXT"),
            ("buyer_confirmed_at", "INTEGER"),
            ("escrow_released", "INTEGER NOT NULL DEFAULT 0"),
            ("stats_cleared", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in o_cols:
                cur.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")

    # ---------------------- Vendor Registration & Admin ----------------------
    @offload_db
    def apply_vendor(
        self,
        user_id: int,
        shop_name: str,
        category: str,
        description: str,
        payout_info: str,
        commission_pct: int = 10,
    ) -> dict[str, Any] | None:
        uid = int(user_id)
        sname = (shop_name or "").strip()[:60]
        cat = (category or "General").strip()[:40] or "General"
        desc = (description or "").strip()[:300]
        pinfo = (payout_info or "").strip()[:200]
        comm = max(0, min(50, int(commission_pct)))
        if not sname or not pinfo:
            raise ValueError("Shop name and payout info are required")
        now = _v_now()
        cur = self._conn.cursor()
        existing = cur.execute("SELECT * FROM vendors WHERE user_id = ?", (uid,)).fetchone()
        if existing:
            if existing["status"] in ("PENDING", "ACTIVE", "SUSPENDED"):
                return None
            cur.execute(
                """
                UPDATE vendors
                SET shop_name = ?, category = ?, description = ?, payout_info = ?,
                    status = 'PENDING', created_at = ?, reviewed_by = NULL, reviewed_at = NULL
                WHERE id = ?
                """,
                (sname, cat, desc, pinfo, now, int(existing["id"])),
            )
            vid = int(existing["id"])
        else:
            cur.execute(
                """
                INSERT INTO vendors (user_id, shop_name, category, description, payout_info, commission_pct, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (uid, sname, cat, desc, pinfo, comm, now),
            )
            vid = int(cur.lastrowid)
        self._conn.commit()
        return dict(cur.execute("SELECT * FROM vendors WHERE id = ?", (vid,)).fetchone())

    @offload_db
    def get_vendor_by_user(self, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM vendors WHERE user_id = ?", (int(user_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_vendor(self, vendor_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM vendors WHERE id = ?", (int(vendor_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def list_vendors(self, status: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM vendors WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status.upper(), int(limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM vendors ORDER BY CASE status WHEN 'PENDING' THEN 0 WHEN 'ACTIVE' THEN 1 ELSE 2 END, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def set_vendor_status(self, vendor_id: int, status: str, admin_id: int) -> dict[str, Any] | None:
        st = status.upper()
        if st not in ("ACTIVE", "SUSPENDED", "REJECTED"):
            raise ValueError("Invalid vendor status")
        now = _v_now()
        cur = self._conn.execute(
            "UPDATE vendors SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
            (st, int(admin_id), now, int(vendor_id)),
        )
        self._conn.execute(
            "UPDATE products SET is_active = 0 WHERE vendor_id = ? AND EXISTS (SELECT 1 FROM vendors WHERE id = ? AND status IN ('SUSPENDED','REJECTED'))",
            (int(vendor_id), int(vendor_id)),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM vendors WHERE id = ?", (int(vendor_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def delete_vendor_permanent(self, vendor_id: int) -> dict[str, Any] | None:
        """Delete a shop. Products without orders are removed; products that already have
        orders are soft-deleted (hidden) so order history / foreign keys stay intact."""
        vid = int(vendor_id)
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT * FROM vendors WHERE id = ?", (vid,)).fetchone()
            if not row:
                self._conn.rollback()
                return None
            v_dict = dict(row)
            if int(row["balance_units"] or 0) > 0 or int(row["pending_units"] or 0) > 0:
                self._conn.rollback()
                raise ValueError("Vendor ana salio au Escrow hai. Maliza malipo/disputes kwanza kabla ya kufuta.")
            has_open_escrow = self._conn.execute(
                """
                SELECT 1 FROM orders o JOIN products p ON p.id = o.product_id
                WHERE p.vendor_id = ? AND o.status = 'PAID' AND o.fulfillment_mode = 'MANUAL'
                  AND COALESCE(o.escrow_released, 0) IN (0, 2)
                LIMIT 1
                """,
                (vid,),
            ).fetchone()
            has_open_payout = self._conn.execute(
                "SELECT 1 FROM vendor_payouts WHERE vendor_id = ? AND status = 'PENDING' LIMIT 1",
                (vid,),
            ).fetchone()
            if has_open_escrow or has_open_payout:
                self._conn.rollback()
                raise ValueError("Vendor ana oda ya Escrow au ombi la payout linalosubiri. Maliza kwanza.")
            ids = [int(r[0]) for r in self._conn.execute(
                "SELECT id FROM products WHERE vendor_id = ?", (vid,)).fetchall()]
            for pid in ids:
                has_orders = self._conn.execute(
                    "SELECT 1 FROM orders WHERE product_id = ? LIMIT 1", (pid,)
                ).fetchone()
                if has_orders:
                    self._conn.execute(
                        "DELETE FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                        "AND gift_order_id IS NULL "
                        "AND id NOT IN (SELECT qr_stock_id FROM orders WHERE qr_stock_id IS NOT NULL)",
                        (pid,),
                    )
                    self._conn.execute(
                        "UPDATE products SET is_deleted = 1, is_active = 0 WHERE id = ?", (pid,)
                    )
                else:
                    self._conn.execute("DELETE FROM qr_stock WHERE product_id = ?", (pid,))
                    self._conn.execute("DELETE FROM products WHERE id = ?", (pid,))
            self._conn.execute("UPDATE orders SET vendor_id = NULL WHERE vendor_id = ?", (vid,))
            self._conn.execute("DELETE FROM coupons WHERE vendor_id = ?", (vid,))
            self._conn.execute("DELETE FROM vendor_payouts WHERE vendor_id = ?", (vid,))
            self._conn.execute("DELETE FROM vendors WHERE id = ?", (vid,))
            self._conn.commit()
            return v_dict
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def set_vendor_commission(self, vendor_id: int, pct: int) -> bool:
        val = max(0, min(50, int(pct)))
        cur = self._conn.execute("UPDATE vendors SET commission_pct = ? WHERE id = ?", (val, int(vendor_id)))
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------------- Vendor Products (Owner Approval Required) ----------------------
    @offload_db
    def add_vendor_product(
        self,
        vendor_id: int,
        name_en: str,
        name_sw: str,
        desc_en: str,
        desc_sw: str,
        price_usdt: str | Decimal,
        category: str = "General",
        product_type: str = "CODE",
    ) -> int:
        from app.database import _fmt_price
        cat = (category or "General").strip()[:40] or "General"
        ptype = normalize_type(product_type)
        if ptype not in ("CODE", "FILE", "ESIM", "MANUAL"):
            raise ValueError("Vendor product type not allowed")
        v_chk = self._conn.execute(
            "SELECT 1 FROM vendors WHERE id = ? AND status = 'ACTIVE'", (int(vendor_id),)
        ).fetchone()
        if not v_chk:
            raise ValueError("Vendor shop is not active")
        now = _v_now()
        cur = self._conn.execute(
            """
            INSERT INTO products (
                name_en, name_sw, desc_en, desc_sw, price_usdt, category, product_type,
                is_active, is_deleted, created_at, vendor_id, approval_status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 'PENDING')
            """,
            (
                name_en.strip()[:120],
                name_sw.strip()[:120],
                desc_en.strip()[:2500],
                desc_sw.strip()[:2500],
                _fmt_price(price_usdt),
                cat,
                ptype,
                now,
                int(vendor_id),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    @offload_db
    def list_vendor_products(self, vendor_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT p.*,
                   CASE WHEN COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI') THEN 999
                        ELSE (SELECT COUNT(*) FROM qr_stock q
                              WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER)))
                   END AS stock_count
            FROM products p
            WHERE p.vendor_id = ? AND p.is_deleted = 0
            ORDER BY p.id DESC
            LIMIT 30
            """,
            (int(vendor_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def list_pending_vendor_products(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT p.*, v.shop_name, v.user_id AS vendor_user_id
            FROM products p
            JOIN vendors v ON v.id = p.vendor_id
            WHERE p.vendor_id IS NOT NULL AND p.is_deleted = 0 AND p.approval_status = 'PENDING'
            ORDER BY p.id ASC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def approve_vendor_product(self, product_id: int, approve: bool) -> dict[str, Any] | None:
        if approve:
            cur = self._conn.execute(
                "UPDATE products SET approval_status = 'APPROVED', is_active = 1 "
                "WHERE id = ? AND vendor_id IS NOT NULL AND is_deleted = 0 "
                "AND EXISTS (SELECT 1 FROM vendors v WHERE v.id = products.vendor_id AND v.status = 'ACTIVE')",
                (int(product_id),),
            )
        else:
            cur = self._conn.execute(
                "UPDATE products SET approval_status = 'REJECTED', is_active = 0 "
                "WHERE id = ? AND vendor_id IS NOT NULL AND is_deleted = 0",
                (int(product_id),),
            )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute(
            """
            SELECT p.*, v.shop_name, v.user_id AS vendor_user_id
            FROM products p
            JOIN vendors v ON v.id = p.vendor_id
            WHERE p.id = ?
            """,
            (int(product_id),),
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def update_vendor_product(
        self, vendor_id: int, product_id: int, name: str, price_usdt: str | Decimal, desc: str
    ) -> dict[str, Any] | None:
        from app.database import _fmt_price
        cur = self._conn.execute(
            """
            UPDATE products
               SET name_en = ?, name_sw = ?, desc_en = ?, desc_sw = ?, price_usdt = ?,
                   approval_status = 'PENDING', is_active = 0
             WHERE id = ? AND vendor_id = ? AND is_deleted = 0
            """,
            (name.strip()[:120], name.strip()[:120], desc.strip()[:2500], desc.strip()[:2500],
             _fmt_price(price_usdt), int(product_id), int(vendor_id)),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM products WHERE id = ?", (int(product_id),)).fetchone()
        return dict(row) if row else None

    # ---------------------- 10% Commission & Vendor Balance Ledger ----------------------
    @offload_db
    def credit_vendor_sale(self, order_id: int, default_tzs_rate: int = 2700) -> dict[str, Any] | None:
        """Atomically split a PAID vendor-product order: Owner commission (default 10%) vs Vendor net (90%)."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                """
                SELECT o.*, p.vendor_id AS prod_vendor_id, COALESCE(p.product_type, 'ESIM') AS prod_product_type
                FROM orders o
                JOIN products p ON p.id = o.product_id
                WHERE o.id = ?
                  AND o.status = 'PAID'
                  AND o.refunded_at IS NULL
                  AND o.payment_method != 'REDEEM'
                  AND COALESCE(o.vendor_credited, 0) = 0
                  AND p.vendor_id IS NOT NULL
                """,
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None

            vid = int(order["prod_vendor_id"])
            vendor = cur.execute("SELECT * FROM vendors WHERE id = ?", (vid,)).fetchone()
            if not vendor:
                self._conn.rollback()
                return None

            gross_units = int(order["expected_amount_units"] or 0)
            if gross_units <= 0:
                if order["payment_method"] in ("SELCOM_LIPA", "DALIPAY") and int(order["expected_amount_tzs"] or 0) > 0:
                    r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                    fallback = max(1, int(default_tzs_rate))
                    try:
                        rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback
                    except (TypeError, ValueError):
                        rate = fallback
                    eq_usdt = (Decimal(int(order["expected_amount_tzs"])) / Decimal(rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    gross_units = _v_units(max(Decimal("0.01"), eq_usdt))
                else:
                    gross_units = _v_units(order["expected_amount"])

            if gross_units <= 0:
                self._conn.rollback()
                return None

            raw_pct = 10 if vendor["commission_pct"] is None else int(vendor["commission_pct"])
            comm_pct = max(0, min(50, raw_pct))
            comm_units = (gross_units * comm_pct) // 100
            net_units = max(0, gross_units - comm_units)

            cur.execute(
                """
                UPDATE orders
                SET vendor_id = ?, vendor_credited = 1,
                    vendor_commission_units = ?, vendor_net_units = ?
                WHERE id = ? AND COALESCE(vendor_credited, 0) = 0
                """,
                (vid, comm_units, net_units, int(order_id)),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                return None

            is_manual = (str(order["prod_product_type"] or "") == "MANUAL") or (
                str(order["fulfillment_mode"] if "fulfillment_mode" in order.keys() else "") == "MANUAL"
            )
            fmode = "MANUAL" if is_manual else "AUTO"
            cur.execute(
                """
                UPDATE orders
                SET fulfillment_mode = ?,
                    escrow_released = CASE
                        WHEN ? = 'MANUAL' THEN (CASE WHEN COALESCE(escrow_released, 0) IN (2, 3) THEN escrow_released ELSE 0 END)
                        ELSE 1
                    END
                WHERE id = ?
                """,
                (fmode, fmode, int(order_id)),
            )
            if is_manual:
                cur.execute(
                    """
                    UPDATE vendors
                    SET pending_units = pending_units + ?,
                        total_earned_units = total_earned_units + ?,
                        total_sales_count = total_sales_count + 1
                    WHERE id = ?
                    """,
                    (net_units, net_units, vid),
                )
            else:
                cur.execute(
                    """
                    UPDATE vendors
                    SET balance_units = balance_units + ?,
                        total_earned_units = total_earned_units + ?,
                        total_sales_count = total_sales_count + 1
                    WHERE id = ?
                    """,
                    (net_units, net_units, vid),
                )
            v_after = cur.execute("SELECT balance_units, pending_units FROM vendors WHERE id = ?", (vid,)).fetchone()
            self._conn.commit()
            return {
                "vendor_id": vid,
                "vendor_user_id": int(vendor["user_id"]),
                "shop_name": str(vendor["shop_name"]),
                "order_id": int(order_id),
                "buyer_user_id": int(order["user_id"]),
                "buyer_chat_id": int(order["chat_id"]),
                "fulfillment_mode": fmode,
                "order_code": str(order["order_code"]),
                "product_name": str(order["product_name_snapshot"]),
                "commission_pct": comm_pct,
                "gross_usdt": (Decimal(gross_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "commission_usdt": (Decimal(comm_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "net_usdt": (Decimal(net_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                "new_balance_usdt": (Decimal(int(v_after["balance_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
                "new_pending_usdt": (Decimal(int(v_after["pending_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_uncredited_vendor_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT o.*
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.payment_method != 'REDEEM'
              AND COALESCE(o.vendor_credited, 0) = 0
              AND p.vendor_id IS NOT NULL
            ORDER BY o.paid_at ASC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------- Vendor Withdrawals ----------------------
    @offload_db
    def request_vendor_payout(
        self, vendor_id: int, amount_usdt: str | Decimal, payout_info: str = ""
    ) -> dict[str, Any] | None:
        raw_amt = Decimal(str(amount_usdt))
        if not raw_amt.is_finite():
            raise ValueError("Invalid withdrawal amount")
        amt = raw_amt.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amt < Decimal("1.00"):
            raise ValueError("Minimum withdrawal is 1.00 USDT")
        amt_units = _v_units(amt)
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            v = cur.execute("SELECT * FROM vendors WHERE id = ? AND status = 'ACTIVE'", (int(vendor_id),)).fetchone()
            if not v or int(v["balance_units"] or 0) < amt_units:
                self._conn.rollback()
                return None
            pinfo = (payout_info or v["payout_info"] or "").strip()[:200]
            now = _v_now()
            cur.execute(
                "UPDATE vendors SET balance_units = balance_units - ? WHERE id = ? AND balance_units >= ?",
                (amt_units, int(vendor_id), amt_units),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                return None
            c2 = cur.execute(
                """
                INSERT INTO vendor_payouts (vendor_id, user_id, amount_units, payout_info, status, created_at)
                VALUES (?, ?, ?, ?, 'PENDING', ?)
                """,
                (int(vendor_id), int(v["user_id"]), amt_units, pinfo, now),
            )
            pid = int(c2.lastrowid)
            row = dict(cur.execute("SELECT * FROM vendor_payouts WHERE id = ?", (pid,)).fetchone())
            row["shop_name"] = str(v["shop_name"])
            row["amount_usdt"] = amt
            self._conn.commit()
            return row
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def resolve_vendor_payout(self, payout_id: int, approve: bool, admin_id: int) -> dict[str, Any] | None:
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            p = cur.execute(
                "SELECT * FROM vendor_payouts WHERE id = ? AND status = 'PENDING'",
                (int(payout_id),),
            ).fetchone()
            if not p:
                self._conn.rollback()
                return None
            now = _v_now()
            new_st = "PAID" if approve else "REJECTED"
            cur.execute(
                "UPDATE vendor_payouts SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                (new_st, int(admin_id), now, int(payout_id)),
            )
            if not approve:
                cur.execute(
                    "UPDATE vendors SET balance_units = balance_units + ? WHERE id = ?",
                    (int(p["amount_units"]), int(p["vendor_id"])),
                )
            updated = dict(cur.execute("SELECT * FROM vendor_payouts WHERE id = ?", (int(payout_id),)).fetchone())
            updated["amount_usdt"] = (Decimal(int(updated["amount_units"])) / Decimal(10000)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            self._conn.commit()
            return updated
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def list_vendor_payouts(
        self, status: str | None = "PENDING", vendor_id: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if status:
            clauses.append("vp.status = ?")
            params.append(status.upper())
        if vendor_id is not None:
            clauses.append("vp.vendor_id = ?")
            params.append(int(vendor_id))
        params.append(int(limit))
        rows = self._conn.execute(
            f"""
            SELECT vp.*, v.shop_name
            FROM vendor_payouts vp
            JOIN vendors v ON v.id = vp.vendor_id
            WHERE {' AND '.join(clauses)}
            ORDER BY vp.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["amount_usdt"] = (Decimal(int(d["amount_units"])) / Decimal(10000)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            out.append(d)
        return out

    @offload_db
    def list_vendor_manual_orders(self, vendor_id: int, limit: int = 15) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT o.*
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE p.vendor_id = ?
              AND o.status = 'PAID'
              AND o.fulfillment_mode = 'MANUAL'
            ORDER BY CASE WHEN o.vendor_delivered_at IS NULL THEN 0 ELSE 1 END, o.id DESC
            LIMIT ?
            """,
            (int(vendor_id), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_vendor_manual_order(self, order_id: int, vendor_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT o.*, v.user_id AS v_uid, v.shop_name
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN vendors v ON v.id = p.vendor_id
            WHERE o.id = ? AND p.vendor_id = ? AND o.status = 'PAID' AND o.fulfillment_mode = 'MANUAL'
            """,
            (int(order_id), int(vendor_id)),
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def mark_vendor_order_delivered(self, order_id: int, vendor_user_id: int, note_text: str) -> dict[str, Any] | None:
        now = _v_now()
        clean_note = (note_text or "").strip()[:2000]
        cur = self._conn.cursor()
        row = cur.execute(
            """
            SELECT o.*, v.user_id AS v_uid, v.shop_name
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN vendors v ON v.id = p.vendor_id
            WHERE o.id = ? AND v.user_id = ? AND o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.fulfillment_mode = 'MANUAL' AND COALESCE(o.escrow_released, 0) = 0
            """,
            (int(order_id), int(vendor_user_id)),
        ).fetchone()
        if not row:
            return None
        upd = cur.execute(
            """
            UPDATE orders
            SET vendor_delivered_at = COALESCE(vendor_delivered_at, ?),
                delivered_at = COALESCE(delivered_at, ?),
                vendor_delivery_note = ?
            WHERE id = ? AND status = 'PAID' AND refunded_at IS NULL AND COALESCE(escrow_released, 0) = 0
            """,
            (now, now, clean_note, int(order_id)),
        )
        if upd.rowcount != 1:
            return None
        self._conn.commit()
        out = dict(row)
        out["vendor_delivered_at"] = row["vendor_delivered_at"] or now
        out["vendor_delivery_note"] = clean_note
        return out

    @offload_db
    def dispute_vendor_manual_order(self, order_id: int, buyer_user_id: int) -> dict[str, Any] | None:
        """Freeze escrow (escrow_released = 2) so 24h auto-release pauses for Owner review."""
        cur = self._conn.cursor()
        row = cur.execute(
            """
            SELECT o.*, v.user_id AS vendor_user_id, v.shop_name
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN vendors v ON v.id = p.vendor_id
            WHERE o.id = ? AND o.user_id = ? AND o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.fulfillment_mode = 'MANUAL' AND COALESCE(o.escrow_released, 0) = 0
            """,
            (int(order_id), int(buyer_user_id)),
        ).fetchone()
        if not row:
            return None
        cur.execute(
            "UPDATE orders SET escrow_released = 2, submit_flag = 'VENDOR_DISPUTE' WHERE id = ? AND COALESCE(escrow_released, 0) = 0",
            (int(order_id),),
        )
        self._conn.commit()
        return dict(row) if cur.rowcount == 1 else None

    @offload_db
    def release_vendor_escrow_atomic(
        self, order_id: int, buyer_user_id: int | None = None, allow_disputed: bool = False
    ) -> dict[str, Any] | None:
        """Move order's vendor_net_units from pending_units -> balance_units once."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            allowed_states = "(0, 2)" if allow_disputed else "(0)"
            sql = f"""
                SELECT o.id, o.user_id, o.chat_id, o.order_code, o.product_name_snapshot,
                       COALESCE(o.vendor_id, p.vendor_id) AS vid, o.vendor_net_units, o.escrow_released
                FROM orders o
                JOIN products p ON p.id = o.product_id
                WHERE o.id = ? AND o.status = 'PAID' AND o.refunded_at IS NULL AND o.fulfillment_mode = 'MANUAL'
                  AND COALESCE(o.vendor_credited, 0) = 1
                  AND COALESCE(o.escrow_released, 0) IN {allowed_states}
            """
            params: list[Any] = [int(order_id)]
            if buyer_user_id is not None:
                sql += " AND o.user_id = ? AND o.vendor_delivered_at IS NOT NULL"
                params.append(int(buyer_user_id))
            elif not allow_disputed:
                sql += " AND o.vendor_delivered_at IS NOT NULL"
            o = cur.execute(sql, params).fetchone()
            if not o or not o["vid"]:
                self._conn.rollback()
                return None
            net_u = int(o["vendor_net_units"] or 0)
            vid = int(o["vid"])
            now = _v_now()
            upd = cur.execute(
                f"""
                UPDATE orders
                SET escrow_released = 1,
                    buyer_confirmed_at = COALESCE(buyer_confirmed_at, ?)
                WHERE id = ? AND COALESCE(escrow_released, 0) IN {allowed_states}
                """,
                (now, int(order_id)),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return None
            if net_u > 0:
                cur.execute(
                    """
                    UPDATE vendors
                    SET pending_units = MAX(0, pending_units - ?),
                        balance_units = balance_units + ?
                    WHERE id = ?
                    """,
                    (net_u, net_u, vid),
                )
            v_row = cur.execute("SELECT user_id, shop_name, balance_units FROM vendors WHERE id = ?", (vid,)).fetchone()
            if not v_row:
                self._conn.rollback()
                return None
            self._conn.commit()
            return {
                "order_id": int(o["id"]),
                "order_code": str(o["order_code"]),
                "product_name": str(o["product_name_snapshot"]),
                "vendor_id": vid,
                "vendor_user_id": int(v_row["user_id"]),
                "shop_name": str(v_row["shop_name"]),
                "released_usdt": (Decimal(net_u) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                "new_balance_usdt": (Decimal(int(v_row["balance_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def refund_disputed_vendor_order_atomic(
        self, order_id: int, default_tzs_rate: int = 2700
    ) -> dict[str, Any] | None:
        """Owner resolution: refund unreleased MANUAL vendor order to buyer's Wallet & clear vendor pending escrow."""
        from decimal import ROUND_CEILING
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            o = cur.execute(
                """
                SELECT o.*, COALESCE(o.vendor_id, p.vendor_id) AS vid
                FROM orders o
                JOIN products p ON p.id = o.product_id
                WHERE o.id = ? AND o.status = 'PAID' AND o.refunded_at IS NULL
                  AND o.fulfillment_mode = 'MANUAL'
                  AND COALESCE(o.escrow_released, 0) IN (0, 2)
                """,
                (int(order_id),),
            ).fetchone()
            if not o or not o["vid"]:
                self._conn.rollback()
                return None

            if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY") and int(o["expected_amount_tzs"] or 0) > 0:
                r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                fallback = max(1, int(default_tzs_rate))
                try:
                    rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback
                except (TypeError, ValueError):
                    rate = fallback
                ref_dec = (Decimal(int(o["expected_amount_tzs"])) / Decimal(rate)).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                )
                ref_units = _v_units(max(Decimal("0.01"), ref_dec))
                exp_cap = _v_units(o["expected_amount"]) if o["expected_amount"] else 0
                if exp_cap > 0 and ref_units > exp_cap:
                    ref_units = exp_cap
            else:
                ref_units = int(o["expected_amount_units"] or 0) or _v_units(o["expected_amount"])

            net_u = int(o["vendor_net_units"] or 0)
            vid = int(o["vid"])
            now = _v_now()
            upd = cur.execute(
                """
                UPDATE orders
                SET status = 'CANCELLED', escrow_released = 3, submit_flag = 'VENDOR_DISPUTE_REFUND'
                WHERE id = ? AND status = 'PAID' AND COALESCE(escrow_released, 0) IN (0, 2)
                """,
                (int(order_id),),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return None
            if net_u > 0:
                cur.execute(
                    """
                    UPDATE vendors
                    SET pending_units = MAX(0, pending_units - ?),
                        total_earned_units = MAX(0, total_earned_units - ?),
                        total_sales_count = MAX(0, total_sales_count - 1)
                    WHERE id = ?
                    """,
                    (net_u, net_u, vid),
                )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (ref_units, now, int(o["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'REFUND', ?, ?)",
                (int(o["user_id"]), ref_units, f"Vendor Dispute Refund #{o['order_code']}", now),
            )
            bal_row = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (int(o["user_id"]),)).fetchone()
            v_row = cur.execute("SELECT user_id, shop_name FROM vendors WHERE id = ?", (vid,)).fetchone()
            if not v_row:
                self._conn.rollback()
                return None
            cur.execute(
                "UPDATE orders SET refunded_at = COALESCE(refunded_at, CAST(strftime('%s', 'now') AS INTEGER)) WHERE id = ?",
                (int(order_id),),
            )
            self._conn.commit()
            return {
                "order_code": str(o["order_code"]),
                "buyer_user_id": int(o["user_id"]),
                "buyer_chat_id": int(o["chat_id"]),
                "vendor_user_id": int(v_row["user_id"]),
                "shop_name": str(v_row["shop_name"]),
                "refund_usdt": (Decimal(ref_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_expired_manual_escrow_orders(self, age_seconds: int = 86400, limit: int = 20) -> list[dict[str, Any]]:
        cutoff = _v_now() - max(60, int(age_seconds))
        rows = self._conn.execute(
            """
            SELECT id, order_code, vendor_id
            FROM orders
            WHERE status = 'PAID'
              AND refunded_at IS NULL
              AND fulfillment_mode = 'MANUAL'
              AND vendor_delivered_at IS NOT NULL
              AND vendor_delivered_at <= ?
              AND COALESCE(escrow_released, 0) = 0
            ORDER BY vendor_delivered_at ASC
            LIMIT ?
            """,
            (cutoff, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_marketplace_counts(self) -> dict[str, int]:
        cur = self._conn.cursor()
        return {
            "pending_shops": int(cur.execute("SELECT COUNT(*) FROM vendors WHERE status = 'PENDING'").fetchone()[0]),
            "active_shops": int(cur.execute("SELECT COUNT(*) FROM vendors WHERE status = 'ACTIVE'").fetchone()[0]),
            "pending_products": int(
                cur.execute(
                    "SELECT COUNT(*) FROM products WHERE vendor_id IS NOT NULL AND is_deleted = 0 AND approval_status = 'PENDING'"
                ).fetchone()[0]
            ),
            "pending_payouts": int(cur.execute("SELECT COUNT(*) FROM vendor_payouts WHERE status = 'PENDING'").fetchone()[0]),
        }
