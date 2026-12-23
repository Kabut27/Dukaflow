"""Vendor Self-Service Portal endpoints for the Telegram Mini App (`/api/shop/vendor/*`)."""
from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any

from telegram.constants import ParseMode

from app.locales import esc

logger = logging.getLogger(__name__)


def _parse_json(body_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        data = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def handle_webapp_vendor_api(
    *,
    method: str,
    path: str,
    qparams: dict[str, list[str]],
    body_bytes: bytes | None,
    uid: int,
    auth_user: dict[str, Any],
    bot: Any,
    db: Any,
    settings: Any,
) -> tuple[int, str, dict[str, Any]]:
    v = await db.get_vendor_by_user(uid) if hasattr(db, "get_vendor_by_user") else None

    if method == "POST" and path == "/api/shop/vendor/apply":
        if v:
            return 409, "Conflict", {"ok": False, "error": "already_vendor", "status": str(v.get("status") or "")}
        payload = _parse_json(body_bytes) or {}
        shop_name = str(payload.get("shop_name") or "").strip()[:60]
        category = str(payload.get("category") or "General").strip()[:40] or "General"
        desc = str(payload.get("description") or "").strip()[:300]
        payout_info = str(payload.get("payout_info") or "").strip()[:160]
        if len(shop_name) < 3 or len(payout_info) < 4:
            return 400, "Bad Request", {"ok": False, "error": "shop_name_and_payout_required"}
        v_new = await db.apply_vendor(uid, shop_name, category, desc or shop_name, payout_info)
        if bot is not None and hasattr(bot, "send_message"):
            for aid in getattr(settings, "admin_ids", ()) or ():
                try:
                    await bot.send_message(
                        chat_id=int(aid),
                        text=(
                            f"🏪 <b>Ombi Jipya la Duka (Mini App)</b>\n\n"
                            f"Duka: <b>{esc(shop_name)}</b>\n"
                            f"Mmiliki: {esc(auth_user.get('full_name') or str(uid))} (<code>{uid}</code>)\n"
                            f"Malipo: <code>{esc(payout_info)}</code>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        return 200, "OK", {"ok": True, "vendor_id": int(v_new["id"]), "status": str(v_new.get("status") or "PENDING")}

    if not v:
        return 403, "Forbidden", {"ok": False, "error": "not_a_vendor"}

    vid = int(v["id"])
    v_status = str(v.get("status") or "PENDING").upper()

    if method == "GET" and path == "/api/shop/vendor/dashboard":
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        det = await db.get_vendor_earnings_detail(vid, default_tzs_rate=rate) if hasattr(db, "get_vendor_earnings_detail") else None
        vd = (det or {}).get("vendor") or {}

        bal_usdt = (
            f"{vd['balance_usdt']:.2f}"
            if "balance_usdt" in vd
            else f"{(Decimal(int(v.get('balance_units') or 0)) / Decimal(10000)):.2f}"
        )
        esc_usdt = (
            f"{vd['pending_escrow_usdt']:.2f}"
            if "pending_escrow_usdt" in vd
            else f"{(Decimal(int(v.get('pending_units') or 0)) / Decimal(10000)):.2f}"
        )

        prods = await db.list_vendor_products(vid) if hasattr(db, "list_vendor_products") else []
        m_orders = await db.list_vendor_manual_orders(vid, limit=20) if hasattr(db, "list_vendor_manual_orders") else []
        payouts = await db.list_vendor_payouts(status=None, vendor_id=vid, limit=15) if hasattr(db, "list_vendor_payouts") else []
        recent_sales = (det or {}).get("recent_sales") or []

        def _fmt_po_amt(po: dict[str, Any]) -> str:
            if "amount_units" in po and po.get("amount_units") is not None:
                return f"{(Decimal(int(po['amount_units'])) / Decimal(10000)):.2f}"
            return str(po.get("amount_usdt") or "0.00")

        return 200, "OK", {
            "ok": True,
            "vendor": {
                "id": vid,
                "shop_name": str(v.get("shop_name") or ""),
                "status": v_status,
                "commission_pct": int(v.get("commission_pct") or 10),
                "payout_info": str(v.get("payout_info") or v.get("payout_details") or ""),
                "gross_usdt": f"{vd.get('gross_usdt', Decimal('0.00')):.2f}",
                "gross_tzs": int(vd.get("gross_tzs") or 0),
                "net_usdt": f"{vd.get('net_usdt', Decimal('0.00')):.2f}",
                "commission_usdt": f"{vd.get('commission_usdt', Decimal('0.00')):.2f}",
                "balance_usdt": bal_usdt,
                "pending_escrow_usdt": esc_usdt,
                "paid_out_usdt": f"{vd.get('paid_out_usdt', Decimal('0.00')):.2f}",
                "pending_payout_usdt": f"{vd.get('pending_payout_usdt', Decimal('0.00')):.2f}",
                "sales_count": int(vd.get("sales_count") or 0),
            },
            "products": [
                {
                    "id": int(p["id"]),
                    "name": str(p.get("name_sw") or p.get("name_en") or ""),
                    "desc": str(p.get("desc_sw") or p.get("desc_en") or ""),
                    "price_usdt": str(p.get("price_usdt") or "0.00"),
                    "category": str(p.get("category") or "General"),
                    "type": str(p.get("product_type") or "CODE").upper(),
                    "stock": int(p.get("stock_count") or 0),
                    "unlimited": str(p.get("product_type") or "").upper() in ("MANUAL", "XUI"),
                    "is_active": bool(p.get("is_active")),
                    "approval_status": str(p.get("approval_status") or "APPROVED").upper(),
                }
                for p in (prods or [])
            ],
            "manual_orders": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "product_name": str(o.get("product_name_snapshot") or ""),
                    "status": str(o.get("status") or ""),
                    "amount": (
                        f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                        if o.get("payment_method") in ("SELCOM_LIPA", "DALIPAY")
                        else f"${o.get('expected_amount') or '0.00'} USDT"
                    ),
                    "delivered": bool(o.get("vendor_delivered_at") or o.get("delivered_at")),
                    "escrow_released": bool(o.get("escrow_released")),
                    "created_at": int(o.get("paid_at") or o.get("created_at") or 0),
                }
                for o in (m_orders or [])
            ],
            "payouts": [
                {
                    "id": int(po["id"]),
                    "amount_usdt": _fmt_po_amt(po),
                    "status": str(po.get("status") or "PENDING").upper(),
                    "payout_info": str(po.get("payout_info") or po.get("payout_details") or ""),
                    "created_at": int(po.get("created_at") or 0),
                }
                for po in (payouts or [])
            ],
            "recent_sales": [
                {
                    "order_code": str(s["order_code"]),
                    "product_name": str(s.get("product_name_snapshot") or ""),
                    "amount": (
                        f"{int(s.get('expected_amount_tzs') or 0):,} TZS"
                        if s.get("payment_method") in ("SELCOM_LIPA", "DALIPAY")
                        else f"${s.get('expected_amount') or '0.00'}"
                    ),
                    "created_at": int(s.get("paid_at") or s.get("created_at") or 0),
                }
                for s in recent_sales[:8]
            ],
        }

    if v_status != "ACTIVE" and path != "/api/shop/vendor/payout":
        return 403, "Forbidden", {"ok": False, "error": f"vendor_status_{v_status.lower()}"}

    if method == "POST" and path == "/api/shop/vendor/product-save":
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("id")
        is_new = not (str(pid_raw or "").isdigit() and int(pid_raw) > 0)
        name = str(payload.get("name") or "").strip()[:100]
        desc = str(payload.get("desc") or "").strip()[:800]
        ptype = str(payload.get("type") or "CODE").strip().upper()
        if ptype not in ("CODE", "ESIM", "FILE", "MANUAL"):
            ptype = "CODE"
        try:
            price_dec = Decimal(str(payload.get("price_usdt") or "0").strip())
            if not price_dec.is_finite() or price_dec < Decimal("0.20") or price_dec > Decimal("10000"):
                raise InvalidOperation()
        except InvalidOperation:
            return 400, "Bad Request", {"ok": False, "error": "invalid_price_usdt"}
        if len(name) < 2:
            return 400, "Bad Request", {"ok": False, "error": "invalid_name"}

        if is_new:
            cat = str(v.get("shop_name") or "Vendor")[:50]
            pid = int(await db.add_vendor_product(vid, name, name, desc or name, desc or name, f"{price_dec:.2f}", category=cat, product_type=ptype))
            if bot is not None and hasattr(bot, "send_message"):
                for aid in getattr(settings, "admin_ids", ()) or ():
                    try:
                        await bot.send_message(
                            chat_id=int(aid),
                            text=f"📦 <b>Bidhaa Mpya ya Vendor ({esc(v['shop_name'])})</b>\n\n{esc(name)} · <b>${price_dec:.2f}</b> ({ptype})\nInasubiri idhini yako.",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
            return 200, "OK", {"ok": True, "product_id": pid, "created": True}

        pid = int(pid_raw)
        ok_u = await db.update_vendor_product(vid, pid, name, f"{price_dec:.2f}", desc or name)
        if not ok_u:
            return 404, "Not Found", {"ok": False, "error": "product_not_found"}
        return 200, "OK", {"ok": True, "product_id": pid, "created": False}

    if method == "POST" and path == "/api/shop/vendor/product-toggle":
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        new_st = await db.toggle_vendor_product_active(vid, int(pid_raw))
        if new_st is None:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        return 200, "OK", {"ok": True, "is_active": bool(new_st)}

    if method == "POST" and path == "/api/shop/vendor/stock-add":
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        raw_lines = str(payload.get("items_text") or "")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        prod = await db.get_product(int(pid_raw))
        if not prod or int(prod.get("vendor_id") or 0) != vid:
            return 403, "Forbidden", {"ok": False, "error": "not_your_product"}
        lines = [ln.strip() for ln in raw_lines.splitlines() if ln.strip()][:100]
        if not lines:
            return 400, "Bad Request", {"ok": False, "error": "empty_stock_lines"}
        added = await db.add_qr_texts_bulk(int(pid_raw), lines, added_by=uid)
        added_cnt = int(added[0]) if isinstance(added, (tuple, list)) else int(added or 0)
        return 200, "OK", {"ok": True, "added": added_cnt, "submitted": len(lines)}

    if method == "POST" and path == "/api/shop/vendor/order-deliver":
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        note_txt = str(payload.get("note") or "").strip()[:1200]
        if not str(oid_raw or "").isdigit() or len(note_txt) < 2:
            return 400, "Bad Request", {"ok": False, "error": "order_id_and_note_required"}
        oid = int(oid_raw)
        mo = await db.get_vendor_manual_order(oid, vid)
        if not mo:
            return 404, "Not Found", {"ok": False, "error": "order_not_found"}
        res_d = await db.mark_vendor_order_delivered(oid, uid, note_txt)
        if not res_d:
            return 409, "Conflict", {"ok": False, "error": "already_delivered_or_invalid"}
        if bot is not None and hasattr(bot, "send_message"):
            try:
                await bot.send_message(
                    chat_id=int(mo["user_id"]),
                    text=(
                        f"📦 <b>Huduma Yako Imetumwa — Oda #{esc(mo['order_code'])}</b>\n"
                        f"🏪 <b>Duka:</b> {esc(v['shop_name'])}\n\n"
                        f"<blockquote>{esc(note_txt)}</blockquote>\n\n"
                        "<i>Kama umepokea huduma salama, tafadhali thibitisha kwenye bot.</i>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception as exc:
                logger.warning("Vendor Mini App delivery notify failed: %s", exc)
        return 200, "OK", {"ok": True, "delivered": True}

    if method == "POST" and path == "/api/shop/vendor/payout":
        payload = _parse_json(body_bytes) or {}
        try:
            amt_dec = Decimal(str(payload.get("amount_usdt") or "0").strip())
            if amt_dec <= Decimal("0"):
                raise InvalidOperation()
        except InvalidOperation:
            return 400, "Bad Request", {"ok": False, "error": "invalid_amount"}
        p_info = str(payload.get("payout_info") or v.get("payout_info") or v.get("payout_details") or "").strip()[:160]
        try:
            po = await db.request_vendor_payout(vid, amt_dec, payout_info=p_info)
        except Exception as exc:
            return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "payout_failed"}
        if not po:
            return 400, "Bad Request", {"ok": False, "error": "insufficient_balance_or_min"}
        if bot is not None and hasattr(bot, "send_message"):
            for aid in getattr(settings, "admin_ids", ()) or ():
                try:
                    await bot.send_message(
                        chat_id=int(aid),
                        text=(
                            f"💸 <b>Ombi la Payout — {esc(v['shop_name'])}</b>\n\n"
                            f"Kiasi: <b>${amt_dec:.2f} USDT</b>\n"
                            f"Malipo: <code>{esc(p_info)}</code>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        return 200, "OK", {"ok": True, "payout_id": int(po["id"]) if isinstance(po, dict) and "id" in po else 0}

    return 404, "Not Found", {"ok": False, "error": "not_found"}
