"""Telegram Mini App (WebApp Storefront) API & static HTML handler.

Served directly by DukaBot's existing local-only asyncio HTTP server (`SmsWebhookServer`),
reverse-proxied over HTTPS via Caddy at `https://<webhook_domain>/app`.

Security:
  - Every `/api/shop/*` endpoint validates Telegram `X-Telegram-Init-Data` with HMAC-SHA256
    using `WebAppData` key derived from `BOT_TOKEN` (fail-closed, 24h auth_date freshness).
  - Order status queries strictly verify ownership (`order.user_id == auth_user_id`).
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
import os
import time
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl

from app.currency_fx import format_local_fx_hint
from app.dalipay import DALIPAY_PROVIDERS, make_external_id, normalize_provider, normalize_tz_phone
from app.pricing import active_flash_pct
from app.redeem import normalize_code as normalize_redeem_code
from app.selcom import compute_tzs_amount

logger = logging.getLogger(__name__)

_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp", "index.html")
_INIT_DATA_MAX_AGE_S = 86400


def verify_telegram_init_data(
    init_data: str | None,
    bot_token: str | None,
    *,
    max_age_s: int = _INIT_DATA_MAX_AGE_S,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """Verify Telegram WebApp initData HMAC-SHA256 signature and return user dict if valid."""
    user, reason = verify_telegram_init_data_detailed(init_data, bot_token, max_age_s=max_age_s, now_ts=now_ts)
    if reason:
        logger.warning("Mini App initData rejected: %s", reason)
    return user


def verify_telegram_init_data_detailed(
    init_data: str | None,
    bot_token: str | None,
    *,
    max_age_s: int = _INIT_DATA_MAX_AGE_S,
    now_ts: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Verify Telegram WebApp initData HMAC-SHA256 and return (user_dict, reject_reason)."""
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw:
        return None, "missing_init_data"
    if not token:
        return None, "missing_bot_token"
    try:
        pairs = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=False))
    except ValueError:
        return None, "parse_error"
    provided_hash = (pairs.pop("hash", "") or "").strip().lower()
    if not provided_hash or len(provided_hash) != 64:
        return None, "missing_or_bad_hash"
    data_check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs.keys()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest().lower()
    if not hmac.compare_digest(calc_hash, provided_hash):
        return None, f"hash_mismatch(keys={','.join(sorted(pairs.keys()))})"

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        return None, "bad_auth_date"
    now = int(now_ts if now_ts is not None else time.time())
    if auth_date <= 0:
        return None, "zero_auth_date"
    if (now - auth_date) > max_age_s:
        return None, f"expired_auth_date(age_s={now - auth_date})"
    if auth_date > now + 300:
        return None, f"future_auth_date(delta_s={auth_date - now})"

    user_raw = pairs.get("user") or ""
    if not user_raw:
        return None, "missing_user"
    try:
        user_obj = json.loads(user_raw)
    except ValueError:
        return None, "bad_user_json"
    if not isinstance(user_obj, dict) or not str(user_obj.get("id", "")).isdigit():
        return None, "bad_user_id"
    uid = int(user_obj["id"])
    if uid <= 0:
        return None, "nonpositive_user_id"
    return {
        "id": uid,
        "username": str(user_obj.get("username") or "").strip(),
        "first_name": str(user_obj.get("first_name") or "").strip(),
        "last_name": str(user_obj.get("last_name") or "").strip(),
        "full_name": " ".join(
            x for x in (str(user_obj.get("first_name") or "").strip(), str(user_obj.get("last_name") or "").strip()) if x
        ).strip()
        or str(user_obj.get("username") or f"User {uid}"),
        "language_code": str(user_obj.get("language_code") or "").strip().lower(),
    }, ""


_HTML_CACHE: dict[str, Any] = {"mtime": -1.0, "raw": b"", "gz": b"", "etag": ""}


def load_webapp_html_cached() -> tuple[bytes, bytes, str]:
    """Return (raw_bytes, gzip_bytes, etag) cached in RAM and auto-refreshed on file change."""
    st_mtime = os.path.getmtime(_HTML_PATH)
    if _HTML_CACHE["mtime"] != st_mtime or not _HTML_CACHE["raw"]:
        with open(_HTML_PATH, "rb") as fh:
            raw = fh.read()
        gz = gzip.compress(raw, compresslevel=6)
        etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
        _HTML_CACHE.update({"mtime": st_mtime, "raw": raw, "gz": gz, "etag": etag})
    return _HTML_CACHE["raw"], _HTML_CACHE["gz"], _HTML_CACHE["etag"]


def load_webapp_html() -> bytes:
    """Read the static Mini App HTML bundle (cached)."""
    return load_webapp_html_cached()[0]


def _get_binance_pay_id(settings: Any) -> str:
    for attr in ("binance_pay_id", "pay_id", "binance_id"):
        v = str(getattr(settings, attr, "") or "").strip()
        if v:
            return v
    return ""


def _get_bep20_address(settings: Any) -> str:
    for attr in ("bep20_address", "usdt_bep20_address", "deposit_address", "bsc_address"):
        v = str(getattr(settings, attr, "") or "").strip()
        if v:
            return v
    return ""


def _serialize_cart(view: dict[str, Any]) -> dict[str, Any]:
    return {
        "items": [
            {
                "product_id": it["product_id"],
                "name": it["name"],
                "quantity": it["quantity"],
                "stock": it["stock"],
                "in_stock": bool(it["in_stock"]),
                "unit_price_usdt": str(it["unit_price_usdt"]),
                "line_total_usdt": f"{it['line_total_usdt']:.2f}",
                "discount_pct": int(it.get("discount_pct") or 0),
            }
            for it in view.get("items") or []
        ],
        "total_qty": int(view.get("total_qty") or 0),
        "subtotal_usdt": f"{view.get('subtotal_usdt', Decimal('0.00')):.2f}",
        "wallet_usdt": f"{view.get('wallet_usdt', Decimal('0.00')):.2f}",
        "can_pay_wallet": bool(view.get("can_pay_wallet")),
        "short_usdt": f"{view.get('short_usdt', Decimal('0.00')):.2f}",
    }


async def handle_webapp_api(
    *,
    method: str,
    path: str,
    qparams: dict[str, list[str]],
    headers: dict[str, str],
    body_bytes: bytes | None,
    bot: Any,
    db: Any,
    settings: Any,
    verifier: Any,
    bg_tasks: set[asyncio.Task] | None = None,
) -> tuple[int, str, dict[str, Any]]:
    """Dispatch `/api/shop/*` JSON API requests. Returns (http_status, reason, json_dict)."""
    if path.startswith("/api/shop/auth/"):
        from app.web_auth import _parse_json as _wa_parse_json, get_client_ip, handle_web_auth_api, normalize_email
        from app.webapp_features import check_rate_limit
        _ip_str = get_client_ip(headers)
        if method == "POST" and path in ("/api/shop/auth/login", "/api/shop/auth/register", "/api/shop/auth/reset-password"):
            _ok_rl, _wt_rl = check_rate_limit(f"auth_ip:{_ip_str}", path, "POST", is_operator=False)
            if not _ok_rl:
                return 429, "Too Many Requests", {"ok": False, "error": f"rate_limited:{_wt_rl}s"}
            _em_p = _wa_parse_json(body_bytes) or {}
            _em_n = normalize_email(_em_p.get("email") or "")
            if _em_n:
                _ok_em, _wt_em = check_rate_limit(f"auth_em:{_em_n}", path, "POST", is_operator=False)
                if not _ok_em:
                    return 429, "Too Many Requests", {"ok": False, "error": f"rate_limited:{_wt_em}s"}
        return await handle_web_auth_api(method=method, path=path, headers=headers, body_bytes=body_bytes, db=db, settings=settings)

    init_data = (headers.get("x-telegram-init-data") or "").strip()
    auth_hdr = (headers.get("authorization") or "").strip()
    if not init_data and auth_hdr.lower().startswith("tma "):
        init_data = auth_hdr[4:].strip()
    auth_user: dict[str, Any] | None = None
    reject_reason = ""
    is_guest = False
    if init_data:
        auth_user, reject_reason = verify_telegram_init_data_detailed(init_data, getattr(settings, "bot_token", ""))
        if auth_user:
            auth_user["auth_kind"] = "telegram"
    elif auth_hdr.lower().startswith("bearer "):
        from app.web_auth import verify_web_session
        auth_user = await verify_web_session(db, auth_hdr[7:].strip())
        if not auth_user:
            reject_reason = "invalid_web_session"
    if not auth_user:
        if method == "GET" and path == "/api/shop/catalog":
            if init_data and reject_reason:
                logger.warning("Mini App GET /api/shop/catalog fell back to guest (%s)", reject_reason)
            is_guest = True
            auth_user = {"id": 0, "username": "", "full_name": "Guest", "language_code": "sw", "auth_kind": "guest"}
        else:
            logger.warning("Mini App %s %s rejected (401): %s", method, path, reject_reason or "missing_auth")
            return 401, "Unauthorized", {"ok": False, "error": reject_reason if reject_reason.startswith(("missing_", "expired_", "future_", "invalid_web")) else "login_required"}

    uid = int(auth_user["id"])
    if uid != 0 and db.is_user_banned_fast(uid):
        return 403, "Forbidden", {"ok": False, "error": "banned"}
    from app.webapp_features import check_rate_limit
    _rl_ok, _rl_wait = check_rate_limit(uid, path, method, is_operator=settings.is_operator(uid))
    if not _rl_ok:
        return 429, "Too Many Requests", {"ok": False, "error": f"rate_limited:{_rl_wait}s"}

    if path in ("/api/shop/support", "/api/shop/support-media", "/api/shop/support-file"):
        from app.web_auth import handle_live_support_api
        sup_res = await handle_live_support_api(
            method=method, path=path, qparams=qparams, body_bytes=body_bytes,
            uid=uid, auth_user=auth_user, bot=bot, db=db, settings=settings,
        )
        if sup_res is not None:
            return sup_res

    if path.startswith("/api/shop/account/"):
        from app.web_auth import handle_account_center_api
        acc_res = await handle_account_center_api(
            method=method, path=path, headers=headers, body_bytes=body_bytes,
            uid=uid, auth_user=auth_user, db=db, settings=settings,
        )
        if acc_res is not None:
            return acc_res

    if path.startswith("/api/shop/vendor/"):
        from app.webapp_vendor_api import handle_webapp_vendor_api
        return await handle_webapp_vendor_api(
            method=method,
            path=path,
            qparams=qparams,
            body_bytes=body_bytes,
            uid=uid,
            auth_user=auth_user,
            bot=bot,
            db=db,
            settings=settings,
        )

    if path.startswith("/api/shop/admin/"):
        if uid <= 0:
            return 403, "Forbidden", {"ok": False, "error": "telegram_only_admin"}
        from app.webapp_admin_api import handle_webapp_admin_api
        return await handle_webapp_admin_api(
            method=method,
            path=path,
            qparams=qparams,
            body_bytes=body_bytes,
            uid=uid,
            auth_user=auth_user,
            bot=bot,
            db=db,
            settings=settings,
            verifier=verifier,
        )

    if method == "GET" and path == "/api/shop/catalog":
        snap = await db.get_webapp_catalog_snapshot(uid, default_tzs_rate=getattr(settings, "usdt_to_tzs_rate", 2700))
        u_rec = snap["user"]
        if u_rec is None and not is_guest:
            u_rec = await db.upsert_user(uid, auth_user["username"], auth_user["full_name"])
        if u_rec is None:
            u_rec = {"lang": "sw", "verified_phone": ""}
        lang = str(u_rec.get("lang") or ("sw" if auth_user["language_code"].startswith("sw") else "en"))
        if lang not in ("sw", "en"):
            lang = "en"
        locked = bool(snap["locked"])
        is_op = settings.is_operator(uid)
        rate = int(snap["rate"])
        tzs_prices = snap["tzs_prices"]
        fx_overrides = snap["fx_overrides"]
        trust_map = snap["trust_map"]
        vendors_map = snap["vendors_map"]
        flash_raw = snap.get("flash_sale")
        bundle_tiers = snap.get("bundle_tiers") or []
        now_ts = int(time.time())
        flash_live = (
            {
                "pct": int(flash_raw["pct"]),
                "title": str(flash_raw.get("title") or "Flash Sale"),
                "scope": str(flash_raw.get("scope") or "ALL"),
                "end_ts": int(flash_raw["end_ts"]),
            }
            if isinstance(flash_raw, dict)
            and flash_raw.get("active")
            and int(flash_raw.get("start_ts") or 0) <= now_ts < int(flash_raw.get("end_ts") or 0)
            else None
        )
        vphone = str(u_rec.get("verified_phone") or "").strip()
        enabled_pm = settings.enabled_payment_methods()
        selcom_lipa = str(getattr(settings, "selcom_lipa_number", "") or "").strip()
        selcom_on = ("SELCOM_LIPA" in enabled_pm) and bool(selcom_lipa)
        bpay_id = _get_binance_pay_id(settings)
        bpay_on = "BINANCE_PAY" in enabled_pm
        bep20_addr = _get_bep20_address(settings)
        bep20_on = "BEP20" in enabled_pm

        items_out: list[dict[str, Any]] = []
        cats_seen: set[str] = set()
        for p in snap["products"]:
            pid = int(p["id"])
            v_id = p.get("vendor_id")
            v_name = ""
            if v_id is not None:
                v_name = vendors_map.get(int(v_id), "")
                if not v_name:
                    continue
            cat = str(p.get("category") or "Global").strip() or "Global"
            cats_seen.add(cat)
            tzs_val = compute_tzs_amount(p["price_usdt"], rate, tzs_prices.get(pid))
            fx_hint = (
                format_local_fx_hint(
                    p["price_usdt"], vphone, tzs_rate=rate, overrides=fx_overrides, exclude_currencies=("TZS",)
                )
                if vphone
                else ""
            )
            t_entry = trust_map.get(pid, (0, 0, 0))
            if len(t_entry) == 3:
                rating_pct, sold_cnt, review_cnt = t_entry
            else:
                rating_pct, sold_cnt = t_entry
                review_cnt = 0
            ptype = str(p.get("product_type") or "ESIM").upper()
            f_pct = active_flash_pct(flash_raw, product_id=pid, category=cat) if flash_live else 0
            try:
                val_days = int(p.get("validity_days") or 0)
            except (TypeError, ValueError):
                val_days = 0
            items_out.append(
                {
                    "id": pid,
                    "name": str(p["name_sw"] if lang == "sw" else p["name_en"]),
                    "desc": str(p["desc_sw"] if lang == "sw" else p["desc_en"])[:500],
                    "category": cat,
                    "type": ptype,
                    "validity_days": val_days,
                    "price_usdt": str(p["price_usdt"]),
                    "price_tzs": int(tzs_val),
                    "local_only": bool(p.get("local_price_only")),
                    "fx_hint": fx_hint,
                    "stock": int(p.get("stock_count") or 0),
                    "unlimited": ptype in ("MANUAL", "XUI"),
                    "vendor_name": v_name,
                    "rating_pct": rating_pct,
                    "review_count": int(review_cnt),
                    "sold_count": sold_cnt,
                    "flash_pct": int(f_pct),
                    "cart_eligible": bool(
                        v_id is None
                        and not p.get("local_price_only")
                        and ptype in ("ESIM", "CODE", "FILE")
                    ),
                }
            )
        cart_view = snap["cart"]
        if lang == "sw":
            for ci in cart_view.get("items") or []:
                match_p = next((x for x in items_out if x["id"] == ci["product_id"]), None)
                if match_p:
                    ci["name"] = match_p["name"]
        from app.web_auth import get_turnstile_keys
        _ts_site, _ts_sec = await get_turnstile_keys(db, settings)
        v_me = (await db.get_vendor_by_user(uid)) if (uid != 0 and hasattr(db, "get_vendor_by_user")) else None
        _tr_prods = await db.list_xui_trial_products() if hasattr(db, "list_xui_trial_products") else []
        _tr_claimed = await db.has_claimed_xui_trial(uid) if (_tr_prods and hasattr(db, "has_claimed_xui_trial")) else True
        _trial_avail = bool(_tr_prods) and not bool(_tr_claimed)
        return 200, "OK", {
            "ok": True,
            "store_name": settings.store_name,
            "welcome_message": str(getattr(settings, "welcome_message", "") or ""),
            "bot_username": str(getattr(bot, "username", "") or "").lstrip("@"),
            "support_contact": str(getattr(settings, "support_contact", "") or ""),
            "binance_pay_enabled": bpay_on,
            "binance_pay_id": bpay_id if bpay_on else "",
            "bep20_enabled": bep20_on,
            "bep20_address": bep20_addr if bep20_on else "",
            "lang": lang,
            "is_guest": bool(is_guest),
            "auth_kind": str(auth_user.get("auth_kind") or "telegram"),
            "user_email": str(auth_user.get("email") or ""),
            "turnstile_enabled": bool(_ts_site and _ts_sec),
            "turnstile_site_key": _ts_site if (_ts_site and _ts_sec) else "",
            "is_operator": bool(is_op and uid > 0),
            "is_owner": bool(settings.is_owner(uid) and uid > 0),
            "trial_available": _trial_avail,
            "is_vendor": bool(v_me),
            "vendor_status": str(v_me.get("status") or "").upper() if v_me else "",
            "vendor_shop_name": str(v_me.get("shop_name") or "") if v_me else "",
            "locked": bool(locked and not is_op),
            "wallet_usdt": f"{cart_view['wallet_usdt']:.2f}",
            "tzs_rate": rate,
            "dalipay_enabled": "DALIPAY" in enabled_pm,
            "selcom_enabled": selcom_on,
            "selcom_lipa_number": selcom_lipa if selcom_on else "",
            "providers": [{"code": c, "label": lbl} for c, lbl in DALIPAY_PROVIDERS],
            "flash_sale": flash_live,
            "bundle_tiers": [{"qty": int(q), "pct": int(pct)} for q, pct in bundle_tiers],
            "categories": sorted(cats_seen),
            "products": items_out,
            "cart": _serialize_cart(cart_view),
        }

    # Read-only lookup on every other endpoint (avoids SQLite WRITE+COMMIT per poll!)
    u_rec = await db.get_user(uid)
    if not u_rec:
        u_rec = await db.upsert_user(uid, auth_user["username"], auth_user["full_name"])
    lang = str(u_rec.get("lang") or ("sw" if auth_user["language_code"].startswith("sw") else "en"))
    if lang not in ("sw", "en"):
        lang = "en"
    locked = (await db.get_setting("locked", "0")) == "1"
    is_op = settings.is_operator(uid)

    if method == "GET" and path == "/api/shop/orders":
        ords = await db.get_user_orders(uid, limit=25)
        enabled_pm = settings.enabled_payment_methods()
        selcom_lipa = str(getattr(settings, "selcom_lipa_number", "") or "").strip()
        bpay_id_o = _get_binance_pay_id(settings)
        bep20_addr_o = _get_bep20_address(settings)
        grace_s = int(getattr(settings, "late_payment_grace_minutes", 0) or 0) * 60
        now_ts = int(time.time())
        sup = str(getattr(settings, "support_contact", "") or "")
        return 200, "OK", {
            "ok": True,
            "orders": [
                {
                    "id": int(o["id"]),
                    "product_id": int(o.get("product_id") or 0),
                    "order_code": str(o["order_code"]),
                    "product_name": str(o["product_name_snapshot"]),
                    "status": str(o["status"]),
                    "payment_method": str(o["payment_method"]),
                    "fulfillment_mode": str(o.get("fulfillment_mode") or "AUTO"),
                    "amount": (
                        f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                        if o["payment_method"] in ("SELCOM_LIPA", "DALIPAY")
                        else f"{o['expected_amount']} USDT"
                    ),
                    "expected_amount": str(o.get("expected_amount") or ""),
                    "amount_tzs": int(o.get("expected_amount_tzs") or 0),
                    "binance_pay_id": bpay_id_o if (o["payment_method"] == "BINANCE_PAY" and o["status"] == "PENDING") else "",
                    "bep20_address": bep20_addr_o if (o["payment_method"] == "BEP20" and o["status"] == "PENDING") else "",
                    "created_at": int(o["created_at"]),
                    "expires_at": int(o.get("expires_at") or 0),
                    "delivered": bool(o.get("delivered_at")),
                    "refunded": bool(o.get("refunded_at")),
                    "auto_renew": bool(o.get("auto_renew")),
                    "can_confirm_escrow": bool(o.get("status") == "PAID" and not o.get("refunded_at") and int(o.get("escrow_released") or 0) == 0 and (str(o.get("fulfillment_mode") or "").upper() == "MANUAL" or bool(o.get("vendor_delivered_at")))),
                    "can_dispute": bool(o.get("status") == "PAID" and not o.get("refunded_at") and int(o.get("escrow_released") or 0) == 0 and (str(o.get("fulfillment_mode") or "").upper() == "MANUAL" or bool(o.get("vendor_delivered_at")))),
                    "lipa_number": (
                        selcom_lipa
                        if (o["payment_method"] == "SELCOM_LIPA" and "SELCOM_LIPA" in enabled_pm and o["status"] == "PENDING")
                        else ""
                    ),
                    "can_paste_sms": bool(
                        o["payment_method"] == "SELCOM_LIPA"
                        and "SELCOM_LIPA" in enabled_pm
                        and (
                            o["status"] == "PENDING"
                            or (o["status"] == "EXPIRED" and grace_s > 0 and now_ts <= int(o.get("expires_at") or 0) + grace_s)
                        )
                    ),
                    "can_hide": bool(
                        o.get("status") in ("EXPIRED", "CANCELLED", "REJECTED")
                        and not o.get("paid_at")
                        and not o.get("tx_uid")
                    ),
                    "support_contact": sup,
                }
                for o in ords
            ],
        }

    if method == "GET" and path == "/api/shop/services":
        from app.product_types import fmt_gb_bytes
        now_ts = int(time.time())
        ords = await db.get_user_orders(uid, limit=30)
        claims = await db.list_user_xui_trial_claims(uid) if hasattr(db, "list_user_xui_trial_claims") else []
        xui_c = getattr(verifier, "xui", None)
        xui_ready = bool(xui_c and getattr(xui_c, "configured", False))

        xui_items: list[dict[str, Any]] = []
        seen_ems: set[str] = set()
        recent_items: list[dict[str, Any]] = []
        for o in (ords or []):
            if o.get("refunded_at"):
                continue
            st_o = str(o.get("status") or "").upper()
            if st_o != "PAID":
                continue
            raw_ems = [e.strip() for e in str(o.get("xui_client_email") or "").split(",") if e.strip()]
            if raw_ems:
                new_ems = [e for e in raw_ems if e.lower() not in seen_ems]
                if new_ems:
                    for e in new_ems:
                        seen_ems.add(e.lower())
                    xui_items.append({"order": o, "emails": new_ems[:2], "is_trial": False})
            elif len(recent_items) < 6:
                recent_items.append({
                    "order_id": int(o["id"]),
                    "order_code": str(o["order_code"]),
                    "product_id": int(o.get("product_id") or 0),
                    "name": str(o["product_name_snapshot"]),
                    "fulfillment_mode": str(o.get("fulfillment_mode") or "AUTO"),
                    "delivered": bool(o.get("delivered_at")),
                    "created_at": int(o["created_at"]),
                    "escrow_released": int(o.get("escrow_released") or 0),
                })
        xui_items = xui_items[:6]

        trial_items: list[dict[str, Any]] = []
        for tr in (claims or []):
            em = str(tr.get("client_email") or "").strip()
            exp_t = int(tr.get("expiry_ts") or 0)
            if (
                tr.get("status") == "CLAIMED"
                and int(tr.get("revoked_at") or 0) == 0
                and em
                and (exp_t == 0 or exp_t > now_ts)
                and em.lower() not in seen_ems
            ):
                seen_ems.add(em.lower())
                trial_items.append({"trial": tr, "email": em})
        trial_items = trial_items[:2]

        all_ems = [e for it in xui_items for e in it["emails"]] + [t["email"] for t in trial_items]
        usage_map: dict[str, dict[str, Any] | None] = {}
        if xui_ready and all_ems:
            sem = asyncio.Semaphore(4)

            async def _fetch_u(em: str) -> tuple[str, dict[str, Any] | None]:
                async with sem:
                    try:
                        res_u = await asyncio.wait_for(asyncio.to_thread(xui_c.get_client_usage, em), timeout=4.0)
                        return em, res_u
                    except Exception:
                        return em, None

            usage_map = dict(await asyncio.gather(*(_fetch_u(e) for e in dict.fromkeys(all_ems))))

        def _fmt_usage(em: str) -> dict[str, Any]:
            u = usage_map.get(em)
            if not u:
                return {"email": em, "online": False}
            used_b = int(u.get("used_bytes") or 0)
            total_b = int(u.get("total_bytes") or 0)
            pct = min(100, int(round((used_b * 100.0) / total_b))) if total_b > 0 else 0
            return {
                "email": em,
                "online": True,
                "enable": bool(u.get("enable", True)),
                "used_label": fmt_gb_bytes(used_b),
                "total_label": fmt_gb_bytes(total_b) if total_b > 0 else "∞",
                "pct_used": pct,
                "expiry_ts": int(u.get("expiry_ts") or 0),
            }

        vpn_out: list[dict[str, Any]] = []
        for it in xui_items:
            o = it["order"]
            vpn_out.append({
                "order_id": int(o["id"]),
                "order_code": str(o["order_code"]),
                "product_id": int(o.get("product_id") or 0),
                "name": str(o["product_name_snapshot"]),
                "is_trial": False,
                "auto_renew": bool(o.get("auto_renew")),
                "clients": [_fmt_usage(em) for em in it["emails"]],
            })
        for tr_it in trial_items:
            tr = tr_it["trial"]
            vpn_out.append({
                "order_id": 0,
                "order_code": "TRIAL",
                "product_id": int(tr.get("product_id") or 0),
                "name": "Free Trial VPN",
                "is_trial": True,
                "auto_renew": False,
                "clients": [_fmt_usage(tr_it["email"])],
            })
        return 200, "OK", {"ok": True, "vpn": vpn_out, "recent": recent_items}

    if method == "GET" and path == "/api/shop/account":
        from decimal import Decimal as _Dec, ROUND_DOWN as _RD
        bal_units = int(u_rec.get("wallet_units") or 0)
        bal_usdt = (_Dec(bal_units) / _Dec(10000)).quantize(_Dec("0.01"), rounding=_RD)
        uname = str(getattr(bot, "username", "") or "").lstrip("@")
        ref_link = f"https://t.me/{uname}?start=ref_{uid}" if uname else ""
        ms_prog = await db.get_referral_milestone_progress(uid) if hasattr(db, "get_referral_milestone_progress") else None
        if isinstance(ms_prog, dict):
            ms_out = {
                "paid_buyers": int(ms_prog.get("paid_buyers") or 0),
                "milestones": [
                    {"count": int(m["count"]), "bonus_usdt": f"{m['bonus_usdt']:.2f}", "claimed": bool(m["claimed"])}
                    for m in ms_prog.get("milestones") or []
                ],
                "next_milestone": (
                    {"count": int(ms_prog["next_milestone"]["count"]), "bonus_usdt": f"{ms_prog['next_milestone']['bonus_usdt']:.2f}"}
                    if ms_prog.get("next_milestone")
                    else None
                ),
            }
        else:
            ms_out = None
        loy_raw = await db.get_user_loyalty_status(uid, default_tzs_rate=settings.usdt_to_tzs_rate) if hasattr(db, "get_user_loyalty_status") else None
        loy_out = (
            {
                "enabled": True,
                "badge": str(loy_raw.get("badge") or "🌱"),
                "tier_name": str(loy_raw.get("tier_name") or "Member"),
                "cashback_pct": int(loy_raw.get("cashback_pct") or 0),
                "spend_usdt": f"{loy_raw['spend_usdt']:.2f}",
                "next_spend": f"{loy_raw['next_spend']:.2f}" if loy_raw.get("next_spend") is not None else "",
                "next_pct": int(loy_raw.get("next_pct") or 0),
            }
            if isinstance(loy_raw, dict) and loy_raw.get("enabled")
            else {"enabled": False}
        )
        enabled_pm = settings.enabled_payment_methods()
        selcom_lipa = str(getattr(settings, "selcom_lipa_number", "") or "").strip()
        selcom_on = ("SELCOM_LIPA" in enabled_pm) and bool(selcom_lipa)
        live_rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        return 200, "OK", {
            "ok": True,
            "user_id": uid,
            "full_name": auth_user["full_name"],
            "lang": lang,
            "is_operator": bool(is_op),
            "is_owner": bool(settings.is_owner(uid)),
            "wallet_usdt": f"{bal_usdt:.2f}",
            "tzs_rate": int(live_rate),
            "bot_username": uname,
            "support_contact": str(getattr(settings, "support_contact", "") or ""),
            "referral_link": ref_link,
            "milestones": ms_out,
            "loyalty": loy_out,
            "selcom_enabled": selcom_on,
            "selcom_lipa_number": selcom_lipa if selcom_on else "",
            "dalipay_enabled": "DALIPAY" in enabled_pm,
            "providers": [{"code": c, "label": lbl} for c, lbl in DALIPAY_PROVIDERS],
            "binance_pay_enabled": ("BINANCE_PAY" in enabled_pm) and bool(str(getattr(settings, "binance_pay_id", "") or "").strip()),
            "binance_pay_id": str(getattr(settings, "binance_pay_id", "") or "").strip() if ("BINANCE_PAY" in enabled_pm) else "",
            "binance_pay_nickname": str(getattr(settings, "binance_pay_nickname", "") or "").strip() if ("BINANCE_PAY" in enabled_pm) else "",
            "bep20_enabled": ("BEP20" in enabled_pm) and bool(str(getattr(settings, "usdt_bep20_address", "") or "").strip()),
            "usdt_bep20_address": str(getattr(settings, "usdt_bep20_address", "") or "").strip() if ("BEP20" in enabled_pm) else "",
        }

    if method == "POST" and path == "/api/shop/lang":
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        new_lang = str((payload or {}).get("lang") or "").strip().lower()
        if new_lang not in ("sw", "en"):
            return 400, "Bad Request", {"ok": False, "error": "invalid_lang"}
        await db.set_user_lang(uid, new_lang)
        return 200, "OK", {"ok": True, "lang": new_lang}

    if method == "POST" and path == "/api/shop/coupon":
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        code_raw = str((payload or {}).get("code") or "").strip()
        pid_raw = (payload or {}).get("product_id")
        if not code_raw or not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_request"}
        prod = await db.get_product(int(pid_raw))
        if not prod or not prod.get("is_active") or prod.get("is_deleted"):
            return 404, "Not Found", {"ok": False, "error": "product_not_found"}
        cp, err = await db.validate_coupon(
            code_raw, prod["price_usdt"], user_id=uid, product_vendor_id=prod.get("vendor_id")
        )
        if not cp:
            return 400, "Bad Request", {"ok": False, "error": err or "invalid"}
        return 200, "OK", {"ok": True, "coupon": cp}

    if method == "POST" and path == "/api/shop/redeem":
        if locked and not is_op:
            return 403, "Forbidden", {"ok": False, "error": "store_locked"}
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        rem_lock = await db.redeem_lock_remaining(uid)
        if rem_lock > 0:
            return 429, "Too Many Requests", {"ok": False, "error": f"locked:{max(1, (rem_lock + 59) // 60)}m"}
        canonical = normalize_redeem_code(str((payload or {}).get("code") or ""))
        res_rdm = None
        if canonical:
            ch = db.redeem.hash_code(canonical)
            peek = await db.peek_redeem_product(ch, user_id=uid)
            if peek and str(peek.get("allowed_country_prefixes") or "").strip():
                from app.country_lock import phone_matches_prefixes
                vp = str(u_rec.get("verified_phone") or "").strip()
                if not vp or not phone_matches_prefixes(vp, peek["allowed_country_prefixes"]):
                    return 403, "Forbidden", {"ok": False, "error": "country_verify_in_bot"}
            res_rdm = await db.redeem_claim(ch, uid, uid, lang=lang)
        if not res_rdm:
            info = await db.redeem_record_failure(uid)
            if info.get("locked_now") and verifier is not None and bot is not None:
                try:
                    await verifier.alert_admins(
                        bot,
                        f"🚨 <b>Mini App redeem brute-force lock</b> (user <code>{uid}</code>)",
                    )
                except Exception:
                    pass
            return 400, "Bad Request", {
                "ok": False,
                "error": "redeem_locked" if info.get("locked_now") else "invalid_redeem_code",
            }
        await db.redeem_clear_failures(uid)

        async def _deliver_rdm() -> None:
            try:
                await verifier.deliver_and_mark(bot, res_rdm["order"], [res_rdm["qr_item"]])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Mini App redeem delivery failed: %s", exc)

        t_r = asyncio.create_task(_deliver_rdm())
        if bg_tasks is not None:
            bg_tasks.add(t_r)
            t_r.add_done_callback(bg_tasks.discard)
        return 200, "OK", {
            "ok": True,
            "order_code": str(res_rdm["order"]["order_code"]),
            "product_name": str(res_rdm["order"]["product_name_snapshot"]),
        }

    if method == "POST" and path == "/api/shop/selcom-sms":
        from app.sms_webhook import (
            try_match_order_with_customer_sms,
            try_match_topup_with_customer_sms,
            validate_customer_selcom_sms,
        )
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        raw_sms = str((payload or {}).get("sms_text") or "").strip()[:1200]
        if not raw_sms:
            return 400, "Bad Request", {"ok": False, "error": "empty_sms"}
        grace_s = int(getattr(settings, "late_payment_grace_minutes", 0) or 0) * 60
        now_ts = int(time.time())
        topup_id_raw = (payload or {}).get("topup_id")
        order_id_raw = (payload or {}).get("order_id")

        if str(topup_id_raw or "").isdigit():
            tp = await db.get_topup(int(topup_id_raw))
            if not tp or int(tp["user_id"]) != uid or tp["payment_method"] != "SELCOM_LIPA":
                return 404, "Not Found", {"ok": False, "error": "not_found"}
            if tp["status"] != "PENDING" and not (
                tp["status"] == "EXPIRED" and grace_s > 0 and now_ts <= int(tp.get("expires_at") or 0) + grace_s
            ):
                return 400, "Bad Request", {"ok": False, "error": "topup_closed"}
            exp_tzs = int(tp.get("expected_amount_tzs") or 0)
            parsed, err, _info = validate_customer_selcom_sms(
                raw_sms, expected_merchant=settings.selcom_lipa_number, expected_amount_tzs=exp_tzs
            )
            if err or not parsed:
                return 400, "Bad Request", {"ok": False, "error": err or "invalid_sms"}
            if await db.is_selcom_trans_id_used(parsed["trans_id"], exclude_topup_id=int(tp["id"])):
                return 400, "Bad Request", {"ok": False, "error": "duplicate_trans_id"}
            matched = await try_match_topup_with_customer_sms(bot, db, settings, tp, raw_sms)
            if matched:
                return 200, "OK", {"ok": True, "status": "matched", "trans_id": parsed["trans_id"]}
            if hasattr(db, "save_pending_topup_customer_sms"):
                await db.save_pending_topup_customer_sms(
                    int(tp["id"]), uid, raw_sms, grace_minutes=int(getattr(settings, "late_payment_grace_minutes", 0) or 0)
                )
            return 200, "OK", {"ok": True, "status": "waiting_system", "trans_id": parsed["trans_id"]}

        if not str(order_id_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        order = await db.get_order(int(order_id_raw))
        if not order or int(order["user_id"]) != uid or order["payment_method"] != "SELCOM_LIPA":
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        if order["status"] != "PENDING" and not (
            order["status"] == "EXPIRED" and grace_s > 0 and now_ts <= int(order.get("expires_at") or 0) + grace_s
        ):
            return 400, "Bad Request", {"ok": False, "error": "order_closed"}
        exp_tzs = int(order.get("expected_amount_tzs") or 0)
        parsed, err, _info = validate_customer_selcom_sms(
            raw_sms, expected_merchant=settings.selcom_lipa_number, expected_amount_tzs=exp_tzs
        )
        if err or not parsed:
            return 400, "Bad Request", {"ok": False, "error": err or "invalid_sms"}
        if await db.is_selcom_trans_id_used(parsed["trans_id"], exclude_order_id=int(order["id"])):
            return 400, "Bad Request", {"ok": False, "error": "duplicate_trans_id"}
        matched = await try_match_order_with_customer_sms(bot, db, settings, verifier, order, raw_sms)
        if matched:
            return 200, "OK", {"ok": True, "status": "matched", "trans_id": parsed["trans_id"]}
        await db.save_pending_order_customer_sms(
            int(order["id"]), uid, raw_sms, grace_minutes=int(getattr(settings, "late_payment_grace_minutes", 0) or 0)
        )
        return 200, "OK", {"ok": True, "status": "waiting_system", "trans_id": parsed["trans_id"]}

    if method == "POST" and path == "/api/shop/topup":
        if locked and not is_op:
            return 403, "Forbidden", {"ok": False, "error": "store_locked"}
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        mode_t = str((payload or {}).get("mode") or "").strip().lower()
        amt_raw = str((payload or {}).get("amount_usdt") or "").strip()
        try:
            amt_dec = Decimal(amt_raw)
        except Exception:
            return 400, "Bad Request", {"ok": False, "error": "invalid_amount"}
        enabled_pm = settings.enabled_payment_methods()
        if mode_t == "selcom":
            selcom_lipa = str(getattr(settings, "selcom_lipa_number", "") or "").strip()
            if "SELCOM_LIPA" not in enabled_pm or not selcom_lipa:
                return 400, "Bad Request", {"ok": False, "error": "selcom_disabled"}
            try:
                tp = await db.create_wallet_topup(
                    user_id=uid,
                    chat_id=uid,
                    amount_usdt=amt_dec,
                    payment_method="SELCOM_LIPA",
                    expire_minutes=settings.selcom_order_expire_minutes,
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "topup_failed"}
            return 200, "OK", {
                "ok": True,
                "mode": "selcom",
                "topup_id": int(tp["id"]),
                "topup_code": str(tp["topup_code"]),
                "amount_tzs": int(tp["expected_amount_tzs"]),
                "lipa_number": selcom_lipa,
                "expires_at": int(tp["expires_at"]),
            }
        if mode_t == "dalipay":
            if "DALIPAY" not in enabled_pm:
                return 400, "Bad Request", {"ok": False, "error": "dalipay_disabled"}
            dp_client = getattr(verifier, "dalipay", None)
            if dp_client is None or not getattr(dp_client, "is_configured", False):
                return 400, "Bad Request", {"ok": False, "error": "dalipay_unconfigured"}
            phone = normalize_tz_phone((payload or {}).get("phone"))
            provider = normalize_provider((payload or {}).get("provider"))
            if not phone or not provider:
                return 400, "Bad Request", {"ok": False, "error": "invalid_phone_or_provider"}
            try:
                tp = await db.create_wallet_topup(
                    user_id=uid,
                    chat_id=uid,
                    amount_usdt=amt_dec,
                    payment_method="DALIPAY",
                    expire_minutes=settings.selcom_order_expire_minutes,
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "topup_failed"}
            ext_id = make_external_id("TOP", tp["topup_code"], attempt=0)
            push = await dp_client.ainitiate_collection(
                account_number=phone,
                amount_tzs=int(tp["expected_amount_tzs"]),
                provider=provider,
                external_id=ext_id,
                customer_name=auth_user["full_name"],
            )
            if not push.get("ok"):
                return 502, "Bad Gateway", {"ok": False, "error": push.get("error", "push_failed")}
            await db.record_dalipay_topup_push(
                int(tp["id"]),
                uuid=str(push["uuid"]),
                reference=str(push.get("reference") or ""),
                external_id=str(push.get("external_id") or ext_id),
                provider=provider,
                phone=phone,
                status=str(push.get("status") or "processing"),
            )
            return 200, "OK", {
                "ok": True,
                "mode": "dalipay",
                "topup_id": int(tp["id"]),
                "topup_code": str(tp["topup_code"]),
                "amount_tzs": int(tp["expected_amount_tzs"]),
            }
        if mode_t == "binance_pay":
            bp_id = str(getattr(settings, "binance_pay_id", "") or "").strip()
            if "BINANCE_PAY" not in enabled_pm or not bp_id:
                return 400, "Bad Request", {"ok": False, "error": "binance_pay_disabled"}
            try:
                tp = await db.create_wallet_topup(
                    user_id=uid,
                    chat_id=uid,
                    amount_usdt=amt_dec,
                    payment_method="BINANCE_PAY",
                    expire_minutes=int(getattr(settings, "order_expire_minutes", 30) or 30),
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "topup_failed"}
            exp_u = str(tp.get("expected_amount_usdt") or tp.get("amount_usdt") or "").strip()
            if not exp_u and tp.get("expected_amount_units") is not None:
                exp_u = f"{(Decimal(int(tp['expected_amount_units'])) / Decimal(10000)):.2f}"
            if not exp_u:
                exp_u = f"{amt_dec:.2f}"
            return 200, "OK", {
                "ok": True,
                "mode": "binance_pay",
                "topup_id": int(tp["id"]),
                "topup_code": str(tp["topup_code"]),
                "amount_usdt": exp_u,
                "binance_pay_id": bp_id,
                "binance_pay_nickname": str(getattr(settings, "binance_pay_nickname", "") or "").strip(),
                "expires_at": int(tp.get("expires_at") or 0),
            }
        if mode_t == "bep20":
            bep_addr = str(getattr(settings, "usdt_bep20_address", "") or "").strip()
            if "BEP20" not in enabled_pm or not bep_addr:
                return 400, "Bad Request", {"ok": False, "error": "bep20_disabled"}
            try:
                tp = await db.create_wallet_topup(
                    user_id=uid,
                    chat_id=uid,
                    amount_usdt=amt_dec,
                    payment_method="BEP20",
                    expire_minutes=int(getattr(settings, "order_expire_minutes", 30) or 30),
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "topup_failed"}
            exp_u = str(tp.get("expected_amount_usdt") or tp.get("amount_usdt") or "").strip()
            if not exp_u and tp.get("expected_amount_units") is not None:
                exp_u = f"{(Decimal(int(tp['expected_amount_units'])) / Decimal(10000)):.2f}"
            if not exp_u:
                exp_u = f"{amt_dec:.2f}"
            return 200, "OK", {
                "ok": True,
                "mode": "bep20",
                "topup_id": int(tp["id"]),
                "topup_code": str(tp["topup_code"]),
                "amount_usdt": exp_u,
                "usdt_bep20_address": bep_addr,
                "expires_at": int(tp.get("expires_at") or 0),
            }
        return 400, "Bad Request", {"ok": False, "error": "unsupported_mode"}

    if method == "POST" and path == "/api/shop/topup-submit-tx":
        import inspect as _insp
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        tid_raw = (payload or {}).get("topup_id")
        tx_clean = str((payload or {}).get("tx_id") or "").strip()
        if not str(tid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_topup_id"}
        if len(tx_clean) < 6 or len(tx_clean) > 128 or any(ch.isspace() for ch in tx_clean):
            return 400, "Bad Request", {"ok": False, "error": "TxID / TxHash si sahihi (hakikisha haina nafasi)."}
        tp = await db.get_topup(int(tid_raw))
        if not tp or int(tp["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        pm_t = str(tp.get("payment_method") or "").upper()
        if pm_t not in ("BINANCE_PAY", "BEP20"):
            return 400, "Bad Request", {"ok": False, "error": "not_crypto_topup"}
        if str(tp.get("status") or "").upper() != "PENDING":
            return 400, "Bad Request", {"ok": False, "error": "topup_closed"}
        if pm_t == "BEP20" and len(tx_clean) < 16:
            return 400, "Bad Request", {"ok": False, "error": "Weka TxHash halali ya BEP20 (angalau herufi 16)."}
        if hasattr(db, "submit_tx_to_topup"):
            db_key = f"pay:{tx_clean}" if pm_t == "BINANCE_PAY" else tx_clean
            try:
                _res_sub = await db.submit_tx_to_topup(int(tp["id"]), uid, db_key)
            except Exception as exc:  # noqa: BLE001
                logger.warning("submit_tx_to_topup error topup=%s: %s", tp["id"], type(exc).__name__)
                return 400, "Bad Request", {"ok": False, "error": "submit_failed"}
            if _res_sub == "duplicate":
                return 409, "Conflict", {"ok": False, "error": "tx_already_used"}
            if _res_sub == "closed":
                return 400, "Bad Request", {"ok": False, "error": "topup_closed_or_invalid_tx"}
            if _res_sub not in ("ok", "same"):
                return 400, "Bad Request", {"ok": False, "error": "submit_failed"}
        else:
            def _set_tx():
                db_key = f"pay:{tx_clean}" if pm_t == "BINANCE_PAY" else tx_clean
                db._conn.execute("UPDATE wallet_topups SET submitted_tx_id = ? WHERE id = ? AND user_id = ?", (db_key, int(tp["id"]), uid))
                db._conn.commit()
            await db._run_db(_set_tx) if hasattr(db, "_run_db") else _set_tx()
        return 200, "OK", {"ok": True, "submitted": True, "topup_id": int(tp["id"]), "tx_id": tx_clean}

    if method == "GET" and path == "/api/shop/order-items":
        import base64 as _b64
        from app.web_auth import get_web_deliveries
        oid_raw = (qparams.get("id") or ["0"])[0]
        if not str(oid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        order = await db.get_order(int(oid_raw))
        if not order or int(order["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        if str(order.get("status") or "").upper() != "PAID":
            return 200, "OK", {"ok": True, "items": [], "delivery_note": ""}
        oid_i = int(order["id"])
        out_items: list[dict[str, str]] = []
        seen_txt: set[str] = set()
        has_media = False
        for wd in await get_web_deliveries(db, oid_i):
            k_w = str(wd.get("kind") or "TEXT").upper()
            ct_w = str(wd.get("content_text") or "").strip()
            fb_w = str(wd.get("file_b64") or "")
            if fb_w:
                has_media = True
            if ct_w:
                seen_txt.add(ct_w)
            out_items.append({
                "kind": k_w,
                "label": str(wd.get("label") or "Item"),
                "content": ct_w,
                "file_name": str(wd.get("file_name") or ""),
                "mime_type": str(wd.get("mime_type") or ""),
                "file_b64": fb_w,
            })
        if int(order.get("is_gift") or 0) == 1 and hasattr(db, "get_gift_order_items"):
            for gi in (await db.get_gift_order_items(oid_i) or []):
                pc = str(gi.get("plain_code") or "").strip()
                if pc and not any(pc in s for s in seen_txt):
                    seen_txt.add(pc)
                    out_items.append({"kind": "TEXT", "label": "Gift Redeem Code", "content": pc})
        raw_items = await db.get_order_qr_items(oid_i) if hasattr(db, "get_order_qr_items") else []
        for it in (raw_items or []):
            txt = str(it.get("qr_text") or it.get("caption") or "").strip()
            fid = str(it.get("file_id") or "").strip()
            fname = str(it.get("file_name") or "").strip()
            if fid and not has_media and bot is not None and hasattr(bot, "get_file"):
                try:
                    f_obj = await bot.get_file(fid)
                    raw_b = bytes(await f_obj.download_as_bytearray())
                    if raw_b and len(raw_b) <= 2_500_000:
                        is_img = raw_b[:3] == b"\xff\xd8\xff" or raw_b[:8] == b"\x89PNG\r\n\x1a\n"
                        mime = "image/jpeg" if raw_b[:3] == b"\xff\xd8\xff" else ("image/png" if is_img else "application/octet-stream")
                        out_items.append({
                            "kind": "IMAGE" if is_img else "FILE",
                            "label": fname or ("QR Image" if is_img else "File"),
                            "content": txt,
                            "file_name": fname or ("qr.jpg" if mime == "image/jpeg" else ("qr.png" if is_img else "item.bin")),
                            "mime_type": mime,
                            "file_b64": _b64.b64encode(raw_b).decode("ascii"),
                        })
                        if txt:
                            seen_txt.add(txt)
                        continue
                except Exception:
                    pass
            if txt and not any(txt in s for s in seen_txt):
                seen_txt.add(txt)
                out_items.append({"kind": "TEXT", "label": fname or "Item", "content": txt})
        for k_x, lbl_x in (("xui_uri", "VPN Connection URI"), ("xui_client_email", "VPN Account")):
            xv = str(order.get(k_x) or "").strip()
            if xv and not any(xv in s for s in seen_txt):
                seen_txt.add(xv)
                out_items.append({"kind": "TEXT", "label": lbl_x, "content": xv})
        d_note = str(order.get("vendor_delivery_note") or "").strip()
        if not d_note and order.get("product_id") and hasattr(db, "get_product_delivery_info"):
            dinfo = await db.get_product_delivery_info(int(order["product_id"]))
            if isinstance(dinfo, tuple) and len(dinfo) >= 2:
                d_note = str(dinfo[1] or "").strip()
            elif isinstance(dinfo, dict):
                d_note = str(dinfo.get("delivery_note") or "").strip()
        return 200, "OK", {"ok": True, "items": out_items, "delivery_note": d_note}

    if method == "GET" and path == "/api/shop/order-status":
        oid_raw = (qparams.get("id") or ["0"])[0]
        if not str(oid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        order = await db.get_order(int(oid_raw))
        if not order or int(order["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        return 200, "OK", {
            "ok": True,
            "order_id": int(order["id"]),
            "order_code": str(order["order_code"]),
            "status": str(order["status"]),
            "dalipay_status": str(order.get("dalipay_status") or ""),
            "delivered": bool(order.get("delivered_at")),
        }

    if method == "GET" and path == "/api/shop/topup-status":
        tid_raw = (qparams.get("id") or ["0"])[0]
        if not str(tid_raw).isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_topup_id"}
        tp = await db.get_topup(int(tid_raw))
        if not tp or int(tp["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        return 200, "OK", {
            "ok": True,
            "topup_id": int(tp["id"]),
            "topup_code": str(tp["topup_code"]),
            "status": str(tp["status"]),
            "dalipay_status": str(tp.get("dalipay_status") or ""),
        }

    if method == "POST" and path == "/api/shop/order-cancel":
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        oid_raw = (payload or {}).get("order_id")
        tid_raw = (payload or {}).get("topup_id")
        if str(tid_raw or "").isdigit():
            ok_c = await db.cancel_topup(int(tid_raw), uid)
            if not ok_c:
                return 400, "Bad Request", {"ok": False, "error": "cannot_cancel"}
            return 200, "OK", {"ok": True, "cancelled": True}
        if not str(oid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        ok_c = await db.cancel_order(int(oid_raw), uid)
        if not ok_c:
            return 400, "Bad Request", {"ok": False, "error": "cannot_cancel"}
        return 200, "OK", {"ok": True, "cancelled": True}

    if method == "POST" and path == "/api/shop/orders/cleanup":
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        if not isinstance(payload, dict):
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        act = str(payload.get("action") or "").strip().lower()
        if act == "clear_dead":
            removed = await db.clear_user_unsuccessful_orders(uid)
            return 200, "OK", {"ok": True, "removed": int(removed)}
        if act == "hide" and str(payload.get("order_id", "")).isdigit():
            ok_h = await db.hide_user_order(int(payload["order_id"]), uid)
            if not ok_h:
                return 400, "Bad Request", {"ok": False, "error": "cannot_hide"}
            return 200, "OK", {"ok": True, "removed": 1}
        return 400, "Bad Request", {"ok": False, "error": "bad_action"}

    if method == "POST" and path in ("/api/shop/cart", "/api/shop/checkout"):
        if locked and not is_op:
            return 403, "Forbidden", {"ok": False, "error": "store_locked"}
        try:
            payload = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
        except ValueError:
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}
        if not isinstance(payload, dict):
            return 400, "Bad Request", {"ok": False, "error": "invalid_json"}

        if path == "/api/shop/cart":
            act = str(payload.get("action") or "").strip().lower()
            pid_raw = payload.get("product_id")
            if act == "clear":
                await db.clear_cart(uid)
            elif act == "add" and str(pid_raw).isdigit():
                q = max(1, min(10, int(payload.get("qty") or 1)))
                res = await db.add_to_cart(uid, int(pid_raw), qty=q)
                if not res.get("ok"):
                    return 400, "Bad Request", {"ok": False, "error": res.get("error", "cart_error")}
            elif act == "rm" and str(pid_raw).isdigit():
                await db.remove_from_cart(uid, int(pid_raw))
            elif act in ("inc", "dec") and str(pid_raw).isdigit():
                pid_i = int(pid_raw)
                v_cur = await db.get_cart_view(uid, lang=lang)
                cur_q = next((int(i["quantity"]) for i in v_cur["items"] if i["product_id"] == pid_i), 0)
                await db.set_cart_qty(uid, pid_i, cur_q + (1 if act == "inc" else -1))
            elif act == "set" and str(pid_raw).isdigit():
                await db.set_cart_qty(uid, int(pid_raw), int(payload.get("qty") or 0))
            else:
                return 400, "Bad Request", {"ok": False, "error": "bad_action"}
            return 200, "OK", {"ok": True, "cart": _serialize_cart(await db.get_cart_view(uid, lang=lang))}

        # ---- /api/shop/checkout ----
        mode = str(payload.get("mode") or "").strip().lower()

        def _spawn_delivery(ord_obj: dict[str, Any], qr_items: list[dict[str, Any]]) -> None:
            async def _run():
                try:
                    await verifier.deliver_and_mark(bot, ord_obj, qr_items)
                    await verifier._reward_referrer(bot, ord_obj)
                    await verifier._credit_vendor(bot, ord_obj)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Mini App delivery failed for #%s: %s", ord_obj.get("order_code"), exc)
            t = asyncio.create_task(_run())
            if bg_tasks is not None:
                bg_tasks.add(t)
                t.add_done_callback(bg_tasks.discard)

        if mode == "wallet_cart":
            res = await db.cart_checkout_wallet_atomic(uid, uid, lang=lang)
            if not res.get("ok"):
                return 400, "Bad Request", {"ok": False, "error": res.get("error", "checkout_failed")}
            for entry in res["orders"]:
                _spawn_delivery(entry["order"], entry["qr_items"])
            return 200, "OK", {
                "ok": True,
                "mode": "wallet_cart",
                "order_codes": [e["order"]["order_code"] for e in res["orders"]],
                "total_usdt": f"{res['total_usdt']:.2f}",
                "new_balance_usdt": f"{res['new_balance_usdt']:.2f}",
            }

        coupon_code = str(payload.get("coupon_code") or "").strip().upper() or None
        is_gift = bool(payload.get("is_gift"))
        renew_tid_raw = payload.get("renew_target_order_id")
        renew_tid: int | None = None
        if renew_tid_raw not in (None, "", 0, "0"):
            if not (str(renew_tid_raw).isascii() and str(renew_tid_raw).isdigit() and int(renew_tid_raw) > 0):
                return 400, "Bad Request", {"ok": False, "error": "invalid_renew_target"}
            ro = await db.get_order(int(renew_tid_raw))
            req_pid_chk = payload.get("product_id")
            if (
                not ro
                or int(ro["user_id"]) != uid
                or str(ro.get("status") or "").upper() != "PAID"
                or ro.get("refunded_at")
                or not str(ro.get("xui_client_uuid") or "").strip()
                or (str(req_pid_chk or "").isascii() and str(req_pid_chk or "").isdigit() and int(ro["product_id"]) != int(req_pid_chk))
            ):
                return 400, "Bad Request", {"ok": False, "error": "invalid_renew_target"}
            renew_tid = int(renew_tid_raw)

        async def _country_block(pid_i: int) -> bool:
            prod_c = await db.get_product(pid_i)
            if not prod_c:
                return False
            pref = str(prod_c.get("allowed_country_prefixes") or "").strip()
            if not pref:
                return False
            from app.country_lock import phone_matches_prefixes
            vp = str(u_rec.get("verified_phone") or "").strip()
            return (not vp) or (not phone_matches_prefixes(vp, pref))

        if mode == "wallet_single":
            pid_raw = payload.get("product_id")
            if not str(pid_raw).isdigit():
                return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
            if await _country_block(int(pid_raw)):
                return 403, "Forbidden", {"ok": False, "error": "country_verify_in_bot"}
            qty = max(1, min(10, int(payload.get("qty") or 1)))
            res = await db.purchase_with_wallet_atomic(
                uid, uid, int(pid_raw), lang=lang, coupon_code=coupon_code, quantity=qty, is_gift=is_gift, renew_target_order_id=renew_tid
            )
            if not res.get("ok"):
                return 400, "Bad Request", {"ok": False, "error": res.get("error", "checkout_failed")}
            _spawn_delivery(res["order"], res.get("qr_items") or [])
            return 200, "OK", {
                "ok": True,
                "mode": "wallet_single",
                "order_id": int(res["order"]["id"]),
                "order_code": str(res["order"]["order_code"]),
                "new_balance_usdt": f"{res['new_balance_usdt']:.2f}",
            }

        if mode == "selcom_single":
            selcom_lipa = str(getattr(settings, "selcom_lipa_number", "") or "").strip()
            if "SELCOM_LIPA" not in settings.enabled_payment_methods() or not selcom_lipa:
                return 400, "Bad Request", {"ok": False, "error": "selcom_disabled"}
            pid_raw = payload.get("product_id")
            if not str(pid_raw).isdigit():
                return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
            if await _country_block(int(pid_raw)):
                return 403, "Forbidden", {"ok": False, "error": "country_verify_in_bot"}
            qty = max(1, min(10, int(payload.get("qty") or 1)))
            try:
                order = await db.create_order(
                    user_id=uid,
                    chat_id=uid,
                    product_id=int(pid_raw),
                    payment_method="SELCOM_LIPA",
                    expire_minutes=settings.selcom_order_expire_minutes,
                    lang=lang,
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                    coupon_code=coupon_code,
                    quantity=qty,
                    is_gift=is_gift,
                    renew_target_order_id=renew_tid,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "order_create_failed"}
            if not order:
                return 400, "Bad Request", {"ok": False, "error": "out_of_stock"}
            return 200, "OK", {
                "ok": True,
                "mode": "selcom_single",
                "order_id": int(order["id"]),
                "order_code": str(order["order_code"]),
                "amount_tzs": int(order["expected_amount_tzs"]),
                "lipa_number": selcom_lipa,
                "expires_at": int(order["expires_at"]),
            }

        if mode == "dalipay_single":
            if "DALIPAY" not in settings.enabled_payment_methods():
                return 400, "Bad Request", {"ok": False, "error": "dalipay_disabled"}
            dp_client = getattr(verifier, "dalipay", None)
            if dp_client is None or not getattr(dp_client, "is_configured", False):
                return 400, "Bad Request", {"ok": False, "error": "dalipay_unconfigured"}
            pid_raw = payload.get("product_id")
            if not str(pid_raw).isdigit():
                return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
            if await _country_block(int(pid_raw)):
                return 403, "Forbidden", {"ok": False, "error": "country_verify_in_bot"}
            phone = normalize_tz_phone(payload.get("phone"))
            provider = normalize_provider(payload.get("provider"))
            if not phone:
                return 400, "Bad Request", {"ok": False, "error": "invalid_phone"}
            if not provider:
                return 400, "Bad Request", {"ok": False, "error": "invalid_provider"}
            qty = max(1, min(10, int(payload.get("qty") or 1)))
            try:
                order = await db.create_order(
                    user_id=uid,
                    chat_id=uid,
                    product_id=int(pid_raw),
                    payment_method="DALIPAY",
                    expire_minutes=settings.selcom_order_expire_minutes,
                    lang=lang,
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                    coupon_code=coupon_code,
                    quantity=qty,
                    is_gift=is_gift,
                    renew_target_order_id=renew_tid,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "order_create_failed"}
            if not order:
                return 400, "Bad Request", {"ok": False, "error": "out_of_stock"}
            ext_id = make_external_id("ORD", order["order_code"], attempt=0)
            push = await dp_client.ainitiate_collection(
                account_number=phone,
                amount_tzs=int(order["expected_amount_tzs"]),
                provider=provider,
                external_id=ext_id,
                customer_name=auth_user["full_name"],
            )
            if not push.get("ok"):
                return 502, "Bad Gateway", {
                    "ok": False,
                    "error": push.get("error", "push_failed"),
                    "order_id": int(order["id"]),
                    "order_code": str(order["order_code"]),
                }
            await db.record_dalipay_order_push(
                int(order["id"]),
                uuid=str(push["uuid"]),
                reference=str(push.get("reference") or ""),
                external_id=str(push.get("external_id") or ext_id),
                provider=provider,
                phone=phone,
                status=str(push.get("status") or "processing"),
            )
            return 200, "OK", {
                "ok": True,
                "mode": "dalipay_single",
                "order_id": int(order["id"]),
                "order_code": str(order["order_code"]),
                "amount_tzs": int(order["expected_amount_tzs"]),
                "dalipay_status": str(push.get("status") or "processing"),
            }

        if mode in ("binance_pay_single", "bep20_single"):
            pm_code = "BINANCE_PAY" if mode == "binance_pay_single" else "BEP20"
            if pm_code not in settings.enabled_payment_methods():
                return 400, "Bad Request", {"ok": False, "error": f"{pm_code.lower()}_disabled"}
            pid_raw = payload.get("product_id")
            if not str(pid_raw).isdigit():
                return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
            if await _country_block(int(pid_raw)):
                return 403, "Forbidden", {"ok": False, "error": "country_verify_in_bot"}
            qty = max(1, min(10, int(payload.get("qty") or 1)))
            try:
                order = await db.create_order(
                    user_id=uid,
                    chat_id=uid,
                    product_id=int(pid_raw),
                    payment_method=pm_code,
                    expire_minutes=int(getattr(settings, "order_expire_minutes", 15) or 15),
                    lang=lang,
                    default_tzs_rate=settings.usdt_to_tzs_rate,
                    coupon_code=coupon_code,
                    quantity=qty,
                    is_gift=is_gift,
                    renew_target_order_id=renew_tid,
                )
            except Exception as exc:  # noqa: BLE001
                return 400, "Bad Request", {"ok": False, "error": str(exc)[:120] or "order_create_failed"}
            if not order:
                return 400, "Bad Request", {"ok": False, "error": "out_of_stock"}
            return 200, "OK", {
                "ok": True,
                "mode": mode,
                "order_id": int(order["id"]),
                "order_code": str(order["order_code"]),
                "payment_method": pm_code,
                "expected_amount": str(order["expected_amount"]),
                "binance_pay_id": _get_binance_pay_id(settings) if pm_code == "BINANCE_PAY" else "",
                "bep20_address": _get_bep20_address(settings) if pm_code == "BEP20" else "",
                "expires_at": int(order["expires_at"]),
            }

        return 400, "Bad Request", {"ok": False, "error": "unsupported_mode"}

    from app.webapp_features import handle_customer_extra_api
    extra_res = await handle_customer_extra_api(
        method=method,
        path=path,
        qparams=qparams,
        body_bytes=body_bytes,
        uid=uid,
        auth_user=auth_user,
        bot=bot,
        db=db,
        settings=settings,
    )
    if extra_res is not None:
        return extra_res

    return 404, "Not Found", {"ok": False, "error": "not_found"}
