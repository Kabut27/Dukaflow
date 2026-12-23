"""Extended Full-Control Admin CRUD endpoints for the Telegram Mini App (`/api/shop/admin/*`)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any

from telegram.constants import ParseMode

from app.locales import esc

logger = logging.getLogger(__name__)
_BG_BROADCAST_TASKS: set[asyncio.Task] = set()


def _parse_json(body_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        data = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _verify_totp_if_enabled(db: Any, uid: int, totp_code: str, settings: Any = None) -> bool:
    from app.webapp_features import require_miniapp_tfa
    return await require_miniapp_tfa(db, uid, totp_code, settings=settings)



def _parse_any_uid(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not (s.isdigit() or (s.startswith('-') and s[1:].isdigit())):
        return None
    v = int(s)
    return v if v != 0 else None


async def handle_webapp_admin_ext(
    *,
    method: str,
    path: str,
    qparams: dict[str, list[str]],
    body_bytes: bytes | None,
    uid: int,
    is_owner: bool,
    role: str,
    bot: Any,
    db: Any,
    settings: Any,
    verifier: Any,
) -> tuple[int, str, dict[str, Any]] | None:
    def _audit(action: str, target: str = "", details: str = "") -> Any:
        return db.log_audit(uid, role, action, target, details)

    # 1) PRODUCTS & STOCK
    if method == "GET" and path == "/api/shop/admin/product-detail":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        pid_raw = (qparams.get("id") or ["0"])[0]
        if not str(pid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        p = await db.get_product(int(pid_raw))
        if not p or p.get("is_deleted"):
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        pid_i = int(p["id"])
        tzs_raw = (await db.get_setting(f"prod_tzs:{pid_i}", "")).strip()
        tzs_override = (
            int(p.get("price_tzs") or p.get("tzs_price") or p.get("fixed_price_tzs") or 0)
            or (int(tzs_raw) if tzs_raw.isdigit() else 0)
        )
        counts = await db.stock_counts(pid_i) if hasattr(db, "stock_counts") else {}
        avail_c = int(counts.get("available", p.get("stock_count") or 0)) if isinstance(counts, dict) else int(p.get("stock_count") or 0)
        sold_c = int(counts.get("sold", 0)) if isinstance(counts, dict) else 0
        dinfo = await db.get_product_delivery_info(pid_i) if hasattr(db, "get_product_delivery_info") else {}
        d_note = str((dinfo or {}).get("delivery_note") or p.get("delivery_note") or "") if isinstance(dinfo, dict) else str(p.get("delivery_note") or "")
        return 200, "OK", {
            "ok": True,
            "product": {
                "id": pid_i,
                "name_en": str(p.get("name_en") or ""),
                "name_sw": str(p.get("name_sw") or ""),
                "desc_en": str(p.get("desc_en") or ""),
                "desc_sw": str(p.get("desc_sw") or ""),
                "price_usdt": str(p.get("price_usdt") or "0.00"),
                "price_tzs_override": tzs_override,
                "category": str(p.get("category") or "Global"),
                "type": str(p.get("product_type") or "ESIM").upper(),
                "is_active": bool(p.get("is_active")),
                "local_only": bool(p.get("local_price_only")),
                "delivery_note": d_note,
                "stock_available": avail_c,
                "stock_sold": sold_c,
            },
        }

    if method == "POST" and path == "/api/shop/admin/product-save":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes)
        if not payload:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        pid_raw = payload.get("id")
        is_new = not (str(pid_raw or "").isdigit() and int(pid_raw) > 0)

        name_sw = str(payload.get("name_sw") or payload.get("name_en") or "").strip()[:120]
        name_en = str(payload.get("name_en") or name_sw).strip()[:120]
        desc_sw = str(payload.get("desc_sw") or payload.get("desc_en") or "").strip()[:1500]
        desc_en = str(payload.get("desc_en") or desc_sw).strip()[:1500]
        category = str(payload.get("category") or "Global").strip()[:60] or "Global"
        ptype = str(payload.get("type") or "ESIM").strip().upper()
        if ptype not in ("ESIM", "CODE", "FILE", "MANUAL", "XUI", "XUI_FILE", "SSH_FILE"):
            ptype = "ESIM"
        try:
            price_dec = Decimal(str(payload.get("price_usdt") or "0").strip())
            if price_dec < Decimal("0.01") or price_dec > Decimal("100000"):
                raise InvalidOperation()
        except InvalidOperation:
            return 400, "Bad Request", {"ok": False, "error": "invalid_price_usdt"}
        if len(name_en) < 2:
            return 400, "Bad Request", {"ok": False, "error": "invalid_name"}

        tzs_raw = str(payload.get("price_tzs_override") or "").strip()
        tzs_val: int | None = None
        if tzs_raw and tzs_raw != "0":
            if not tzs_raw.isdigit() or int(tzs_raw) < 100:
                return 400, "Bad Request", {"ok": False, "error": "invalid_tzs_price"}
            tzs_val = int(tzs_raw)

        local_only = bool(payload.get("local_only"))
        delivery_note = str(payload.get("delivery_note") or "").strip()[:1000]

        if is_new:
            pid = int(
                await db.add_product(
                    name_en,
                    name_sw,
                    desc_en or name_en,
                    desc_sw or name_sw,
                    f"{price_dec:.2f}",
                    category=category,
                    product_type=ptype,
                )
            )
            if tzs_val is not None:
                await db.set_product_tzs_price(pid, tzs_val)
            if local_only:
                await db.toggle_product_local_price_only(pid)
            if delivery_note:
                await db.update_product_delivery_note(pid, delivery_note)
            await _audit("PRODUCT_ADD", f"pid={pid}", f"name={name_en} price=${price_dec:.2f} via=miniapp")
            return 200, "OK", {"ok": True, "product_id": pid, "created": True}

        pid = int(pid_raw)
        existing = await db.get_product(pid)
        if not existing or existing.get("is_deleted"):
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        await db.update_product_names(pid, name_en, name_sw)
        await db.update_product_descriptions(pid, desc_en, desc_sw)
        await db.update_product_price(pid, f"{price_dec:.2f}")
        await db.set_product_tzs_price(pid, tzs_val)
        await db.update_product_category(pid, category)
        await db.update_product_type(pid, ptype)
        await db.update_product_delivery_note(pid, delivery_note)
        if bool(existing.get("local_price_only")) != local_only:
            await db.toggle_product_local_price_only(pid)
        await _audit("PRODUCT_EDIT", f"pid={pid}", f"name={name_en} price=${price_dec:.2f} via=miniapp")
        return 200, "OK", {"ok": True, "product_id": pid, "created": False}

    if method == "POST" and path == "/api/shop/admin/product-delete":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        deleted = bool(await db.delete_product(int(pid_raw)))
        if not deleted:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        await _audit("PRODUCT_DELETE", f"pid={pid_raw}", "via=miniapp")
        return 200, "OK", {"ok": True, "deleted": True}

    if method == "POST" and path == "/api/shop/admin/stock-add":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        raw_lines = str(payload.get("items_text") or "")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        lines = [ln.strip() for ln in raw_lines.splitlines() if ln.strip()][:200]
        if not lines:
            return 400, "Bad Request", {"ok": False, "error": "empty_stock_lines"}
        added = await db.add_qr_texts_bulk(int(pid_raw), lines, added_by=uid)
        added_cnt = int(added[0]) if isinstance(added, (tuple, list)) else int(added or 0)
        await _audit("STOCK_BULK_ADD", f"pid={pid_raw}", f"added={added_cnt} via=miniapp")
        return 200, "OK", {"ok": True, "added": added_cnt, "submitted": len(lines)}

    if method == "POST" and path == "/api/shop/admin/stock-clear":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        cleared = await db.clear_available_stock(int(pid_raw))
        await _audit("STOCK_CLEAR", f"pid={pid_raw}", f"cleared={cleared} via=miniapp")
        return 200, "OK", {"ok": True, "cleared": int(cleared or 0)}

    # 2) ORDERS: DETAIL, DELIVER NO-STOCK, REFUND TO WALLET
    if method == "GET" and path == "/api/shop/admin/order-detail":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        oid_raw = (qparams.get("id") or ["0"])[0]
        if not str(oid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        o = await db.get_order(int(oid_raw))
        if not o:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        buyer = await db.get_user(int(o["user_id"])) or {}
        return 200, "OK", {
            "ok": True,
            "order": {
                "id": int(o["id"]),
                "order_code": str(o["order_code"]),
                "user_id": int(o["user_id"]),
                "buyer_name": str(buyer.get("full_name") or buyer.get("username") or o["user_id"]),
                "buyer_username": str(buyer.get("username") or ""),
                "product_name": str(o["product_name_snapshot"]),
                "status": str(o["status"]),
                "payment_method": str(o["payment_method"]),
                "amount": (
                    f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                    if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY")
                    else f"${o['expected_amount']} USDT"
                ),
                "tx_id": str(o.get("tx_id") or ""),
                "delivered": bool(o.get("delivered_at")),
                "refunded": bool(o.get("refunded_at")),
                "created_at": int(o.get("created_at") or 0),
                "paid_at": int(o.get("paid_at") or 0),
                "sms_preview": str(o.get("customer_sms_text") or "")[:300],
            },
        }

    if method == "POST" and path == "/api/shop/admin/order-action":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        act = str(payload.get("action") or "").strip().lower()
        if not str(oid_raw or "").isdigit() or act not in ("refund_wallet", "deliver_no_stock"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        oid = int(oid_raw)
        o = await db.get_order(oid)
        if not o:
            return 404, "Not Found", {"ok": False, "error": "not_found"}

        if act == "deliver_no_stock":
            if str(o["status"]).upper() != "PAID_NO_STOCK":
                return 409, "Conflict", {"ok": False, "error": "not_paid_no_stock"}
            res_f = await db.fulfill_pending_no_stock_order(oid)
            if not res_f:
                return 409, "Conflict", {"ok": False, "error": "still_out_of_stock"}
            delivered = False
            try:
                qr_list = res_f.get("qr_items") or ([res_f["qr_item"]] if res_f.get("qr_item") else [])
                delivered = bool(await verifier.deliver_and_mark(bot, res_f["order"], qr_list))
            except Exception as exc:
                logger.warning("Mini App deliver_no_stock failed: %s", exc)
            await _audit("ORDER_DELIVER_NO_STOCK", str(o["order_code"]), f"delivered={int(delivered)} via=miniapp")
            return 200, "OK", {"ok": True, "delivered": delivered}

        if o.get("refunded_at"):
            return 409, "Conflict", {"ok": False, "error": "already_refunded"}
        st_u = str(o["status"]).upper()
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        if st_u == "PAID_NO_STOCK":
            res_r = await db.refund_paid_no_stock_to_wallet_atomic(oid, default_tzs_rate=rate)
            if not res_r:
                return 409, "Conflict", {"ok": False, "error": "refund_failed"}
        elif st_u == "PAID":
            res_r = await db.refund_order_atomic(oid, mode="wallet", admin_id=uid)
            if not isinstance(res_r, dict) or not res_r.get("ok"):
                err_k = (res_r.get("error") if isinstance(res_r, dict) else None) or "refund_failed"
                return 409, "Conflict", {"ok": False, "error": str(err_k)}
            if o.get("xui_client_uuid"):
                try:
                    from app.handlers.admin import _delete_order_xui_clients
                    await _delete_order_xui_clients(verifier, o)
                except Exception as exc:
                    logger.warning("Mini App 3x-ui revoke after refund failed for #%s: %s", o.get("order_code"), exc)
        else:
            return 409, "Conflict", {"ok": False, "error": "cannot_refund_status"}
        ref_amt = (
            (res_r.get("refund_usdt") or res_r.get("refunded_usdt") or res_r.get("credited_usdt") or res_r.get("amount_usdt"))
            if isinstance(res_r, dict)
            else None
        )
        if ref_amt is None:
            return 409, "Conflict", {"ok": False, "error": "refund_amount_missing"}
        await _audit("ORDER_REFUND_WALLET", str(o["order_code"]), f"amt=${ref_amt} via=miniapp")
        if bot is not None and hasattr(bot, "send_message"):
            try:
                await bot.send_message(
                    chat_id=int(o["user_id"]),
                    text=f"💸 <b>Refund Imekamilika — Oda #{esc(o['order_code'])}</b>\n\nSalio la <b>${Decimal(str(ref_amt)):.2f} USDT</b> limerudishwa kwenye Wallet yako.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        return 200, "OK", {"ok": True, "refunded_usdt": f"{Decimal(str(ref_amt)):.2f}"}

    # 3) PROMOS: CREATE / DELETE COUPON & LAUNCH FLASH SALE
    if method == "POST" and path == "/api/shop/admin/coupon-create":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        code = str(payload.get("code") or "").strip().upper()[:32]
        raw_dt = str(payload.get("discount_type") or "PCT").strip().upper()
        dtype = 'FIXED' if raw_dt in ("FIXED", "AMOUNT", "USDT", "FLAT") else 'PERCENT'
        try:
            val_d = Decimal(str(payload.get("value") or "0").strip())
            if val_d <= 0 or (dtype == 'PERCENT' and val_d > 95):
                raise InvalidOperation()
        except InvalidOperation:
            return 400, "Bad Request", {"ok": False, "error": "invalid_discount_value"}
        if len(code) < 3 or not code.replace("_", "").replace("-", "").isalnum():
            return 400, "Bad Request", {"ok": False, "error": "invalid_code"}
        max_uses = max(0, int(payload.get("max_uses") or 0))
        valid_days = max(0, int(payload.get("valid_days") or 0))
        try:
            cid = await db.create_coupon(code, dtype, val_d, max_uses=max_uses, valid_days=valid_days)
        except Exception as exc:
            return 400, "Bad Request", {"ok": False, "error": str(exc)[:100] or "coupon_exists"}
        await _audit("COUPON_CREATE", code, f"{dtype}={val_d} max={max_uses} days={valid_days} via=miniapp")
        return 200, "OK", {"ok": True, "coupon_id": int(cid) if isinstance(cid, int) else 0, "code": code}

    if method == "POST" and path == "/api/shop/admin/coupon-delete":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        cid_raw = payload.get("coupon_id")
        if not str(cid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_coupon_id"}
        await db.delete_coupon(int(cid_raw))
        await _audit("COUPON_DELETE", f"cid={cid_raw}", "via=miniapp")
        return 200, "OK", {"ok": True, "deleted": True}

    if method == "POST" and path == "/api/shop/admin/flash-set":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        title = str(payload.get("title") or "Flash Sale").strip()[:60] or "Flash Sale"
        try:
            pct = int(payload.get("pct") or 0)
            hours = int(payload.get("hours") or 0)
        except (TypeError, ValueError):
            return 400, "Bad Request", {"ok": False, "error": "invalid_numbers"}
        if pct < 1 or pct > 80 or hours < 1 or hours > 720:
            return 400, "Bad Request", {"ok": False, "error": "pct_1_80_hours_1_720"}
        now_i = int(time.time())
        cfg = {"active": True, "title": title, "pct": pct, "scope": "ALL", "start_ts": now_i, "end_ts": now_i + hours * 3600}
        await db.set_flash_sale(cfg)
        await _audit("FLASH_SALE_START", title, f"pct={pct}% hours={hours} via=miniapp")
        return 200, "OK", {"ok": True, "flash_sale": cfg}

    # 4) SUPPORT INBOX
    if method == "GET" and path == "/api/shop/admin/support-threads":
        st_f = str((qparams.get("status") or ["OPEN"])[0] or "OPEN").upper()
        if st_f not in ("OPEN", "CLOSED", "ALL"):
            st_f = "OPEN"
        threads = await db.list_support_threads(status_filter=st_f, limit=25, offset=0)
        return 200, "OK", {
            "ok": True,
            "status": st_f,
            "threads": [
                {
                    "user_id": int(t["user_id"]),
                    "full_name": str(t.get("full_name") or t.get("username") or t["user_id"]),
                    "username": str(t.get("username") or ""),
                    "status": str(t.get("status") or "OPEN"),
                    "unread": int(t.get("unread_count") or t.get("unread") or 0),
                    "last_text": str(t.get("last_message") or t.get("last_text") or "")[:120],
                    "updated_at": int(t.get("updated_at") or t.get("last_msg_at") or 0),
                }
                for t in (threads or [])
            ],
        }

    if method == "GET" and path == "/api/shop/admin/support-messages":
        t_uid_raw = (qparams.get("user_id") or ["0"])[0]
        t_uid = _parse_any_uid(t_uid_raw)
        if t_uid is None:
            return 400, "Bad Request", {"ok": False, "error": "invalid_user_id"}
        await db.mark_support_thread_read(t_uid)
        th = await db.get_support_thread(t_uid) or {}
        msgs = await db.get_support_messages(t_uid, limit=25)
        u_info = await db.get_user(t_uid) or {}
        return 200, "OK", {
            "ok": True,
            "user_id": t_uid,
            "full_name": str(u_info.get("full_name") or u_info.get("username") or t_uid),
            "username": str(u_info.get("username") or ""),
            "status": str(th.get("status") or "OPEN"),
            "messages": [
                {
                    "sender": str(m.get("sender") or "USER").upper(),
                    "text": str(m.get("text") or m.get("body") or f"[{m.get('msg_type') or 'MEDIA'}]"),
                    "created_at": int(m.get("created_at") or 0),
                }
                for m in (msgs or [])
            ],
        }

    if method == "POST" and path == "/api/shop/admin/support-reply":
        payload = _parse_json(body_bytes) or {}
        t_uid_raw = payload.get("user_id")
        reply_txt = str(payload.get("text") or "").strip()[:1800]
        t_uid = _parse_any_uid(t_uid_raw)
        if t_uid is None or not reply_txt:
            return 400, "Bad Request", {"ok": False, "error": "invalid_reply"}
        await db.add_support_message(t_uid, "ADMIN", text=reply_txt, msg_type="TEXT", admin_id=uid)
        await db.mark_support_thread_read(t_uid)
        sent = False
        if t_uid > 0 and bot is not None and hasattr(bot, "send_message"):
            try:
                await bot.send_message(
                    chat_id=t_uid,
                    text=f"💬 <b>Support Reply:</b>\n\n{esc(reply_txt)}",
                    parse_mode=ParseMode.HTML,
                )
                sent = True
            except Exception as exc:
                logger.warning("Mini App support reply push failed: %s", exc)
        await _audit("SUPPORT_REPLY", f"uid={t_uid}", f"sent={int(sent)} via=miniapp")
        return 200, "OK", {"ok": True, "sent": sent}

    if method == "POST" and path == "/api/shop/admin/support-status":
        payload = _parse_json(body_bytes) or {}
        t_uid_raw = payload.get("user_id")
        t_uid = _parse_any_uid(t_uid_raw)
        new_st = str(payload.get("status") or "").strip().upper()
        if t_uid is None or new_st not in ("OPEN", "CLOSED"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        await db.set_support_thread_status(t_uid, new_st)
        await _audit("SUPPORT_STATUS", f"uid={t_uid_raw}", f"status={new_st} via=miniapp")
        return 200, "OK", {"ok": True, "status": new_st}

    # 5) WALLET ADJUST & BROADCAST
    if method == "POST" and path == "/api/shop/admin/wallet-adjust":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        t_uid_raw = payload.get("user_id")
        t_uid = _parse_any_uid(t_uid_raw)
        if t_uid is None and "@" in str(t_uid_raw or ""):
            from app.web_auth import resolve_web_uid_by_email
            t_uid = await resolve_web_uid_by_email(db, str(t_uid_raw))
        if t_uid is None:
            return 400, "Bad Request", {"ok": False, "error": "invalid_user_id"}
        try:
            delta = Decimal(str(payload.get("delta_usdt") or "0").strip())
            if not delta.is_finite() or abs(delta) < Decimal("0.01") or abs(delta) > Decimal("10000"):
                raise InvalidOperation()
        except InvalidOperation:
            return 400, "Bad Request", {"ok": False, "error": "invalid_delta_usdt"}
        note = str(payload.get("note") or "Admin adjustment").strip()[:120]
        if not await db.get_user(t_uid):
            return 404, "Not Found", {"ok": False, "error": "user_not_found"}
        try:
            wres = await db.adjust_wallet(t_uid, delta, "ADMIN_ADJ", reference=f"{note} (by {uid})", allow_negative=False)
        except Exception as exc:
            return 400, "Bad Request", {"ok": False, "error": str(exc)[:100] or "wallet_adjust_failed"}
        if not wres:
            return 400, "Bad Request", {"ok": False, "error": "insufficient_balance_or_zero_delta"}
        bal_u = await db.get_wallet_balance_units(t_uid)
        bal_dec = (Decimal(int(bal_u or 0)) / Decimal(10000)).quantize(Decimal("0.01"))
        await _audit("WALLET_ADJUST", f"uid={t_uid}", f"delta={delta:+.2f} new=${bal_dec:.2f} note={note} via=miniapp")
        if t_uid > 0 and bot is not None and hasattr(bot, "send_message"):
            try:
                sign = "+" if delta > 0 else ""
                await bot.send_message(
                    chat_id=t_uid,
                    text=f"👛 <b>Taarifa ya Wallet:</b>\n\nMabadiliko: <b>{sign}${delta:.2f} USDT</b>\nMaelezo: {esc(note)}\nSalio jipya: <b>${bal_dec:.2f} USDT</b>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        return 200, "OK", {"ok": True, "user_id": t_uid, "new_balance_usdt": f"{bal_dec:.2f}"}

    if method == "GET" and path == "/api/shop/admin/broadcast-counts":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        counts = await db.get_broadcast_counts() if hasattr(db, "get_broadcast_counts") else {}
        return 200, "OK", {"ok": True, "counts": counts}

    if method == "POST" and path == "/api/shop/admin/broadcast":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        segment = str(payload.get("segment") or "all").strip().lower()
        if segment not in ("all", "buyers", "sw", "en"):
            return 400, "Bad Request", {"ok": False, "error": "invalid_segment"}
        msg_txt = str(payload.get("text") or "").strip()[:3500]
        photo_url = str(payload.get("photo_url") or "").strip()[:500]
        btn_text = str(payload.get("btn_text") or "").strip()[:60]
        btn_url = str(payload.get("btn_url") or "").strip()[:500]
        if len(msg_txt) < 3:
            return 400, "Bad Request", {"ok": False, "error": "message_too_short"}
        recips = await db.get_broadcast_recipients(segment)
        if not recips:
            return 400, "Bad Request", {"ok": False, "error": "no_recipients"}
        await _audit("BROADCAST_START", segment, f"targets={len(recips)} photo={int(bool(photo_url))} via=miniapp")
        kb_bc = None
        if btn_text and btn_url.startswith(("https://", "http://")):
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            kb_bc = InlineKeyboardMarkup([[InlineKeyboardButton(text=btn_text, url=btn_url)]])

        async def _send_bg() -> None:
            ok_c, fail_c = 0, 0
            use_photo = photo_url.startswith(("https://", "http://")) and hasattr(bot, "send_photo")
            for r_uid in recips:
                if int(r_uid) <= 0:
                    continue
                try:
                    if use_photo:
                        await bot.send_photo(chat_id=int(r_uid), photo=photo_url, caption=esc(msg_txt)[:1000], parse_mode=ParseMode.HTML, reply_markup=kb_bc)
                    else:
                        await bot.send_message(chat_id=int(r_uid), text=esc(msg_txt), parse_mode=ParseMode.HTML, reply_markup=kb_bc)
                    ok_c += 1
                except Exception:
                    fail_c += 1
                await asyncio.sleep(0.05)
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=f"📣 <b>Broadcast ({esc(segment)}) Imekamilika!</b>\n✅ Zilizofika: <b>{ok_c}</b>\n❌ Zilizoshindikana: <b>{fail_c}</b>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

        if bot is not None and hasattr(bot, "send_message"):
            _t_bc = asyncio.create_task(_send_bg())
            _BG_BROADCAST_TASKS.add(_t_bc)
            _t_bc.add_done_callback(_BG_BROADCAST_TASKS.discard)
        return 200, "OK", {"ok": True, "queued": len(recips), "segment": segment}

    # 6) VENDORS MANAGEMENT
    if method == "GET" and path == "/api/shop/admin/vendor-pending":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        p_prods = await db.list_pending_vendor_products(limit=20)
        p_pays = await db.list_vendor_payouts(status="PENDING", limit=20)
        return 200, "OK", {
            "ok": True,
            "pending_products": [
                {
                    "id": int(p["id"]),
                    "name": str(p.get("name_sw") or p.get("name_en") or ""),
                    "price_usdt": str(p.get("price_usdt") or "0.00"),
                    "type": str(p.get("product_type") or "CODE"),
                    "shop_name": str(p.get("shop_name") or p.get("category") or ""),
                }
                for p in (p_prods or [])
            ],
            "pending_payouts": [
                {
                    "id": int(po["id"]),
                    "vendor_id": int(po["vendor_id"]),
                    "shop_name": str(po.get("shop_name") or f"Vendor #{po['vendor_id']}"),
                    "amount_usdt": (
                        f"{(Decimal(int(po['amount_units'])) / Decimal(10000)):.2f}"
                        if "amount_units" in po and po.get("amount_units") is not None
                        else str(po.get("amount_usdt") or "0.00")
                    ),
                    "payout_info": str(po.get("payout_info") or po.get("payout_details") or ""),
                    "created_at": int(po.get("created_at") or 0),
                }
                for po in (p_pays or [])
            ],
        }

    if method == "POST" and path == "/api/shop/admin/vendor-manage":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        vid_raw = payload.get("vendor_id")
        if not str(vid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_vendor_id"}
        vid = int(vid_raw)
        v_obj = await db.get_vendor(vid)
        if not v_obj:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        changes: list[str] = []
        if "commission_pct" in payload:
            raw_comm = payload.get("commission_pct")
            if isinstance(raw_comm, bool):
                return 400, "Bad Request", {"ok": False, "error": "invalid_commission"}
            try:
                pct = int(raw_comm)
            except (TypeError, ValueError):
                return 400, "Bad Request", {"ok": False, "error": "invalid_commission"}
            if pct < 0 or pct > 80:
                return 400, "Bad Request", {"ok": False, "error": "commission_0_80"}
        if "status" in payload:
            st_new = str(payload.get("status") or "").strip().upper()
            if st_new not in ("ACTIVE", "SUSPENDED", "REJECTED"):
                return 400, "Bad Request", {"ok": False, "error": "invalid_status"}
            await db.set_vendor_status(vid, st_new, admin_id=uid)
            changes.append(f"status={st_new}")
            if bot is not None and hasattr(bot, "send_message"):
                try:
                    await bot.send_message(
                        chat_id=int(v_obj["user_id"]),
                        text=f"🏪 <b>Duka lako ({esc(v_obj['shop_name'])})</b> sasa lina hali: <b>{esc(st_new)}</b>.",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        if "commission_pct" in payload:
            await db.set_vendor_commission(vid, int(payload.get("commission_pct")))
            changes.append(f"comm={int(payload.get('commission_pct'))}%")
        if not changes:
            return 400, "Bad Request", {"ok": False, "error": "nothing_to_update"}
        await _audit("VENDOR_MANAGE", f"vendor:{vid}", f"{' '.join(changes)} via=miniapp")
        return 200, "OK", {"ok": True, "changes": changes}

    if method == "POST" and path == "/api/shop/admin/vendor-product-review":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        act = str(payload.get("action") or "").strip().lower()
        if not str(pid_raw or "").isdigit() or act not in ("approve", "reject"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        rev_res = await db.approve_vendor_product(int(pid_raw), approve=(act == "approve"))
        if not rev_res:
            return 409, "Conflict", {"ok": False, "error": "product_not_reviewable"}
        await _audit("VENDOR_PRODUCT_REVIEW", f"pid={pid_raw}", f"action={act} via=miniapp")
        return 200, "OK", {"ok": True, "action": act}

    if method == "POST" and path == "/api/shop/admin/vendor-payout-resolve":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        po_raw = payload.get("payout_id")
        act = str(payload.get("action") or "").strip().lower()
        if not str(po_raw or "").isdigit() or act not in ("approve", "reject"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        res_po = await db.resolve_vendor_payout(int(po_raw), approve=(act == "approve"), admin_id=uid)
        if not res_po:
            return 409, "Conflict", {"ok": False, "error": "already_resolved"}
        await _audit("VENDOR_PAYOUT_RESOLVE", f"po:{po_raw}", f"action={act} via=miniapp")
        return 200, "OK", {"ok": True, "action": act}

    # 7) FULL STORE SETUP & LIMITS
    if method == "GET" and path == "/api/shop/admin/setup":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        return 200, "OK", {
            "ok": True,
            "store_name": str(getattr(settings, "store_name", "") or ""),
            "welcome_message": str(getattr(settings, "welcome_message", "") or ""),
            "support_contact": str(getattr(settings, "support_contact", "") or ""),
            "order_expire_minutes": int(getattr(settings, "order_expire_minutes", 15) or 15),
            "low_stock_threshold": int(getattr(settings, "low_stock_threshold", 5) or 5),
            "selcom_lipa_number": str(getattr(settings, "selcom_lipa_number", "") or ""),
            "tzs_rate": int(rate),
            "turnstile_site_key": (await db.get_setting("cfg:turnstile_site_key", "")).strip(),
            "turnstile_secret_set": bool((await db.get_setting("cfg:turnstile_secret_key", "")).strip()),
        }

    if method == "POST" and path == "/api/shop/admin/setup":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        totp_code = str(payload.get("totp_code") or "").strip()
        changes: list[str] = []

        # Validate ALL fields and verify 2FA BEFORE applying any mutation
        ex_m_new: int | None = None
        if "order_expire_minutes" in payload:
            try:
                ex_m = int(payload.get("order_expire_minutes"))
                if 5 <= ex_m <= 240:
                    ex_m_new = ex_m
            except (TypeError, ValueError):
                return 400, "Bad Request", {"ok": False, "error": "invalid_expiry"}

        ls_t_new: int | None = None
        if "low_stock_threshold" in payload:
            try:
                ls_t = int(payload.get("low_stock_threshold"))
                if 1 <= ls_t <= 100:
                    ls_t_new = ls_t
            except (TypeError, ValueError):
                return 400, "Bad Request", {"ok": False, "error": "invalid_low_stock"}

        sensitive_hit = False
        ln_new: str | None = None
        if "selcom_lipa_number" in payload:
            ln = str(payload.get("selcom_lipa_number") or "").strip()[:32]
            if ln != str(getattr(settings, "selcom_lipa_number", "") or ""):
                sensitive_hit = True
                ln_new = ln
        req_r_new: int | None = None
        if "tzs_rate" in payload:
            cur_r = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
            try:
                req_r = int(payload.get("tzs_rate"))
            except (TypeError, ValueError):
                return 400, "Bad Request", {"ok": False, "error": "invalid_tzs_rate"}
            if req_r < 100 or req_r > 100000:
                return 400, "Bad Request", {"ok": False, "error": "invalid_tzs_rate"}
            if req_r != int(cur_r):
                sensitive_hit = True
                req_r_new = req_r
        if "turnstile_secret_key" in payload:
            tsec_chk = str(payload.get("turnstile_secret_key") or "").strip()
            if tsec_chk:
                sensitive_hit = True

        if sensitive_hit and not await _verify_totp_if_enabled(db, uid, totp_code, settings=settings):
            return 403, "Forbidden", {"ok": False, "error": "tfa_code_required"}

        # Pre-encrypt Turnstile secret BEFORE mutating anything (fail closed on encryption error)
        tsec_to_save: str | None = None
        if "turnstile_secret_key" in payload:
            tsec = str(payload.get("turnstile_secret_key") or "").strip()[:180]
            if tsec.upper() == "CLEAR":
                tsec_to_save = ""
            elif tsec:
                try:
                    from app.config import encrypt_secret
                    tsec_to_save = "ENC:" + encrypt_secret(tsec, settings.redeem_secret)
                except Exception as exc:
                    logger.error("Failed to encrypt turnstile_secret_key: %s", type(exc).__name__)
                    return 500, "Internal Server Error", {"ok": False, "error": "encrypt_failed"}

        if "store_name" in payload:
            sn = str(payload.get("store_name") or "").strip()[:80]
            if len(sn) >= 2:
                await db.set_setting("cfg:store_name", sn)
                settings.store_name = sn
                changes.append("store_name")

        if "welcome_message" in payload:
            wm = str(payload.get("welcome_message") or "").strip()
            wm_val = "" if wm.upper() == "CLEAR" else wm[:1800]
            await db.set_setting("cfg:welcome_message", wm_val)
            settings.welcome_message = wm_val
            changes.append("welcome_message")

        if "support_contact" in payload:
            sc = str(payload.get("support_contact") or "").strip()[:80]
            sc_val = "" if sc.upper() == "CLEAR" else sc
            await db.set_setting("cfg:support_contact", sc_val)
            settings.support_contact = sc_val
            changes.append("support_contact")

        if ex_m_new is not None:
            await db.set_setting("cfg:order_expire_minutes", str(ex_m_new))
            settings.order_expire_minutes = ex_m_new
            changes.append(f"expire={ex_m_new}m")

        if ls_t_new is not None:
            await db.set_setting("cfg:low_stock_threshold", str(ls_t_new))
            settings.low_stock_threshold = ls_t_new
            changes.append(f"low_stock={ls_t_new}")

        if ln_new is not None:
            await db.set_setting("cfg:selcom_lipa_number", ln_new)
            settings.selcom_lipa_number = ln_new
            changes.append("selcom_lipa")

        if req_r_new is not None:
            await db.set_setting("usdt_tzs_rate", str(req_r_new))
            changes.append(f"rate={req_r_new}")

        if "turnstile_site_key" in payload:
            tsk = str(payload.get("turnstile_site_key") or "").strip()[:120]
            tsk_val = "" if tsk.upper() == "CLEAR" else tsk
            await db.set_setting("cfg:turnstile_site_key", tsk_val)
            changes.append("turnstile_site")
        if tsec_to_save is not None:
            await db.set_setting("cfg:turnstile_secret_key", tsec_to_save)
            changes.append("turnstile_secret_cleared" if tsec_to_save == "" else "turnstile_secret")

        if not changes:
            return 200, "OK", {"ok": True, "changes": []}
        await _audit("SETUP_UPDATE", ",".join(changes), "via=miniapp")
        return 200, "OK", {"ok": True, "changes": changes}

    return None
