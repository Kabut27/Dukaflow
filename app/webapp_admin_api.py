"""Admin & Staff endpoints for the Telegram Mini App (`/api/shop/admin/*`).

Security guarantees:
  - Caller MUST already be authenticated via Telegram HMAC-SHA256 `initData`.
  - Every endpoint enforces `settings.is_operator(uid)` server-side (403 otherwise).
  - Owner-only mutations enforce `settings.is_owner(uid)` server-side (403 otherwise).
  - Staff manual approvals enforce no self-approval AND `staff_max_approve_tzs` cap.
  - Sensitive 2FA-protected mutations (`rate`) refuse with `tfa_required_in_bot` when Owner 2FA is active.
  - Every mutation writes an entry to `audit_logs`.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from app.sms_webhook import get_macro_online_status

logger = logging.getLogger(__name__)


def _parse_json(body_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        data = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _owner_has_tfa(db: Any, uid: int) -> bool:
    per = (await db.get_setting(f"cfg:owner_totp_secret:{int(uid)}", "")).strip()
    glb = (await db.get_setting("cfg:owner_totp_secret", "")).strip()
    return bool(per or glb)


async def handle_webapp_admin_api(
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
    verifier: Any,
) -> tuple[int, str, dict[str, Any]]:
    is_owner = bool(settings.is_owner(uid))
    is_op = bool(settings.is_operator(uid))
    if not is_op:
        logger.warning("Mini App admin endpoint %s %s blocked for non-operator %s", method, path, uid)
        return 403, "Forbidden", {"ok": False, "error": "forbidden"}

    role = "OWNER" if is_owner else "STAFF"

    from app.webapp_features import SENSITIVE_ADMIN_PATHS, handle_admin_analytics_api, require_miniapp_tfa
    if method == "POST" and is_owner and path in SENSITIVE_ADMIN_PATHS:
        _p_tfa = _parse_json(body_bytes) or {}
        if not await require_miniapp_tfa(db, uid, str(_p_tfa.get("totp_code") or ""), settings=settings):
            return 403, "Forbidden", {"ok": False, "error": "tfa_unlock_required"}

    an_res = await handle_admin_analytics_api(
        method=method, path=path, qparams=qparams, body_bytes=body_bytes,
        uid=uid, is_owner=is_owner, role=role, bot=bot, db=db, settings=settings,
    )
    if an_res is not None:
        return an_res

    def _audit(action: str, target: str = "", details: str = "") -> Any:
        return db.log_audit(uid, role, action, target, details)

    # ---------------- Overview / Sales / System Health ----------------
    if method == "GET" and path == "/api/shop/admin/overview":
        locked = (await db.get_setting("locked", "0")) == "1"
        auto_backup = (await db.get_setting("auto_backup", "1")) == "1"
        daily_digest = (await db.get_setting("daily_digest", "1")) == "1"
        raw_rate = (await db.get_setting("usdt_tzs_rate", "")).strip()
        try:
            tzs_rate = int(raw_rate) if int(raw_rate) > 0 else int(settings.usdt_to_tzs_rate)
        except ValueError:
            tzs_rate = int(settings.usdt_to_tzs_rate)

        sales_raw = await db.get_sales_report()
        macro = await get_macro_online_status(db)
        unread_sup = await db.count_unread_support_threads()
        active_prods = await db.list_products(include_inactive=False)
        low_stock = [
            {"id": int(p["id"]), "name": str(p.get("name_sw") or p.get("name_en") or ""), "stock": int(p.get("stock_count") or 0)}
            for p in (active_prods or [])
            if str(p.get("product_type") or "ESIM").upper() not in ("MANUAL", "XUI") and int(p.get("stock_count") or 0) < 5
        ][:8]
        ledger = await db.get_ledger_integrity() if hasattr(db, "get_ledger_integrity") else {"ok": True}
        open_selcom = await db.count_open_selcom_items() if hasattr(db, "count_open_selcom_items") else 0

        top_prods = [
            {"name": str(nm), "count": int(cnt)}
            for nm, cnt in (sales_raw.get("top_products") or [])[:5]
        ]
        by_method = {
            str(k): {"count": int(v[0]), "usdt": f"{v[1]:.2f}"}
            for k, v in (sales_raw.get("by_method") or {}).items()
        }
        if not is_owner:
            return 200, "OK", {
                "ok": True,
                "is_owner": False,
                "role": role,
                "locked": locked,
                "unread_support": int(unread_sup),
                "open_selcom": int(open_selcom),
                "macro": {
                    "is_online": bool(macro.get("is_online")),
                    "age_s": int(macro.get("age_s") or 0) if macro.get("age_s") is not None else None,
                },
                "low_stock": low_stock,
                "sales": {},
            }
        return 200, "OK", {
            "ok": True,
            "is_owner": is_owner,
            "role": role,
            "locked": locked,
            "auto_backup": auto_backup,
            "daily_digest": daily_digest,
            "tzs_rate": tzs_rate,
            "tfa_enabled": await _owner_has_tfa(db, uid) if is_owner else False,
            "store_name": str(getattr(settings, "store_name", "") or ""),
            "welcome_message": str(getattr(settings, "welcome_message", "") or ""),
            "cleared_sales_count": int(await db.count_cleared_sales_stats()) if (is_owner and hasattr(db, "count_cleared_sales_stats")) else 0,
            "unread_support": int(unread_sup),
            "open_selcom": int(open_selcom),
            "macro": {
                "is_online": bool(macro.get("is_online")),
                "age_s": int(macro.get("age_s") or 0) if macro.get("age_s") is not None else None,
            },
            "ledger_ok": bool(ledger.get("ok", True)),
            "sales": {
                "today_count": int(sales_raw.get("today_count") or 0),
                "today_usdt": f"{sales_raw.get('today_usdt', 0):.2f}",
                "month_count": int(sales_raw.get("month_count") or 0),
                "month_usdt": f"{sales_raw.get('month_usdt', 0):.2f}",
                "all_count": int(sales_raw.get("all_count") or 0),
                "all_usdt": f"{sales_raw.get('all_usdt', 0):.2f}",
                "tzs_today_count": int(sales_raw.get("tzs_today_count") or 0),
                "tzs_today": int(sales_raw.get("tzs_today") or 0),
                "tzs_month_count": int(sales_raw.get("tzs_month_count") or 0),
                "tzs_month": int(sales_raw.get("tzs_month") or 0),
                "tzs_all": int(sales_raw.get("tzs_all") or 0),
                "awaiting_count": int(sales_raw.get("awaiting_count") or 0),
                "pending_count": int(sales_raw.get("pending_count") or 0),
                "no_stock_count": int(sales_raw.get("no_stock_count") or 0),
                "users_total": int(sales_raw.get("users_total") or 0),
                "avail_stock_total": int(sales_raw.get("avail_stock_total") or 0),
                "redeem_today": int(sales_raw.get("redeem_today") or 0),
                "vendor_sales_count": int(sales_raw.get("vendor_sales_count") or 0),
                "vendor_commission_usdt": f"{sales_raw.get('vendor_commission_usdt', 0):.2f}",
                "by_method": by_method,
                "top_products": top_prods,
            },
            "low_stock": low_stock,
        }

    # ---------------- Queue & Manual Approvals ----------------
    if method == "GET" and path == "/api/shop/admin/queue":
        aw_orders = await db.get_awaiting_approval_orders()
        aw_topups = (await db.get_awaiting_approval_topups()) if is_owner else []
        pend_orders = (await db.get_pending_orders()) if is_owner else []
        no_stock = await db.get_paid_no_stock_orders()
        exp_orders = await db.get_recent_expired_orders(hours=24, limit=12) if (is_owner and hasattr(db, "get_recent_expired_orders")) else []
        return 200, "OK", {
            "ok": True,
            "awaiting_orders": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "user_id": int(o["user_id"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "amount_tzs": int(o.get("expected_amount_tzs") or 0),
                    "sms_preview": str(o.get("customer_sms_text") or "")[:240],
                    "submitted_at": int(o.get("proof_submitted_at") or o.get("created_at") or 0),
                }
                for o in (aw_orders or [])
            ],
            "awaiting_topups": [
                {
                    "id": int(t_row["id"]),
                    "topup_code": str(t_row["topup_code"]),
                    "user_id": int(t_row["user_id"]),
                    "amount_usdt": str(t_row["amount_usdt"]),
                    "amount_tzs": int(t_row.get("expected_amount_tzs") or 0),
                    "sms_preview": str(t_row.get("customer_sms_text") or "")[:240],
                    "submitted_at": int(t_row.get("proof_submitted_at") or t_row.get("created_at") or 0),
                }
                for t_row in (aw_topups or [])
            ],
            "pending_orders": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "user_id": int(o["user_id"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "payment_method": str(o["payment_method"]),
                    "amount": (
                        f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                        if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY")
                        else f"{o['expected_amount']} USDT"
                    ),
                    "created_at": int(o["created_at"]),
                }
                for o in (pend_orders or [])[:15]
            ],
            "no_stock_orders": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "user_id": int(o["user_id"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "created_at": int(o["created_at"]),
                }
                for o in (no_stock or [])[:15]
            ],
            "expired_orders": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "user_id": int(o["user_id"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "payment_method": str(o["payment_method"]),
                    "amount": (
                        f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                        if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY")
                        else f"{o['expected_amount']} USDT"
                    ),
                    "created_at": int(o["created_at"]),
                }
                for o in (exp_orders or [])[:12]
            ],
        }

    if method == "POST" and path == "/api/shop/admin/review":
        payload = _parse_json(body_bytes)
        if not payload:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        kind = str(payload.get("kind") or "").strip().lower()
        action = str(payload.get("action") or "").strip().lower()
        item_id_raw = payload.get("id")
        if kind not in ("order", "topup") or action not in ("approve", "reject") or not str(item_id_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        item_id = int(item_id_raw)

        if kind == "order":
            order = await db.get_order(item_id)
            if not order or order["status"] != "AWAITING_APPROVAL":
                return 404, "Not Found", {"ok": False, "error": "not_awaiting"}
            if action == "approve" and not is_owner:
                if int(order["user_id"]) == uid:
                    return 403, "Forbidden", {"ok": False, "error": "self_approve_forbidden"}
                raw_cap = (await db.get_setting("staff_max_approve_tzs", "")).strip() or os.getenv("STAFF_MAX_APPROVE_TZS", "50000")
                try:
                    staff_cap = max(0, int(raw_cap))
                except ValueError:
                    staff_cap = 50000
                amt_tzs = int(order.get("expected_amount_tzs") or 0)
                if amt_tzs <= 0 or (staff_cap >= 0 and amt_tzs > staff_cap):
                    return 403, "Forbidden", {"ok": False, "error": f"above_staff_limit:{staff_cap}"}
            if action == "approve":
                res = await verifier.approve_manual(bot, item_id, uid, allow_self=is_owner)
                if not res:
                    return 409, "Conflict", {"ok": False, "error": "already_processed"}
                await _audit("SELCOM_APPROVE", res["order"]["order_code"], f"user={res['order']['user_id']} via=miniapp")
                return 200, "OK", {"ok": True, "status": res["order"]["status"], "out_of_stock": bool(res.get("out_of_stock"))}
            rej = await verifier.reject_manual(bot, item_id, uid, reason_code="")
            if not rej:
                return 409, "Conflict", {"ok": False, "error": "already_processed"}
            await _audit("SELCOM_REJECT", rej["order_code"], "via=miniapp")
            return 200, "OK", {"ok": True, "status": "REJECTED"}

        # topup review (strictly Owner-only to match Telegram bot policy)
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        if await _owner_has_tfa(db, uid):
            from app.webapp_features import require_miniapp_tfa as _req_tfa_topup
            if not await _req_tfa_topup(db, uid, str(payload.get("totp_code") or ""), settings=settings):
                return 403, "Forbidden", {"ok": False, "error": "tfa_unlock_required"}
        tp = await db.get_topup(item_id)
        if not tp or tp["status"] != "AWAITING_APPROVAL":
            return 404, "Not Found", {"ok": False, "error": "not_awaiting"}
        if action == "approve" and not is_owner:
            if int(tp["user_id"]) == uid:
                return 403, "Forbidden", {"ok": False, "error": "self_approve_forbidden"}
            raw_cap = (await db.get_setting("staff_max_approve_tzs", "")).strip() or os.getenv("STAFF_MAX_APPROVE_TZS", "50000")
            try:
                staff_cap = max(0, int(raw_cap))
            except ValueError:
                staff_cap = 50000
            if staff_cap > 0 and int(tp.get("expected_amount_tzs") or 0) > staff_cap:
                return 403, "Forbidden", {"ok": False, "error": f"above_staff_limit:{staff_cap}"}
        if action == "approve":
            res_t = await db.approve_manual_topup_atomic(item_id, uid, allow_self=is_owner)
            if not res_t:
                return 409, "Conflict", {"ok": False, "error": "already_processed"}
            await _audit("TOPUP_APPROVE", res_t["topup"]["topup_code"], f"user={res_t['topup']['user_id']} via=miniapp")
            if bot is not None and hasattr(bot, "send_message"):
                try:
                    await bot.send_message(
                        chat_id=int(res_t["topup"]["chat_id"]),
                        text=f"✅ Wallet Top-Up #{res_t['topup']['topup_code']} approved: +${res_t['credited_usdt']:.2f} USDT.",
                    )
                except Exception:
                    pass
            return 200, "OK", {"ok": True, "status": "PAID"}
        rej_t = await db.reject_manual_topup(item_id, uid)
        if not rej_t:
            return 409, "Conflict", {"ok": False, "error": "already_processed"}
        await _audit("TOPUP_REJECT", rej_t["topup_code"], "via=miniapp")
        return 200, "OK", {"ok": True, "status": "REJECTED"}

    # ---------------- Store Products & Toggles ----------------
    if method == "GET" and path == "/api/shop/admin/products":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        prods = await db.list_products(include_inactive=True)
        return 200, "OK", {
            "ok": True,
            "products": [
                {
                    "id": int(p["id"]),
                    "name": str(p.get("name_sw") or p.get("name_en") or ""),
                    "category": str(p.get("category") or "Global"),
                    "type": str(p.get("product_type") or "ESIM").upper(),
                    "price_usdt": str(p.get("price_usdt") or "0.00"),
                    "stock": int(p.get("stock_count") or 0),
                    "unlimited": str(p.get("product_type") or "").upper() in ("MANUAL", "XUI"),
                    "is_active": bool(p.get("is_active")),
                    "local_only": bool(p.get("local_price_only")),
                }
                for p in (prods or [])[:60]
            ],
        }

    if method == "POST" and path == "/api/shop/admin/product-toggle":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes)
        pid_raw = (payload or {}).get("product_id")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        new_st = await db.toggle_product_active(int(pid_raw))
        if new_st is None:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        await _audit("PRODUCT_TOGGLE", f"pid={pid_raw}", f"active={int(bool(new_st))} via=miniapp")
        return 200, "OK", {"ok": True, "product_id": int(pid_raw), "is_active": bool(new_st)}

    if method == "POST" and path == "/api/shop/admin/lock":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        cur_locked = (await db.get_setting("locked", "0")) == "1"
        payload = _parse_json(body_bytes) or {}
        next_locked = (not cur_locked) if "locked" not in payload else bool(payload.get("locked"))
        await db.set_setting("locked", "1" if next_locked else "0")
        await _audit("STORE_LOCK_TOGGLE", f"locked={int(next_locked)}", "via=miniapp")
        return 200, "OK", {"ok": True, "locked": next_locked}

    if method == "POST" and path == "/api/shop/admin/setting-toggle":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        key = str(payload.get("key") or "").strip()
        if key not in ("auto_backup", "daily_digest"):
            return 400, "Bad Request", {"ok": False, "error": "invalid_key"}
        now_on = (await db.get_setting(key, "1")) != "1"
        await db.set_setting(key, "1" if now_on else "0")
        await _audit(f"{key.upper()}_TOGGLE", f"enabled={int(now_on)}", "via=miniapp")
        return 200, "OK", {"ok": True, "key": key, "enabled": now_on}

    if method == "POST" and path == "/api/shop/admin/rate":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        if await _owner_has_tfa(db, uid):
            return 403, "Forbidden", {"ok": False, "error": "tfa_required_in_bot"}
        payload = _parse_json(body_bytes) or {}
        try:
            rate = int(payload.get("rate") or 0)
        except (TypeError, ValueError):
            rate = 0
        if rate < 100 or rate > 100000:
            return 400, "Bad Request", {"ok": False, "error": "invalid_rate"}
        await db.set_setting("usdt_tzs_rate", str(rate))
        await _audit("TZS_RATE_SET", str(rate), "via=miniapp")
        return 200, "OK", {"ok": True, "tzs_rate": rate}

    # ---------------- Search Orders / SSH ----------------
    if method == "GET" and path == "/api/shop/admin/search":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        q = str((qparams.get("q") or [""])[0] or "").strip()[:80]
        if not q:
            return 200, "OK", {"ok": True, "results": []}
        rows = await db.lookup_order_or_ssh(q)
        return 200, "OK", {
            "ok": True,
            "results": [
                {
                    "id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "user_id": int(o["user_id"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "status": str(o["status"]),
                    "payment_method": str(o["payment_method"]),
                    "amount": (
                        f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                        if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY")
                        else f"{o['expected_amount']} USDT"
                    ),
                    "created_at": int(o["created_at"]),
                }
                for o in (rows or [])[:15]
            ],
        }

    # ---------------- Promo & Growth ----------------
    if method == "GET" and path == "/api/shop/admin/promos":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        coupons = await db.list_coupons() if hasattr(db, "list_coupons") else []
        fl = await db.get_flash_sale() if hasattr(db, "get_flash_sale") else None
        btiers = await db.get_bundle_tiers() if hasattr(db, "get_bundle_tiers") else []
        return 200, "OK", {
            "ok": True,
            "flash_sale": fl,
            "bundle_tiers": [{"qty": int(q), "pct": int(pct)} for q, pct in (btiers or [])],
            "coupons": [
                {
                    "id": int(c["id"]),
                    "code": str(c["code"]),
                    "discount_type": str(c.get("discount_type") or "PCT"),
                    "value": str(c.get("value") or "0"),
                    "used_count": int(c.get("used_count") or 0),
                    "max_uses": int(c.get("max_uses") or 0),
                    "active": bool(c.get("active")),
                }
                for c in (coupons or [])[:30]
            ],
        }

    if method == "POST" and path == "/api/shop/admin/coupon-toggle":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        cid_raw = payload.get("coupon_id")
        if not str(cid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_coupon_id"}
        new_st = await db.toggle_coupon(int(cid_raw))
        if new_st is None:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        await _audit("COUPON_TOGGLE", f"cid={cid_raw}", f"active={int(bool(new_st))} via=miniapp")
        return 200, "OK", {"ok": True, "coupon_id": int(cid_raw), "active": bool(new_st)}

    if method == "POST" and path == "/api/shop/admin/flash-off":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        await db.set_flash_sale(None)
        await _audit("FLASH_SALE_OFF", "", "via=miniapp")
        return 200, "OK", {"ok": True}

    # ---------------- Users, Vendors & Bans ----------------
    if method == "GET" and path == "/api/shop/admin/users":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        banned = await db.list_banned_users(limit=30) if hasattr(db, "list_banned_users") else []
        vendors = await db.list_vendors(limit=25) if hasattr(db, "list_vendors") else []
        sup_open = await db.count_support_threads("OPEN") if hasattr(db, "count_support_threads") else 0
        sup_unr = await db.count_unread_support_threads() if hasattr(db, "count_unread_support_threads") else 0
        return 200, "OK", {
            "ok": True,
            "support_open": int(sup_open),
            "support_unread": int(sup_unr),
            "banned": [
                {"user_id": int(b["user_id"]), "full_name": str(b.get("full_name") or ""), "username": str(b.get("username") or ""), "reason": str(b.get("ban_reason") or "")}
                for b in (banned or [])
            ],
            "vendors": [
                {"id": int(v["id"]), "shop_name": str(v.get("shop_name") or ""), "status": str(v.get("status") or ""), "owner_user_id": int(v.get("owner_user_id") or v.get("user_id") or 0)}
                for v in (vendors or [])
            ],
        }

    if method == "POST" and path == "/api/shop/admin/ban":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        target_raw = payload.get("user_id")
        act = str(payload.get("action") or "").strip().lower()
        if not str(target_raw or "").isdigit() or act not in ("ban", "unban"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        target_id = int(target_raw)
        if act == "ban":
            if settings.is_operator(target_id):
                return 400, "Bad Request", {"ok": False, "error": "cannot_ban_operator"}
            reason = str(payload.get("reason") or "Banned via Mini App")[:160]
            await db.ban_user(target_id, reason=reason)
            await _audit("USER_BAN", str(target_id), f"{reason} (via=miniapp)")
        else:
            await db.unban_user(target_id)
            await _audit("USER_UNBAN", str(target_id), "via=miniapp")
        return 200, "OK", {"ok": True, "user_id": target_id, "action": act}

    # ---------------- Audit Log (Owner Only) ----------------
    if method == "GET" and path == "/api/shop/admin/audit":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        logs, total = await db.list_audit_logs(limit=25, offset=0)
        return 200, "OK", {
            "ok": True,
            "total": int(total),
            "logs": [
                {
                    "actor_id": int(r["actor_id"]),
                    "actor_role": str(r.get("actor_role") or ""),
                    "action": str(r.get("action") or ""),
                    "target": str(r.get("target") or ""),
                    "details": str(r.get("details") or "")[:160],
                    "created_at": int(r.get("created_at") or 0),
                }
                for r in (logs or [])
            ],
        }

    # ---------------- Owner Emergency Force Approve (PENDING / AWAITING / EXPIRED) ----------------
    if method == "POST" and path == "/api/shop/admin/force-approve":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        if not str(oid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        if not hasattr(verifier, "force_approve_order"):
            return 501, "Not Implemented", {"ok": False, "error": "force_approve_unavailable"}
        res_fa = await verifier.force_approve_order(bot, int(oid_raw), uid)
        if not res_fa:
            return 409, "Conflict", {"ok": False, "error": "already_processed_or_invalid"}
        ord_done = res_fa["order"]
        await _audit(
            "ORDER_FORCE_APPROVE",
            str(ord_done["order_code"]),
            f"user={ord_done['user_id']} method={ord_done['payment_method']} via=miniapp",
        )
        return 200, "OK", {
            "ok": True,
            "order_code": str(ord_done["order_code"]),
            "status": str(ord_done["status"]),
            "delivered": bool(res_fa.get("delivered")),
            "out_of_stock": bool(res_fa.get("out_of_stock")),
        }

    # ---------------- Owner Clear Sales Data (Wiki 7d / All-Time / Restore) ----------------
    if method == "POST" and path == "/api/shop/admin/clear-sales":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        scope = str(payload.get("scope") or "").strip().lower()
        if scope not in ("week", "all", "restore"):
            return 400, "Bad Request", {"ok": False, "error": "invalid_scope"}
        if not hasattr(db, "clear_sales_stats"):
            return 501, "Not Implemented", {"ok": False, "error": "clear_sales_unavailable"}
        affected = await db.clear_sales_stats(scope)
        await _audit("SALES_STATS_CLEAR", scope, f"rows={affected} via=miniapp")
        return 200, "OK", {"ok": True, "scope": scope, "affected": int(affected)}

    # ---------------- Owner Vendors Shops & Earnings Dashboard ----------------
    if method == "GET" and path == "/api/shop/admin/vendors":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        if not hasattr(db, "get_vendors_earnings_report"):
            return 501, "Not Implemented", {"ok": False, "error": "vendors_report_unavailable"}
        filt = str((qparams.get("status") or ["ALL"])[0] or "ALL").upper()
        if filt not in ("ALL", "ACTIVE", "PENDING", "SUSPENDED"):
            filt = "ALL"
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        rep = await db.get_vendors_earnings_report(default_tzs_rate=rate, status_filter=filt)
        tot = rep["totals"]
        return 200, "OK", {
            "ok": True,
            "filter": filt,
            "totals": {
                "shops_total": int(tot["shops_total"]),
                "shops_active": int(tot["shops_active"]),
                "shops_pending": int(tot["shops_pending"]),
                "shops_suspended": int(tot["shops_suspended"]),
                "sales_count": int(tot["sales_count"]),
                "gross_usdt": f"{tot['gross_usdt']:.2f}",
                "gross_tzs": int(tot["gross_tzs"]),
                "net_usdt": f"{tot['net_usdt']:.2f}",
                "commission_usdt": f"{tot['commission_usdt']:.2f}",
                "balance_usdt": f"{tot['balance_usdt']:.2f}",
                "pending_escrow_usdt": f"{tot['pending_escrow_usdt']:.2f}",
                "paid_out_usdt": f"{tot['paid_out_usdt']:.2f}",
            },
            "vendors": [
                {
                    "id": int(v["id"]),
                    "user_id": int(v["user_id"]),
                    "shop_name": str(v["shop_name"]),
                    "username": str(v.get("username") or ""),
                    "full_name": str(v.get("full_name") or ""),
                    "status": str(v["status"]),
                    "commission_pct": int(v["commission_pct"]),
                    "products_total": int(v["products_total"]),
                    "products_active": int(v["products_active"]),
                    "sales_count": int(v["sales_count"]),
                    "gross_usdt": f"{v['gross_usdt']:.2f}",
                    "gross_tzs": int(v["gross_tzs"]),
                    "net_usdt": f"{v['net_usdt']:.2f}",
                    "commission_usdt": f"{v['commission_usdt']:.2f}",
                    "balance_usdt": f"{v['balance_usdt']:.2f}",
                    "pending_escrow_usdt": f"{v['pending_escrow_usdt']:.2f}",
                    "paid_out_usdt": f"{v['paid_out_usdt']:.2f}",
                    "pending_payout_usdt": f"{v['pending_payout_usdt']:.2f}",
                }
                for v in rep["vendors"]
            ],
        }

    if method == "GET" and path == "/api/shop/admin/vendor-detail":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        vid_raw = (qparams.get("id") or ["0"])[0]
        if not str(vid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_vendor_id"}
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        det = await db.get_vendor_earnings_detail(int(vid_raw), default_tzs_rate=rate)
        if not det:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        v = det["vendor"]
        return 200, "OK", {
            "ok": True,
            "vendor": {
                "id": int(v["id"]),
                "user_id": int(v["user_id"]),
                "shop_name": str(v["shop_name"]),
                "username": str(v.get("username") or ""),
                "full_name": str(v.get("full_name") or ""),
                "status": str(v["status"]),
                "commission_pct": int(v["commission_pct"]),
                "payout_details": str(v.get("payout_details") or ""),
                "products_total": int(v["products_total"]),
                "products_active": int(v["products_active"]),
                "sales_count": int(v["sales_count"]),
                "gross_usdt": f"{v['gross_usdt']:.2f}",
                "gross_tzs": int(v["gross_tzs"]),
                "net_usdt": f"{v['net_usdt']:.2f}",
                "commission_usdt": f"{v['commission_usdt']:.2f}",
                "balance_usdt": f"{v['balance_usdt']:.2f}",
                "pending_escrow_usdt": f"{v['pending_escrow_usdt']:.2f}",
                "paid_out_usdt": f"{v['paid_out_usdt']:.2f}",
                "pending_payout_usdt": f"{v['pending_payout_usdt']:.2f}",
            },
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
                for s in (det.get("recent_sales") or [])[:5]
            ],
        }

    if method == "POST" and path == "/api/shop/admin/vendor-escrow":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        vid_raw = payload.get("vendor_id")
        mode = str(payload.get("mode") or "").strip().lower()
        if not str(vid_raw or "").isdigit() or mode not in ("clear", "release"):
            return 400, "Bad Request", {"ok": False, "error": "bad_request"}
        res_e = await db.resolve_vendor_escrow_offline(int(vid_raw), mode, uid)
        if not res_e or not res_e.get("ok"):
            return 409, "Conflict", {"ok": False, "error": "no_pending_escrow"}
        act_name = "VENDOR_ESCROW_CLEAR_OFFLINE" if mode == "clear" else "VENDOR_ESCROW_RELEASE_MANUAL"
        await _audit(
            act_name,
            f"vendor:{vid_raw}",
            f"shop={res_e['shop_name']} amt=${res_e['amount_usdt']:.2f} orders={res_e['orders_closed']} via=miniapp",
        )
        if bot is not None and hasattr(bot, "send_message"):
            try:
                from telegram.constants import ParseMode
                from app.locales import esc
                if mode == "clear":
                    v_msg = (
                        f"ℹ️ <b>Taarifa ya Escrow — {esc(res_e['shop_name'])}</b>\n\n"
                        f"Admin amesafisha Escrow ya <b>${res_e['amount_usdt']:.2f}</b> "
                        "(imeshughulikiwa/imelipwa offline)."
                    )
                else:
                    v_msg = (
                        f"🔓 <b>Escrow Imeachiliwa — {esc(res_e['shop_name'])}</b>\n\n"
                        f"<b>${res_e['amount_usdt']:.2f}</b> imehamia kwenye salio lako la kawaida "
                        f"(<b>Salio jipya: ${res_e['new_balance_usdt']:.2f}</b>)."
                    )
                await bot.send_message(chat_id=int(res_e["vendor_user_id"]), text=v_msg, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return 200, "OK", {
            "ok": True,
            "mode": mode,
            "amount_usdt": f"{res_e['amount_usdt']:.2f}",
            "new_balance_usdt": f"{res_e['new_balance_usdt']:.2f}",
            "new_pending_usdt": f"{res_e['new_pending_usdt']:.2f}",
            "orders_closed": int(res_e["orders_closed"]),
        }

    # ---------------- Owner Store Name & Welcome Message Hot-Reload ----------------
    if method == "POST" and path == "/api/shop/admin/store-identity":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        updated_fields: list[str] = []
        if "store_name" in payload:
            sn = str(payload.get("store_name") or "").strip()[:80]
            if len(sn) < 2:
                return 400, "Bad Request", {"ok": False, "error": "invalid_store_name"}
            await db.set_setting("cfg:store_name", sn)
            settings.store_name = sn
            updated_fields.append("store_name")
        if "welcome_message" in payload:
            wm_raw = str(payload.get("welcome_message") or "").strip()
            wm_val = "" if wm_raw.upper() == "CLEAR" else wm_raw[:1800]
            await db.set_setting("cfg:welcome_message", wm_val)
            settings.welcome_message = wm_val
            updated_fields.append("welcome_message")
        if not updated_fields:
            return 400, "Bad Request", {"ok": False, "error": "nothing_to_update"}
        await _audit("STORE_IDENTITY_UPDATE", ",".join(updated_fields), "via=miniapp")
        return 200, "OK", {
            "ok": True,
            "store_name": str(getattr(settings, "store_name", "") or ""),
            "welcome_message": str(getattr(settings, "welcome_message", "") or ""),
        }

    from app.webapp_admin_ext import handle_webapp_admin_ext
    ext_res = await handle_webapp_admin_ext(
        method=method,
        path=path,
        qparams=qparams,
        body_bytes=body_bytes,
        uid=uid,
        is_owner=is_owner,
        role=role,
        bot=bot,
        db=db,
        settings=settings,
        verifier=verifier,
    )
    if ext_res is not None:
        return ext_res

    return 404, "Not Found", {"ok": False, "error": "not_found"}
