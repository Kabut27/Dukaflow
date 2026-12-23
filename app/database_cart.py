"""Multi-item Cart, Referral Milestones/Leaderboard, Restock Forecast & 3x-ui Low-Data Alerts (mixed into Database)."""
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

DEFAULT_REF_MILESTONES: tuple[tuple[int, Decimal], ...] = (
    (5, Decimal("2.00")),
    (10, Decimal("5.00")),
    (25, Decimal("15.00")),
)
_CART_ELIGIBLE_TYPES = ("ESIM", "CODE", "FILE")


def _c_now() -> int:
    return int(time.time())


def _c_units(val: str | Decimal | int | float) -> int:
    return int((Decimal(str(val)) * 10000).to_integral_value(ROUND_HALF_UP))


def _anon_name(full_name: str | None, username: str | None, user_id: int) -> str:
    raw = (full_name or "").strip() or (username or "").strip()
    if raw:
        first = raw[0].upper()
        return f"{first}***{str(user_id)[-2:]}"
    return f"User ***{str(user_id)[-3:]}"


def _parse_milestones_setting(raw: str | None) -> tuple[tuple[int, Decimal], ...]:
    s = (raw or "").strip()
    if not s:
        return DEFAULT_REF_MILESTONES
    out: list[tuple[int, Decimal]] = []
    for part in s.split(","):
        p = part.strip()
        if ":" not in p:
            continue
        k_s, v_s = p.split(":", 1)
        try:
            k = int(k_s.strip())
            v = Decimal(v_s.strip()).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if 1 <= k <= 10000 and Decimal("0.01") <= v <= Decimal("1000.00"):
                out.append((k, v))
        except Exception:
            continue
    return tuple(sorted(out)) if out else DEFAULT_REF_MILESTONES


class CartMixin:
    _conn: sqlite3.Connection

    def _init_cart_and_growth3_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS cart_items (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity >= 1),
                added_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, product_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS referral_milestone_claims (
                user_id INTEGER NOT NULL,
                milestone_count INTEGER NOT NULL,
                bonus_units INTEGER NOT NULL,
                claimed_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, milestone_count)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS low_data_alerts (
                order_id INTEGER PRIMARY KEY,
                last_expiry_ts INTEGER,
                alerted_at INTEGER NOT NULL
            )
            """
        )
        self._conn.commit()

    def _is_cart_eligible_row(self, prod: sqlite3.Row | dict[str, Any] | None) -> bool:
        if not prod:
            return False
        keys = prod.keys() if hasattr(prod, "keys") else ()
        if not int(prod["is_active"] or 0):
            return False
        if "is_deleted" in keys and int(prod["is_deleted"] or 0):
            return False
        if "vendor_id" in keys and prod["vendor_id"] is not None:
            return False
        if "local_price_only" in keys and int(prod["local_price_only"] or 0):
            return False
        ptype = str((prod["product_type"] if "product_type" in keys else "ESIM") or "ESIM").upper()
        return ptype in _CART_ELIGIBLE_TYPES

    def _avail_stock_unlocked(self, cur: sqlite3.Cursor, product_id: int) -> int:
        row = cur.execute(
            """
            SELECT COUNT(*) FROM qr_stock
            WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
              AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
            """,
            (int(product_id),),
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def add_to_cart(self, user_id: int, product_id: int, qty: int = 1) -> dict[str, Any]:
        uid, pid = int(user_id), int(product_id)
        add_q = max(1, min(10, int(qty)))
        cur = self._conn.cursor()
        prod = cur.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not self._is_cart_eligible_row(prod):
            return {"ok": False, "error": "ineligible"}
        stock = self._avail_stock_unlocked(cur, pid)
        if stock <= 0:
            return {"ok": False, "error": "out_of_stock"}
        cur_row = cur.execute(
            "SELECT quantity FROM cart_items WHERE user_id = ? AND product_id = ?", (uid, pid)
        ).fetchone()
        cur_items_cnt = int(cur.execute("SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (uid,)).fetchone()[0])
        if not cur_row and cur_items_cnt >= 10:
            return {"ok": False, "error": "cart_full"}
        new_q = min(10, stock, (int(cur_row["quantity"]) + add_q) if cur_row else add_q)
        cur.execute(
            """
            INSERT INTO cart_items (user_id, product_id, quantity, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, product_id) DO UPDATE SET quantity = excluded.quantity, added_at = excluded.added_at
            """,
            (uid, pid, new_q, _c_now()),
        )
        self._conn.commit()
        total_cnt = int(
            cur.execute("SELECT COALESCE(SUM(quantity), 0) FROM cart_items WHERE user_id = ?", (uid,)).fetchone()[0]
        )
        return {"ok": True, "product_id": pid, "quantity": new_q, "cart_count": total_cnt}

    @offload_db
    def set_cart_qty(self, user_id: int, product_id: int, qty: int) -> dict[str, Any]:
        uid, pid, q = int(user_id), int(product_id), int(qty)
        cur = self._conn.cursor()
        if q <= 0:
            cur.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (uid, pid))
            self._conn.commit()
            return {"ok": True, "removed": True, "quantity": 0}
        prod = cur.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not self._is_cart_eligible_row(prod):
            cur.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (uid, pid))
            self._conn.commit()
            return {"ok": False, "error": "ineligible"}
        stock = self._avail_stock_unlocked(cur, pid)
        if stock <= 0:
            cur.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (uid, pid))
            self._conn.commit()
            return {"ok": False, "error": "out_of_stock"}
        eff_q = max(1, min(10, stock, q))
        cur.execute(
            """
            INSERT INTO cart_items (user_id, product_id, quantity, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, product_id) DO UPDATE SET quantity = excluded.quantity, added_at = excluded.added_at
            """,
            (uid, pid, eff_q, _c_now()),
        )
        self._conn.commit()
        return {"ok": True, "removed": False, "quantity": eff_q}

    @offload_db
    def remove_from_cart(self, user_id: int, product_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (int(user_id), int(product_id))
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def clear_cart(self, user_id: int) -> int:
        cur = self._conn.execute("DELETE FROM cart_items WHERE user_id = ?", (int(user_id),))
        self._conn.commit()
        return int(cur.rowcount)

    @offload_db
    def count_cart_items(self, user_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM cart_items WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def get_cart_view(self, user_id: int, lang: str = "en") -> dict[str, Any]:
        uid = int(user_id)
        cur = self._conn.cursor()
        u_row = cur.execute(
            "SELECT wallet_units, reseller_discount_pct, verified_phone FROM users WHERE user_id = ?", (uid,)
        ).fetchone()
        vip_pct = max(0, min(80, int(u_row["reseller_discount_pct"] or 0))) if u_row else 0
        bal_units = int(u_row["wallet_units"] or 0) if u_row else 0
        bundle_tiers = self._get_bundle_tiers_unlocked() if hasattr(self, "_get_bundle_tiers_unlocked") else []

        rows = cur.execute(
            """
            SELECT c.product_id, c.quantity, p.*
            FROM cart_items c
            JOIN products p ON p.id = c.product_id
            WHERE c.user_id = ?
            ORDER BY c.added_at ASC, c.product_id ASC
            """,
            (uid,),
        ).fetchall()

        items: list[dict[str, Any]] = []
        total_usdt = Decimal("0.00")
        total_qty = 0
        dropped = 0
        for r in rows:
            pid = int(r["product_id"])
            if not self._is_cart_eligible_row(r):
                cur.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (uid, pid))
                dropped += 1
                continue
            stock = self._avail_stock_unlocked(cur, pid)
            qty = min(int(r["quantity"]), max(1, stock), 10)
            p_cat = r["category"] if "category" in r.keys() else "Global"
            fl_pct = (
                self._get_active_flash_pct_unlocked(pid, p_cat)
                if hasattr(self, "_get_active_flash_pct_unlocked")
                else 0
            )
            pr = resolve_qty_pricing(
                r["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=bundle_tiers, flash_pct=fl_pct
            )
            line_sub = pr.subtotal_usdt
            in_stock = stock >= qty and stock > 0
            if in_stock:
                total_usdt += line_sub
                total_qty += qty
            items.append(
                {
                    "product_id": pid,
                    "name": str(r["name_sw"] if lang == "sw" else r["name_en"]),
                    "name_en": str(r["name_en"]),
                    "name_sw": str(r["name_sw"]),
                    "unit_price_usdt": str(r["price_usdt"]),
                    "quantity": qty,
                    "stock": stock,
                    "in_stock": in_stock,
                    "line_total_usdt": line_sub,
                    "discount_pct": pr.effective_pct,
                    "discount_source": pr.source,
                }
            )
        if dropped:
            self._conn.commit()
        bal_usdt = (Decimal(bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        return {
            "items": items,
            "total_qty": total_qty,
            "subtotal_usdt": total_usdt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "wallet_usdt": bal_usdt,
            "can_pay_wallet": bool(items and all(i["in_stock"] for i in items) and bal_units >= _c_units(total_usdt)),
            "short_usdt": max(
                Decimal("0.00"),
                (Decimal(_c_units(total_usdt) - bal_units) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                ),
            )
            if bal_units < _c_units(total_usdt)
            else Decimal("0.00"),
        }

    @offload_db
    def cart_checkout_wallet_atomic(
        self,
        user_id: int,
        chat_id: int,
        lang: str = "en",
        *,
        expected_total_units: int | None = None,
    ) -> dict[str, Any]:
        """Atomically pay for all cart items via Wallet and allocate FIFO stock per order."""
        from app.country_lock import phone_matches_prefixes

        uid = int(user_id)
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            u_row = cur.execute(
                "SELECT wallet_units, reseller_discount_pct, verified_phone, source_channel, is_banned FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
            if not u_row:
                self._conn.rollback()
                return {"ok": False, "error": "empty"}
            if int(u_row["is_banned"] or 0) == 1:
                self._conn.rollback()
                return {"ok": False, "error": "banned"}
            vip_pct = max(0, min(80, int(u_row["reseller_discount_pct"] or 0)))
            bal_units = int(u_row["wallet_units"] or 0)
            vphone = str(u_row["verified_phone"] or "").strip()
            src_ch = u_row["source_channel"]
            bundle_tiers = self._get_bundle_tiers_unlocked() if hasattr(self, "_get_bundle_tiers_unlocked") else []

            cart_rows = cur.execute(
                """
                SELECT c.product_id, c.quantity, p.*
                FROM cart_items c
                JOIN products p ON p.id = c.product_id
                WHERE c.user_id = ?
                ORDER BY c.added_at ASC, c.product_id ASC
                """,
                (uid,),
            ).fetchall()
            if not cart_rows:
                self._conn.rollback()
                return {"ok": False, "error": "empty"}

            now = _c_now()
            plan: list[dict[str, Any]] = []
            total_units = 0
            for r in cart_rows:
                pid = int(r["product_id"])
                if not self._is_cart_eligible_row(r):
                    self._conn.rollback()
                    return {"ok": False, "error": "item_unavailable", "product_name": str(r["name_en"])}
                p_rule = str((r["allowed_country_prefixes"] if "allowed_country_prefixes" in r.keys() else "") or "").strip()
                if p_rule and (not vphone or not phone_matches_prefixes(vphone, p_rule)):
                    self._conn.rollback()
                    return {"ok": False, "error": "country_blocked", "product_name": str(r["name_en"])}
                qty = max(1, min(10, int(r["quantity"])))
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC LIMIT ?
                    """,
                    (pid, now, qty),
                ).fetchall()
                if len(qr_rows) < qty:
                    self._conn.rollback()
                    return {
                        "ok": False,
                        "error": "out_of_stock",
                        "product_name": str(r["name_sw"] if lang == "sw" else r["name_en"]),
                        "available": len(qr_rows),
                    }
                p_cat = r["category"] if "category" in r.keys() else "Global"
                fl_pct = (
                    self._get_active_flash_pct_unlocked(pid, p_cat)
                    if hasattr(self, "_get_active_flash_pct_unlocked")
                    else 0
                )
                pr = resolve_qty_pricing(
                    r["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=bundle_tiers, flash_pct=fl_pct
                )
                line_units = _c_units(pr.subtotal_usdt)
                total_units += line_units
                plan.append(
                    {
                        "product": r,
                        "qty": qty,
                        "line_price": pr.subtotal_usdt,
                        "line_units": line_units,
                        "qr_rows": qr_rows,
                    }
                )

            if expected_total_units is not None and int(total_units) != int(expected_total_units):
                self._conn.rollback()
                return {
                    "ok": False,
                    "error": "price_changed",
                    "needed_usdt": (Decimal(total_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                }

            if bal_units < total_units:
                self._conn.rollback()
                return {
                    "ok": False,
                    "error": "insufficient_balance",
                    "balance_usdt": (Decimal(bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                    "needed_usdt": (Decimal(total_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                    "short_usdt": (Decimal(total_units - bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_CEILING),
                }

            created: list[dict[str, Any]] = []
            running_units = bal_units
            for entry in plan:
                r = entry["product"]
                pid = int(r["id"])
                qty = entry["qty"]
                line_price = entry["line_price"]
                line_units = entry["line_units"]
                qr_rows = entry["qr_rows"]
                snap_name = str(r["name_sw"] if lang == "sw" else r["name_en"])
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
                                base_price_usdt, expected_amount, expected_amount_units,
                                payment_method, status, tx_uid, tx_id, qr_stock_id,
                                chat_id, created_at, expires_at, paid_at, currency, quantity
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, 'WALLET', 'PAID', ?, ?, ?, ?, ?, ?, ?, 'USDT', ?)
                            """,
                            (
                                order_code, uid, pid, snap_name,
                                str(r["price_usdt"]), f"{line_price:.2f}", line_units,
                                f"WALLET:{order_code}", f"WALLET:{order_code}",
                                int(qr_rows[0]["id"]), int(chat_id), now, now, now, qty,
                            ),
                        )
                        order_id = int(cur.lastrowid)
                        if src_ch:
                            cur.execute("UPDATE orders SET source_channel = ? WHERE id = ?", (src_ch, order_id))
                        break
                    except sqlite3.IntegrityError:
                        continue
                if order_id is None:
                    self._conn.rollback()
                    raise RuntimeError("Could not allocate unique cart order code")

                for qr_r in qr_rows:
                    cur.execute(
                        "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                        (order_id, now, int(qr_r["id"])),
                    )
                running_units -= line_units
                cur.execute(
                    "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                    "VALUES (?, ?, 'PURCHASE', ?, ?)",
                    (uid, -line_units, f"Cart Checkout #{order_code}", now),
                )
                created.append(
                    {
                        "order": dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()),
                        "qr_items": [dict(x) for x in qr_rows],
                    }
                )

            cur.execute(
                "UPDATE users SET wallet_units = ?, updated_at = ? WHERE user_id = ?",
                (running_units, now, uid),
            )
            cur.execute("DELETE FROM cart_items WHERE user_id = ?", (uid,))
            self._conn.commit()
            return {
                "ok": True,
                "orders": created,
                "total_usdt": (Decimal(total_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "new_balance_usdt": (Decimal(running_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN),
            }
        except Exception:
            self._conn.rollback()
            raise

    # ---------------------- Referral Milestones & Leaderboard ----------------------
    @offload_db
    def check_and_award_referral_milestones(self, referrer_user_id: int) -> list[dict[str, Any]]:
        """Award automatic Wallet milestone bonuses when referred buyers reach 5 / 10 / 25 paid buyers."""
        ref_uid = int(referrer_user_id)
        if ref_uid <= 0:
            return []
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            if not cur.execute("SELECT 1 FROM users WHERE user_id = ?", (ref_uid,)).fetchone():
                self._conn.rollback()
                return []
            ms_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'ref_milestones'").fetchone()
            milestones = _parse_milestones_setting(ms_row["value"] if ms_row else "")
            paid_buyers = int(
                cur.execute(
                    """
                    SELECT COUNT(DISTINCT o.user_id)
                    FROM orders o
                    JOIN users u ON u.user_id = o.user_id
                    WHERE u.referred_by = ?
                      AND o.status = 'PAID'
                      AND o.payment_method NOT IN ('REDEEM', 'WALLET')
                      AND o.replacement_for_order_id IS NULL
                      AND o.refunded_at IS NULL
                      AND (COALESCE(o.expected_amount_units, 0) >= 5000 OR COALESCE(o.expected_amount_tzs, 0) >= 1000)
                    """,
                    (ref_uid,),
                ).fetchone()[0]
            )
            awarded: list[dict[str, Any]] = []
            now = _c_now()
            for count_req, bonus_usdt in milestones:
                if paid_buyers < count_req:
                    continue
                exists = cur.execute(
                    "SELECT 1 FROM referral_milestone_claims WHERE user_id = ? AND milestone_count = ?",
                    (ref_uid, count_req),
                ).fetchone()
                if exists:
                    continue
                b_units = _c_units(bonus_usdt)
                cur.execute(
                    "INSERT INTO referral_milestone_claims (user_id, milestone_count, bonus_units, claimed_at) "
                    "VALUES (?, ?, ?, ?)",
                    (ref_uid, count_req, b_units, now),
                )
                cur.execute(
                    "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                    (b_units, now, ref_uid),
                )
                cur.execute(
                    "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                    "VALUES (?, ?, 'REFERRAL', ?, ?)",
                    (ref_uid, b_units, f"Referral Milestone: {count_req} buyers", now),
                )
                awarded.append({"milestone": count_req, "bonus_usdt": bonus_usdt, "paid_buyers": paid_buyers})
            if awarded:
                self._conn.commit()
            else:
                self._conn.rollback()
            return awarded
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return []
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_referral_milestone_progress(self, user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        cur = self._conn.cursor()
        ms_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'ref_milestones'").fetchone()
        milestones = _parse_milestones_setting(ms_row["value"] if ms_row else "")
        paid_buyers = int(
            cur.execute(
                """
                SELECT COUNT(DISTINCT o.user_id)
                FROM orders o
                JOIN users u ON u.user_id = o.user_id
                WHERE u.referred_by = ?
                  AND o.status = 'PAID'
                  AND o.payment_method != 'REDEEM'
                  AND o.refunded_at IS NULL
                """,
                (uid,),
            ).fetchone()[0]
        )
        claimed = {
            int(r[0])
            for r in cur.execute(
                "SELECT milestone_count FROM referral_milestone_claims WHERE user_id = ?", (uid,)
            ).fetchall()
        }
        next_ms = next(((c, b) for c, b in milestones if c not in claimed and c > paid_buyers), None)
        if next_ms is None:
            next_ms = next(((c, b) for c, b in milestones if c not in claimed), None)
        return {
            "paid_buyers": paid_buyers,
            "milestones": [{"count": c, "bonus_usdt": b, "claimed": c in claimed} for c, b in milestones],
            "next_milestone": {"count": next_ms[0], "bonus_usdt": next_ms[1]} if next_ms else None,
        }

    @offload_db
    def get_monthly_referral_leaderboard(self, limit: int = 5) -> list[dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        month_start = int(datetime(now_dt.year, now_dt.month, 1, tzinfo=timezone.utc).timestamp())
        rows = self._conn.execute(
            """
            SELECT r.user_id, r.full_name, r.username, COUNT(DISTINCT o.user_id) AS buyers
            FROM orders o
            JOIN users u ON u.user_id = o.user_id
            JOIN users r ON r.user_id = u.referred_by
            WHERE o.status = 'PAID'
              AND o.payment_method != 'REDEEM'
              AND o.refunded_at IS NULL
              AND COALESCE(o.paid_at, o.created_at) >= ?
            GROUP BY r.user_id
            HAVING buyers > 0
            ORDER BY buyers DESC, r.user_id ASC
            LIMIT ?
            """,
            (month_start, max(1, min(20, int(limit)))),
        ).fetchall()
        return [
            {
                "rank": idx,
                "label": _anon_name(r["full_name"], r["username"], int(r["user_id"])),
                "buyers": int(r["buyers"]),
            }
            for idx, r in enumerate(rows, start=1)
        ]

    # ---------------------- Smart Restock Forecast (/digest) ----------------------
    @offload_db
    def get_restock_forecast(self, days_window: int = 7, warn_days: float = 3.0, limit: int = 8) -> list[dict[str, Any]]:
        win = max(1, int(days_window))
        cutoff = _c_now() - win * 86400
        rows = self._conn.execute(
            """
            SELECT p.id, p.name_en, p.name_sw,
                   (SELECT COUNT(*) FROM qr_stock q
                    WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0
                      AND q.reserve_for_redeem = 0
                      AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER))
                   ) AS avail_stock,
                   COALESCE((
                    SELECT SUM(COALESCE(o.quantity, 1))
                    FROM orders o
                    WHERE o.product_id = p.id
                      AND o.status = 'PAID'
                      AND o.payment_method != 'REDEEM'
                      AND o.refunded_at IS NULL
                      AND COALESCE(o.paid_at, o.created_at) >= ?
                   ), 0) AS sold_win
            FROM products p
            WHERE p.is_active = 1
              AND COALESCE(p.is_deleted, 0) = 0
              AND p.vendor_id IS NULL
              AND COALESCE(p.product_type, 'ESIM') IN ('ESIM', 'CODE', 'FILE')
            """,
            (cutoff,),
        ).fetchall()
        forecasts: list[dict[str, Any]] = []
        for r in rows:
            sold = int(r["sold_win"] or 0)
            stock = int(r["avail_stock"] or 0)
            if sold <= 0:
                continue
            daily = sold / float(win)
            days_left = stock / daily if daily > 0 else 999.0
            if days_left <= float(warn_days):
                forecasts.append(
                    {
                        "product_id": int(r["id"]),
                        "name_en": str(r["name_en"]),
                        "name_sw": str(r["name_sw"]),
                        "stock": stock,
                        "sold_window": sold,
                        "days_window": win,
                        "daily_rate": round(daily, 2),
                        "days_left": round(days_left, 1),
                    }
                )
        forecasts.sort(key=lambda x: (x["days_left"], -x["sold_window"]))
        return forecasts[: max(1, int(limit))]

    # ---------------------- 3x-ui Low-Data Alert (<15% remaining) ----------------------
    @offload_db
    def get_recent_xui_orders_for_low_data_check(self, limit: int = 25) -> list[dict[str, Any]]:
        o_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "xui_client_email" not in o_cols:
            return []
        cutoff = _c_now() - 45 * 86400
        rows = self._conn.execute(
            """
            SELECT o.id, o.user_id, o.chat_id, o.order_code, o.product_id, o.product_name_snapshot,
                   o.xui_client_email, o.xui_client_uuid, o.renew_target_order_id, u.lang
            FROM orders o
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.xui_client_email IS NOT NULL
              AND TRIM(o.xui_client_email) != ''
              AND COALESCE(o.paid_at, o.created_at) >= ?
            ORDER BY COALESCE(o.paid_at, o.created_at) DESC
            LIMIT ?
            """,
            (cutoff, max(1, min(100, int(limit)))),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def should_send_low_data_alert(self, order_id: int, expiry_ts: int | None) -> bool:
        row = self._conn.execute(
            "SELECT last_expiry_ts, alerted_at FROM low_data_alerts WHERE order_id = ?", (int(order_id),)
        ).fetchone()
        if not row:
            return True
        prev_exp = row["last_expiry_ts"]
        if expiry_ts and prev_exp and int(expiry_ts) > int(prev_exp) + 3600:
            return True
        if (time.time() - int(row["alerted_at"] or 0)) >= 7 * 86400 and not prev_exp:
            return True
        return False

    @offload_db
    def mark_low_data_alert_sent(self, order_id: int, expiry_ts: int | None) -> None:
        self._conn.execute(
            """
            INSERT INTO low_data_alerts (order_id, last_expiry_ts, alerted_at)
            VALUES (?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET last_expiry_ts = excluded.last_expiry_ts, alerted_at = excluded.alerted_at
            """,
            (int(order_id), int(expiry_ts) if expiry_ts else None, _c_now()),
        )
        self._conn.commit()

    # ---------------------- Fast Bulk Mini App Catalog Snapshot ----------------------
    @offload_db
    def get_webapp_catalog_snapshot(self, user_id: int, default_tzs_rate: int = 2700) -> dict[str, Any]:
        """Fetch the entire Mini App catalog + trust stats + TZS/FX + cart in ONE SQLite worker trip."""
        cur = self._conn.cursor()
        uid = int(user_id)

        # Settings in one scan (locked, usdt_tzs_rate, tzs_price:*, fx_rate:*, flash_sale_cfg, bundle_tiers)
        settings_rows = cur.execute(
            "SELECT key, value FROM bot_settings "
            "WHERE key IN ('locked', 'usdt_tzs_rate', 'flash_sale_cfg', 'bundle_tiers') "
            "OR key LIKE 'tzs_price:%' OR key LIKE 'fx_rate:%'"
        ).fetchall()
        locked = False
        rate = max(1, int(default_tzs_rate))
        tzs_prices: dict[int, int] = {}
        fx_overrides: dict[str, str] = {}
        flash_raw = ""
        bundle_raw = ""
        for r in settings_rows:
            k = str(r["key"])
            v = str(r["value"] or "").strip()
            if k == "locked":
                locked = v == "1"
            elif k == "flash_sale_cfg":
                flash_raw = v
            elif k == "bundle_tiers":
                bundle_raw = v
            elif k == "usdt_tzs_rate":
                try:
                    rv = int(v)
                    if rv > 0:
                        rate = rv
                except ValueError:
                    pass
            elif k.startswith("tzs_price:"):
                pid_s = k.split(":", 1)[1]
                if pid_s.isdigit():
                    try:
                        pv = int(v)
                        if pv > 0:
                            tzs_prices[int(pid_s)] = pv
                    except ValueError:
                        pass
            elif k.startswith("fx_rate:"):
                fx_overrides[k] = v

        # Bulk available stock counts
        stock_map: dict[int, int] = {
            int(r["product_id"]): int(r["cnt"])
            for r in cur.execute(
                """
                SELECT product_id, COUNT(*) AS cnt
                FROM qr_stock
                WHERE status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                  AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                GROUP BY product_id
                """
            ).fetchall()
        }

        # Bulk product trust stats (one GROUP BY scan over orders)
        o_cols = {r[1] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
        fb_expr_good = "SUM(CASE WHEN feedback_rating = 1 THEN 1 ELSE 0 END)" if "feedback_rating" in o_cols else "0"
        fb_expr_bad = "SUM(CASE WHEN feedback_rating = -1 THEN 1 ELSE 0 END)" if "feedback_rating" in o_cols else "0"
        trust_map: dict[int, tuple[int, int, int]] = {}
        for r in cur.execute(
            f"""
            SELECT product_id, COUNT(*) AS sold_cnt, {fb_expr_good} AS good_cnt, {fb_expr_bad} AS bad_cnt
            FROM orders
            WHERE status = 'PAID' AND payment_method != 'REDEEM'
            GROUP BY product_id
            """
        ).fetchall():
            good = int(r["good_cnt"] or 0)
            bad = int(r["bad_cnt"] or 0)
            tot_r = good + bad
            pct = int(round((good * 100.0) / tot_r)) if tot_r > 0 else 0
            trust_map[int(r["product_id"])] = (pct, int(r["sold_cnt"] or 0), tot_r)

        # Active vendors map in one scan
        vendors_map: dict[int, str] = {}
        try:
            for r in cur.execute("SELECT id, shop_name FROM vendors WHERE status = 'ACTIVE'").fetchall():
                vendors_map[int(r["id"])] = str(r["shop_name"] or "")
        except sqlite3.OperationalError:
            pass

        # Active approved products in one scan
        p_cols = {r[1] for r in cur.execute("PRAGMA table_info(products)").fetchall()}
        del_cond = "AND COALESCE(is_deleted, 0) = 0" if "is_deleted" in p_cols else ""
        appr_cond = "AND COALESCE(approval_status, 'APPROVED') = 'APPROVED'" if "approval_status" in p_cols else ""
        prods = [
            dict(r)
            for r in cur.execute(
                f"""
                SELECT * FROM products
                WHERE is_active = 1 {del_cond} {appr_cond}
                ORDER BY CAST(price_usdt AS REAL) ASC, id ASC
                """
            ).fetchall()
        ]
        for p in prods:
            pid = int(p["id"])
            ptype = str(p.get("product_type") or "ESIM").upper()
            p["stock_count"] = 999 if ptype in ("MANUAL", "XUI") else stock_map.get(pid, 0)

        # User info + cart in same trip
        u_row = cur.execute(
            "SELECT lang, wallet_units, reseller_discount_pct, verified_phone FROM users WHERE user_id = ?", (uid,)
        ).fetchone()
        user_dict = dict(u_row) if u_row else None
        vip_pct = max(0, min(80, int(u_row["reseller_discount_pct"] or 0))) if u_row else 0
        bal_units = int(u_row["wallet_units"] or 0) if u_row else 0
        bundle_tiers = self._get_bundle_tiers_unlocked() if hasattr(self, "_get_bundle_tiers_unlocked") else []

        cart_rows = cur.execute(
            """
            SELECT c.product_id, c.quantity, p.*
            FROM cart_items c
            JOIN products p ON p.id = c.product_id
            WHERE c.user_id = ?
            ORDER BY c.added_at ASC, c.product_id ASC
            """,
            (uid,),
        ).fetchall()
        cart_items: list[dict[str, Any]] = []
        total_usdt = Decimal("0.00")
        total_qty = 0
        lang_pref = str((user_dict or {}).get("lang") or "en")
        for r in cart_rows:
            if not self._is_cart_eligible_row(r):
                continue
            pid = int(r["product_id"])
            stk = stock_map.get(pid, 0)
            q = min(int(r["quantity"]), max(1, stk), 10)
            p_cat = r["category"] if "category" in r.keys() else "Global"
            fl_pct = (
                self._get_active_flash_pct_unlocked(pid, p_cat)
                if hasattr(self, "_get_active_flash_pct_unlocked")
                else 0
            )
            pr = resolve_qty_pricing(r["price_usdt"], q, vip_pct=vip_pct, bundle_tiers=bundle_tiers, flash_pct=fl_pct)
            in_stk = stk >= q and stk > 0
            if in_stk:
                total_usdt += pr.subtotal_usdt
                total_qty += q
            cart_items.append(
                {
                    "product_id": pid,
                    "name": str(r["name_sw"] if lang_pref == "sw" else r["name_en"]),
                    "unit_price_usdt": str(r["price_usdt"]),
                    "quantity": q,
                    "stock": stk,
                    "in_stock": in_stk,
                    "line_total_usdt": pr.subtotal_usdt,
                    "discount_pct": pr.effective_pct,
                }
            )
        bal_usdt = (Decimal(bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        cart_view = {
            "items": cart_items,
            "total_qty": total_qty,
            "subtotal_usdt": total_usdt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "wallet_usdt": bal_usdt,
            "can_pay_wallet": bool(cart_items and all(i["in_stock"] for i in cart_items) and bal_units >= _c_units(total_usdt)),
            "short_usdt": (
                (Decimal(_c_units(total_usdt) - bal_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                if bal_units < _c_units(total_usdt)
                else Decimal("0.00")
            ),
        }

        from app.pricing import parse_bundle_tiers, parse_flash_sale
        flash_sale = parse_flash_sale(flash_raw) if flash_raw else None
        bundle_tiers = parse_bundle_tiers(bundle_raw) if bundle_raw else []
        return {
            "locked": locked,
            "rate": rate,
            "tzs_prices": tzs_prices,
            "fx_overrides": fx_overrides,
            "trust_map": trust_map,
            "vendors_map": vendors_map,
            "products": prods,
            "user": user_dict,
            "cart": cart_view,
            "flash_sale": flash_sale,
            "bundle_tiers": bundle_tiers,
        }
