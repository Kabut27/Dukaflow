"""Mini App Security (Rate Limiter + 2FA Session), Customer Parity & Admin Analytics."""
from __future__ import annotations

import collections
import csv
import io
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from telegram.constants import ParseMode

from app.locales import esc

logger = logging.getLogger(__name__)

# ---------------- 1) In-Memory Sliding-Window API Rate Limiter ----------------
_RL_WINDOW_S = 60.0
_RL_BUCKETS: dict[str, collections.deque[float]] = {}
_SENSITIVE_POST_PATHS = {
    "/api/shop/checkout",
    "/api/shop/topup",
    "/api/shop/coupon",
    "/api/shop/selcom-sms",
    "/api/shop/redeem",
    "/api/shop/vendor/apply",
    "/api/shop/support",
    "/api/shop/support-media",
    "/api/shop/account/change-password",
    "/api/shop/account/rotate-recovery",
}


def check_rate_limit(uid: int | str, path: str, method: str, *, is_operator: bool = False) -> tuple[bool, int]:
    if is_operator:
        limit = 120
        key = f"op:{uid}"
    elif method == "POST" and path in _SENSITIVE_POST_PATHS:
        limit = 18
        key = f"mut:{uid}:{path}"
    else:
        limit = 75
        key = f"gen:{uid}"

    now = time.monotonic()
    cutoff = now - _RL_WINDOW_S
    dq = _RL_BUCKETS.get(key)
    if dq is None:
        if len(_RL_BUCKETS) > 5000:
            stale = [k for k, v in _RL_BUCKETS.items() if not v or v[-1] < cutoff]
            for k in stale:
                _RL_BUCKETS.pop(k, None)
            if len(_RL_BUCKETS) > 5000:
                for k in list(_RL_BUCKETS.keys())[:2500]:
                    _RL_BUCKETS.pop(k, None)
        dq = collections.deque()
        _RL_BUCKETS[key] = dq
    while dq and dq[0] < cutoff:
        dq.popleft()
    if len(dq) >= limit:
        retry = max(1, int(_RL_WINDOW_S - (now - dq[0])) + 1)
        return False, retry
    dq.append(now)
    return True, 0


def reset_rate_limiter() -> None:
    _RL_BUCKETS.clear()


# ---------------- 2) 15-Minute Owner 2FA Session Unlock for Mini App ----------------
_TFA_TTL_S = 900.0
_TFA_LOCK_S = 600.0
_TFA_MAX_FAILS = 5
_TFA_SESSIONS: dict[int, float] = {}
_TFA_FAILS: dict[int, int] = {}
_TFA_LOCKS: dict[int, float] = {}
_TFA_LAST_STEP: dict[int, int] = {}

SENSITIVE_ADMIN_PATHS = {
    "/api/shop/admin/wallet-adjust",
    "/api/shop/admin/force-approve",
    "/api/shop/admin/order-action",
    "/api/shop/admin/export-csv",
    "/api/shop/admin/ban",
    "/api/shop/admin/lock",
    "/api/shop/admin/product-save",
    "/api/shop/admin/product-toggle",
    "/api/shop/admin/product-delete",
    "/api/shop/admin/coupon-create",
    "/api/shop/admin/coupon-toggle",
    "/api/shop/admin/coupon-delete",
    "/api/shop/admin/flash-set",
    "/api/shop/admin/flash-off",
    "/api/shop/admin/vendor-escrow",
    "/api/shop/admin/vendor-manage",
    "/api/shop/admin/vendor-product-review",
    "/api/shop/admin/vendor-payout-resolve",
    "/api/shop/admin/sla-config",
    "/api/shop/admin/stock-add",
    "/api/shop/admin/stock-clear",
    "/api/shop/admin/clear-sales",
    "/api/shop/admin/broadcast",
}


async def owner_has_tfa(db: Any, uid: int) -> bool:
    per = (await db.get_setting(f"cfg:owner_totp_secret:{int(uid)}", "")).strip()
    glb = (await db.get_setting("cfg:owner_totp_secret", "")).strip()
    return bool(per or glb)


def is_tfa_session_valid(uid: int) -> bool:
    exp = _TFA_SESSIONS.get(int(uid), 0.0)
    if exp > time.monotonic():
        return True
    _TFA_SESSIONS.pop(int(uid), None)
    return False


def revoke_tfa_session(uid: int) -> None:
    _TFA_SESSIONS.pop(int(uid), None)


def tfa_session_remaining_s(uid: int) -> int:
    exp = _TFA_SESSIONS.get(int(uid), 0.0)
    return max(0, int(exp - time.monotonic()))


async def verify_totp_code(db: Any, uid: int, totp_code: str, settings: Any = None) -> bool:
    uid_i = int(uid)
    now_m = time.monotonic()
    if _TFA_LOCKS.get(uid_i, 0.0) > now_m:
        return False
    _TFA_LOCKS.pop(uid_i, None)

    if settings is not None:
        from app.handlers.totp_admin import get_owner_totp_state
        st_name, secret = await get_owner_totp_state(db, settings, user_id=uid_i)
        if st_name == "disabled":
            return True
        if st_name != "enabled" or not secret:
            return False
    else:
        per = (await db.get_setting(f"cfg:owner_totp_secret:{uid_i}", "")).strip()
        glb = (await db.get_setting("cfg:owner_totp_secret", "")).strip()
        sec_raw = per or glb
        if not sec_raw:
            return True
        if sec_raw.upper().startswith("ENC:"):
            from app.config import decrypt_secret
            enc_key = getattr(getattr(db, "redeem", None), "_secret", None)
            if not enc_key:
                logger.error("CRITICAL: Missing secret key to decrypt owner TOTP secret in Mini App (fail-closed)")
                return False
            try:
                secret = decrypt_secret(sec_raw[4:], enc_key)
            except Exception as exc:
                logger.error("CRITICAL: Failed to decrypt owner TOTP secret in Mini App (fail-closed): %s", type(exc).__name__)
                return False
        else:
            secret = sec_raw

    code = "".join(ch for ch in str(totp_code or "") if ch.isascii() and ch.isdigit())
    ok = False
    if len(code) == 6:
        try:
            from app.totp import verify_totp
            ok = bool(verify_totp(secret, code))
        except Exception as exc:
            logger.error("TOTP verify error in Mini App: %s", type(exc).__name__)
            ok = False

    if ok:
        cur_step = int(time.time()) // 30
        if _TFA_LAST_STEP.get(uid_i) == cur_step:
            return False
        _TFA_LAST_STEP[uid_i] = cur_step
        _TFA_FAILS.pop(uid_i, None)
        return True

    fails = _TFA_FAILS.get(uid_i, 0) + 1
    if fails >= _TFA_MAX_FAILS:
        _TFA_LOCKS[uid_i] = now_m + _TFA_LOCK_S
        _TFA_FAILS.pop(uid_i, None)
        logger.warning("Mini App 2FA locked for 10m on owner uid=%s after %s failed attempts", uid_i, fails)
    else:
        _TFA_FAILS[uid_i] = fails
    return False


async def require_miniapp_tfa(db: Any, uid: int, totp_code: str = "", settings: Any = None) -> bool:
    if not await owner_has_tfa(db, uid):
        return True
    if is_tfa_session_valid(uid):
        return True
    if totp_code and await verify_totp_code(db, uid, totp_code, settings=settings):
        _TFA_SESSIONS[int(uid)] = time.monotonic() + _TFA_TTL_S
        return True
    return False


def _parse_json(body_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        data = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ---------------- 3) Customer Feature Endpoints ----------------
async def handle_customer_extra_api(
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
) -> tuple[int, str, dict[str, Any]] | None:
    if method == "POST" and path == "/api/shop/waitlist":
        payload = _parse_json(body_bytes) or {}
        pid_raw = payload.get("product_id")
        if not str(pid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_product_id"}
        pid = int(pid_raw)
        prod = await db.get_product(pid)
        if not prod or prod.get("is_deleted"):
            return 404, "Not Found", {"ok": False, "error": "product_not_found"}
        await db.add_to_waitlist(uid, pid)
        cnt = await db.count_waitlist(pid) if hasattr(db, "count_waitlist") else 1
        return 200, "OK", {"ok": True, "product_id": pid, "waitlist_count": int(cnt)}

    if method == "GET" and path == "/api/shop/support":
        th = await db.get_support_thread(uid) if hasattr(db, "get_support_thread") else None
        msgs = await db.get_support_messages(uid, limit=25) if hasattr(db, "get_support_messages") else []
        return 200, "OK", {
            "ok": True,
            "status": str((th or {}).get("status") or "OPEN"),
            "messages": [
                {
                    "sender": str(m.get("sender") or "USER").upper(),
                    "text": str(m.get("text") or m.get("body") or f"[{m.get('msg_type') or 'MEDIA'}]"),
                    "created_at": int(m.get("created_at") or 0),
                }
                for m in (msgs or [])
            ],
        }

    if method == "POST" and path == "/api/shop/support":
        payload = _parse_json(body_bytes) or {}
        txt = str(payload.get("text") or "").strip()[:1500]
        if len(txt) < 2:
            return 400, "Bad Request", {"ok": False, "error": "message_too_short"}
        await db.add_support_message(uid, "USER", text=txt, msg_type="TEXT")
        if hasattr(db, "set_support_thread_status"):
            try:
                await db.set_support_thread_status(uid, "OPEN")
            except Exception:
                pass
        if bot is not None and hasattr(bot, "send_message"):
            fname = auth_user.get("full_name") or str(uid)
            uname = f" (@{auth_user['username']})" if auth_user.get("username") else ""
            ops = set(getattr(settings, "admin_ids", ()) or ()) | set(getattr(settings, "staff_ids", ()) or ())
            for aid in ops:
                try:
                    await bot.send_message(
                        chat_id=int(aid),
                        text=(
                            f"💬 <b>Ujumbe Mpya wa Support (Mini App)</b>\n\n"
                            f"👤 {esc(fname)}{esc(uname)} [<code>{uid}</code>]\n"
                            f"<blockquote>{esc(txt[:500])}</blockquote>\n"
                            "<i>Jibu moja kwa moja kupitia Mini App → Admin → Support.</i>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        return 200, "OK", {"ok": True}

    if method == "POST" and path == "/api/shop/order-confirm":
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        if not str(oid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        oid = int(oid_raw)
        o = await db.get_order(oid)
        if not o or int(o["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        if not hasattr(db, "release_vendor_escrow_atomic"):
            return 501, "Not Implemented", {"ok": False, "error": "unavailable"}
        res_rel = await db.release_vendor_escrow_atomic(oid, buyer_user_id=uid)
        if not res_rel:
            return 409, "Conflict", {"ok": False, "error": "cannot_confirm_or_already_released"}
        if bot is not None and hasattr(bot, "send_message") and isinstance(res_rel, dict) and res_rel.get("vendor_user_id"):
            try:
                amt = res_rel.get("amount_usdt") or res_rel.get("released_usdt") or ""
                await bot.send_message(
                    chat_id=int(res_rel["vendor_user_id"]),
                    text=f"✅ <b>Mteja Amethibitisha Oda #{esc(o['order_code'])}!</b>\nEscrow yako {('($' + str(amt) + ') ') if amt else ''}imehamia kwenye Salio (Available Balance).",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        return 200, "OK", {"ok": True, "released": True}

    if method == "POST" and path == "/api/shop/order-dispute":
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        reason = str(payload.get("reason") or "Huduma haijafika / haifanyi kazi").strip()[:400]
        if not str(oid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        oid = int(oid_raw)
        o = await db.get_order(oid)
        if not o or int(o["user_id"]) != uid:
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        ok_d = bool(await db.dispute_vendor_manual_order(oid, uid)) if hasattr(db, "dispute_vendor_manual_order") else False
        if not ok_d:
            return 409, "Conflict", {"ok": False, "error": "cannot_dispute_order"}
        if bot is not None and hasattr(bot, "send_message"):
            for aid in getattr(settings, "admin_ids", ()) or ():
                try:
                    await bot.send_message(
                        chat_id=int(aid),
                        text=(
                            f"🚨 <b>Dispute Mpya (Mini App) — Oda #{esc(o['order_code'])}</b>\n\n"
                            f"📦 {esc(o['product_name_snapshot'])}\n"
                            f"👤 Mteja ID: <code>{uid}</code>\n"
                            f"📝 Sababu: <blockquote>{esc(reason)}</blockquote>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        return 200, "OK", {"ok": True, "disputed": True}

    if method == "POST" and path == "/api/shop/order-review":
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        try:
            stars = int(payload.get("rating") or 0)
        except (TypeError, ValueError):
            stars = 0
        comment = str(payload.get("comment") or "").strip()[:300]
        if not str(oid_raw or "").isdigit() or stars < 1 or stars > 5:
            return 400, "Bad Request", {"ok": False, "error": "invalid_rating_1_5"}
        oid = int(oid_raw)
        o = await db.get_order(oid)
        if not o or int(o["user_id"]) != uid or str(o.get("status") or "").upper() != "PAID":
            return 404, "Not Found", {"ok": False, "error": "order_not_eligible"}
        pid = int(o.get("product_id") or 0)
        is_positive = 1 if stars >= 4 else 0

        saved = False
        for m_name in ("add_order_review", "submit_order_review", "record_review", "add_review"):
            fn = getattr(db, m_name, None)
            if callable(fn):
                try:
                    await fn(oid, uid, pid, stars >= 4)
                    saved = True
                    break
                except TypeError:
                    try:
                        await fn(oid, uid, stars)
                        saved = True
                        break
                    except Exception:
                        pass
                except Exception:
                    pass

        if not saved:
            def _save_rev_sync() -> bool:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return False
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                now_i = int(time.time())
                for tbl in ("order_reviews", "product_reviews", "reviews"):
                    if tbl in tables:
                        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                        row_d: dict[str, Any] = {}
                        if "order_id" in cols:
                            row_d["order_id"] = oid
                        if "user_id" in cols:
                            row_d["user_id"] = uid
                        if "product_id" in cols:
                            row_d["product_id"] = pid
                        if "rating" in cols:
                            row_d["rating"] = stars
                        if "stars" in cols:
                            row_d["stars"] = stars
                        if "is_positive" in cols:
                            row_d["is_positive"] = is_positive
                        if "thumbs_up" in cols:
                            row_d["thumbs_up"] = is_positive
                        if "comment" in cols:
                            row_d["comment"] = comment
                        if "created_at" in cols:
                            row_d["created_at"] = now_i
                        if row_d:
                            k_s = ", ".join(row_d.keys())
                            q_s = ", ".join("?" for _ in row_d)
                            conn.execute(f"INSERT OR REPLACE INTO {tbl} ({k_s}) VALUES ({q_s})", list(row_d.values()))
                            conn.commit()
                            return True
                return False

            saved = await db._run_db(_save_rev_sync) if hasattr(db, "_run_db") else _save_rev_sync()

        return 200, "OK", {"ok": True, "rating": stars, "saved": bool(saved)}

    if method == "POST" and path == "/api/shop/auto-renew":
        payload = _parse_json(body_bytes) or {}
        oid_raw = payload.get("order_id")
        if not str(oid_raw or "").isdigit():
            return 400, "Bad Request", {"ok": False, "error": "invalid_order_id"}
        oid = int(oid_raw)
        o = await db.get_order(oid)
        if not o or int(o["user_id"]) != uid or str(o.get("status") or "").upper() != "PAID":
            return 404, "Not Found", {"ok": False, "error": "not_found"}
        new_val = not bool(o.get("auto_renew"))
        if hasattr(db, "set_order_auto_renew"):
            await db.set_order_auto_renew(oid, new_val)
        else:
            def _toggle_ar() -> None:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return
                cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
                if "auto_renew" in cols:
                    conn.execute("UPDATE orders SET auto_renew = ? WHERE id = ? AND user_id = ?", (1 if new_val else 0, oid, uid))
                    conn.commit()

            if hasattr(db, "_run_db"):
                await db._run_db(_toggle_ar)
            else:
                _toggle_ar()
        return 200, "OK", {"ok": True, "order_id": oid, "auto_renew": new_val}

    if method == "GET" and path == "/api/shop/trial-info":
        prods = await db.list_xui_trial_products() if hasattr(db, "list_xui_trial_products") else []
        claimed = await db.has_claimed_xui_trial(uid) if hasattr(db, "has_claimed_xui_trial") else False
        return 200, "OK", {
            "ok": True,
            "available": bool(prods) and not bool(claimed),
            "claimed": bool(claimed),
            "products": [
                {"id": int(p["id"]), "name": str(p.get("name_sw") or p.get("name_en") or "Free VPN Trial")}
                for p in (prods or [])[:3]
            ],
        }

    return None


# ---------------- 4) Admin Analytics, 2FA Session, CSV Export, Channel Sync & SLA ----------------
async def handle_admin_analytics_api(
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
) -> tuple[int, str, dict[str, Any]] | None:
    def _audit(action: str, target: str = "", details: str = "") -> Any:
        return db.log_audit(uid, role, action, target, details)

    if method == "POST" and path == "/api/shop/admin/tfa-unlock":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        code = str(payload.get("totp_code") or "").strip()
        if not await verify_totp_code(db, uid, code, settings=settings):
            await _audit("MINIAPP_TFA_FAIL", f"uid={uid}", "via=miniapp")
            return 403, "Forbidden", {"ok": False, "error": "invalid_totp_code"}
        _TFA_SESSIONS[int(uid)] = time.monotonic() + _TFA_TTL_S
        await _audit("MINIAPP_TFA_UNLOCK", f"uid={uid}", "ttl=900s via=miniapp")
        return 200, "OK", {"ok": True, "unlocked_s": int(_TFA_TTL_S)}

    if method == "GET" and path == "/api/shop/admin/analytics":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(settings.usdt_to_tzs_rate)
        eff_rate = max(1, int(rate or 2700))

        def _daily_7d() -> list[dict[str, Any]]:
            conn = getattr(db, "_conn", None)
            today_utc = datetime.now(timezone.utc).date()
            days = [today_utc - timedelta(days=i) for i in range(6, -1, -1)]
            buckets = {d.isoformat(): {"date": d.isoformat(), "label": d.strftime("%a"), "count": 0, "usdt": Decimal("0.00"), "tzs": 0} for d in days}
            if conn is None:
                return [{"date": b["date"], "label": b["label"], "count": 0, "usdt": 0.0, "tzs": 0} for b in buckets.values()]
            start_ts = int(datetime.combine(days[0], datetime.min.time(), tzinfo=timezone.utc).timestamp())
            o_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            clr_cond = "AND COALESCE(stats_cleared, 0) = 0" if "stats_cleared" in o_cols else ""
            rows = conn.execute(
                f"""
                SELECT COALESCE(paid_at, created_at) AS ts, payment_method,
                       COALESCE(expected_amount_units, 0) AS u_units,
                       COALESCE(expected_amount_tzs, 0) AS tzs_val
                FROM orders
                WHERE status IN ('PAID', 'PAID_NO_STOCK')
                  AND refunded_at IS NULL
                  AND payment_method != 'REDEEM'
                  {clr_cond}
                  AND COALESCE(paid_at, created_at) >= ?
                """,
                (start_ts,),
            ).fetchall()
            for r in rows:
                d_key = datetime.fromtimestamp(int(r["ts"] or 0), tz=timezone.utc).date().isoformat()
                b = buckets.get(d_key)
                if not b:
                    continue
                b["count"] += 1
                pm = str(r["payment_method"] or "")
                if pm in ("SELCOM_LIPA", "DALIPAY") and int(r["tzs_val"] or 0) > 0:
                    tz = int(r["tzs_val"])
                    b["tzs"] += tz
                    b["usdt"] += (Decimal(tz) / Decimal(eff_rate)).quantize(Decimal("0.01"))
                else:
                    b["usdt"] += (Decimal(int(r["u_units"] or 0)) / Decimal(10000)).quantize(Decimal("0.01"))
            return [
                {"date": b["date"], "label": b["label"], "count": b["count"], "usdt": float(b["usdt"]), "tzs": int(b["tzs"])}
                for b in buckets.values()
            ]

        daily = await db._run_db(_daily_7d) if hasattr(db, "_run_db") else _daily_7d()
        forecast_raw = await db.get_restock_forecast(days_window=7, warn_days=5.0, limit=6) if hasattr(db, "get_restock_forecast") else []
        forecast_out: list[dict[str, Any]] = []
        for f in (forecast_raw or []):
            if isinstance(f, dict):
                forecast_out.append({
                    "product_id": int(f.get("product_id") or f.get("id") or 0),
                    "name": str(f.get("name_sw") or f.get("name_en") or f.get("name") or ""),
                    "stock": int(f.get("stock") or f.get("avail") or f.get("stock_count") or 0),
                    "days_left": round(float(f.get("days_left") or f.get("est_days") or 0), 1),
                    "daily_rate": round(float(f.get("daily_rate") or f.get("velocity") or 0), 2),
                })

        sla_enabled = (await db.get_setting("sla_enabled", "1")).strip() == "1"
        sla_auto_refund = (await db.get_setting("sla_auto_refund", "0")).strip() == "1"
        return 200, "OK", {
            "ok": True,
            "daily_7d": daily,
            "restock_forecast": forecast_out,
            "sla_enabled": sla_enabled,
            "sla_auto_refund": sla_auto_refund,
            "tfa_unlocked_s": tfa_session_remaining_s(uid) if is_owner else 0,
        }

    if method == "POST" and path == "/api/shop/admin/export-csv":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        try:
            days = int(payload.get("days") if payload.get("days") not in (None, "") else 30)
        except (TypeError, ValueError):
            return 400, "Bad Request", {"ok": False, "error": "invalid_days"}
        days = 0 if days <= 0 else min(365, days)

        def _build_csv() -> tuple[bytes, int]:
            from app.handlers.ops import _csv_safe
            conn = getattr(db, "_conn", None)
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["order_code", "date_utc", "user_id", "product", "status", "method", "amount_usdt", "amount_tzs", "tx_id"])
            if conn is None:
                return buf.getvalue().encode("utf-8"), 0
            o_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            clr_cond = "AND COALESCE(stats_cleared, 0) = 0" if "stats_cleared" in o_cols else ""
            cutoff = int(time.time()) - days * 86400 if days > 0 else 0
            rows = conn.execute(
                f"""
                SELECT order_code, COALESCE(paid_at, created_at) AS ts, user_id,
                       product_name_snapshot, status, payment_method,
                       expected_amount, COALESCE(expected_amount_tzs, 0) AS tzs, COALESCE(tx_id, '') AS tx_id
                FROM orders
                WHERE status IN ('PAID', 'PAID_NO_STOCK') AND refunded_at IS NULL {clr_cond} AND COALESCE(paid_at, created_at) >= ?
                ORDER BY ts DESC
                LIMIT 5000
                """,
                (cutoff,),
            ).fetchall()
            for r in rows:
                dt_s = datetime.fromtimestamp(int(r["ts"] or 0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                w.writerow([
                    _csv_safe(r["order_code"]),
                    dt_s,
                    r["user_id"],
                    _csv_safe(r["product_name_snapshot"]),
                    _csv_safe(r["status"]),
                    _csv_safe(r["payment_method"]),
                    r["expected_amount"],
                    r["tzs"],
                    _csv_safe(r["tx_id"]),
                ])
            return buf.getvalue().encode("utf-8"), len(rows)

        csv_bytes, row_cnt = await db._run_db(_build_csv) if hasattr(db, "_run_db") else _build_csv()
        sent = False
        if bot is not None and hasattr(bot, "send_document"):
            try:
                bio = io.BytesIO(csv_bytes)
                tag = f"{days}d" if days > 0 else "all"
                bio.name = f"dukaflow_sales_{tag}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
                await bot.send_document(
                    chat_id=uid,
                    document=bio,
                    caption=f"📥 <b>DukaFlow Sales CSV ({tag})</b> — Jumla ya oda: <b>{row_cnt}</b>",
                    parse_mode=ParseMode.HTML,
                )
                sent = True
            except Exception as exc:
                logger.warning("CSV send_document failed: %s", exc)
        await _audit("CSV_EXPORT", f"days={days}", f"rows={row_cnt} sent={int(sent)} via=miniapp")
        return 200, "OK", {"ok": True, "rows": row_cnt, "sent": sent}

    if method == "POST" and path == "/api/shop/admin/channel-sync":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        try:
            from app.channel_board import refresh_channel_board
            res_cb = await refresh_channel_board(bot, db, settings)
            await _audit("CHANNEL_BOARD_SYNC", "miniapp", f"ok={bool(res_cb)}")
            return 200, "OK", {"ok": True, "synced": bool(res_cb)}
        except Exception as exc:
            return 400, "Bad Request", {"ok": False, "error": str(exc)[:140] or "channel_sync_failed"}

    if method == "POST" and path == "/api/shop/admin/sla-config":
        if not is_owner:
            return 403, "Forbidden", {"ok": False, "error": "owner_only"}
        payload = _parse_json(body_bytes) or {}
        if "sla_enabled" in payload:
            await db.set_setting("sla_enabled", "1" if payload["sla_enabled"] else "0")
        if "sla_auto_refund" in payload:
            await db.set_setting("sla_auto_refund", "1" if payload["sla_auto_refund"] else "0")
        run_res = None
        if payload.get("run_now"):
            from app.vendor_sla import run_vendor_sla_check
            run_res = await run_vendor_sla_check(bot, db, settings, force=True)
        await _audit("VENDOR_SLA_CONFIG", "miniapp", f"run={bool(run_res)}")
        return 200, "OK", {
            "ok": True,
            "sla_enabled": (await db.get_setting("sla_enabled", "1")).strip() == "1",
            "sla_auto_refund": (await db.get_setting("sla_auto_refund", "0")).strip() == "1",
            "run_result": run_res,
        }

    return None
