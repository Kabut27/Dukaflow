"""Multi-Channel Auto-Updating Stock & Price Boards, Post Builder, Flash Auto-Expire & Welcome Gate."""
from __future__ import annotations

import json
import logging
import re
import time

_INT_ID_RE = re.compile(r"^-?\d+$")
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.handlers.totp_admin import check_tfa_gate_msg
from app.locales import esc
from app.pricing import active_flash_pct, resolve_qty_pricing
from app.selcom import SELCOM, compute_tzs_amount, fmt_tzs

logger = logging.getLogger(__name__)

MAX_CHANNELS = 6
_LAST_INSTANT_BOARD_REFRESH: float = 0.0
_LAST_SOCIAL_PROOF_TS: float = 0.0


def _parse_channel_target(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    for pfx in ("https://t.me/", "http://t.me/", "t.me/"):
        if low.startswith(pfx):
            tail = s[len(pfx):].split("?", 1)[0].strip("/").split("/")[0]
            if not tail or tail.startswith("+") or tail.lower() == "joinchat":
                return ""
            s = "@" + tail
            break
    return s[:128]


def _channel_join_url(channel_id: str, invite_url: str = "") -> str | None:
    inv = (invite_url or "").strip()
    if inv.startswith(("https://t.me/", "http://t.me/")):
        return inv
    ch = (channel_id or "").strip()
    if ch.startswith("@") and len(ch) > 1:
        return f"https://t.me/{ch[1:]}"
    return None


def _parse_chat_ref(chat_target: str) -> int | str:
    return int(chat_target) if _INT_ID_RE.match(chat_target) else chat_target


def _extract_forwarded_chat_target(msg) -> str:
    """Extract @username or -100... chat ID when Owner forwards a post from a channel or group."""
    origin = getattr(msg, "forward_origin", None)
    fchat = None
    if origin is not None:
        fchat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if fchat is None:
        fchat = getattr(msg, "forward_from_chat", None)
    if fchat is not None:
        uname = (getattr(fchat, "username", "") or "").strip()
        if uname:
            return f"@{uname}"
        cid = getattr(fchat, "id", None)
        if cid is not None:
            return str(cid)
    return ""


async def chatid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chatid — Owner-only helper to inspect any Group / Supergroup / DM / Forwarded Channel ID."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    bd = context.application.bot_data
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        return

    lines = [
        "🆔 <b>Taarifa za Chat / Group Hii</b>",
        "",
        "<blockquote>"
        f"📌 <b>Chat ID:</b> <code>{chat.id}</code>",
        f"🏷️ <b>Aina:</b> <code>{esc(chat.type)}</code>",
    ]
    if getattr(chat, "title", None):
        lines.append(f"📛 <b>Jina:</b> {esc(chat.title)}")
    if getattr(chat, "username", None):
        lines.append(f"🔗 <b>Username:</b> <code>@{esc(chat.username)}</code>")
    if getattr(msg, "message_thread_id", None):
        lines.append(f"🧵 <b>Topic ID:</b> <code>{msg.message_thread_id}</code>")
    if getattr(chat, "is_forum", False):
        lines.append("💬 <b>Forum Topics:</b> 🟢 ON (tayari kwa <code>/bind_support</code>)")

    rep = getattr(msg, "reply_to_message", None)
    fwd_target = _extract_forwarded_chat_target(rep) if rep else ""
    if fwd_target:
        lines.append(f"↪️ <b>ID ya Posti Iliyoforwardiwa:</b> <code>{esc(fwd_target)}</code>")
    lines.append("</blockquote>")

    if chat.type != ChatType.PRIVATE:
        lines.append(
            "\n📋 <b>Jinsi ya kutumia:</b>\n"
            f"1️⃣ Nakili <code>{chat.id}</code>\n"
            "2️⃣ Fungua bot DM → <code>/admin</code> → <b>🎁 Promo &amp; Growth</b> → <b>📣 Channels &amp; Groups Hub</b> → <b>➕ Ongeza</b>\n"
            "3️⃣ Bandika ID hiyo (hakikisha bot ni Admin hapa)."
        )
    else:
        lines.append(
            "\n💡 <i>Kupata ID ya Private Group: tuma <code>/chatid</code> ndani ya group hilo.\n"
            "Kupata ID ya Private Channel: bonyeza ➕ Ongeza kwenye Channel Hub kisha <b>forward</b> posti yoyote ya channel hiyo!</i>"
        )
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def group_shop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/shop — Shows clean live catalog with DM Buy buttons in Groups, or opens Shop in Private DM."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    is_admin = settings.is_operator(user.id)

    if chat.type == ChatType.PRIVATE:
        from app.guards import replace_ui_msg
        from app.handlers.states import clear_await
        from app.keyboards import categories_kb, products_kb
        from app.locales import t
        from app.menu import LOCKED_TEXT

        clear_await(context)
        rec = await db.upsert_user(user.id, user.username, user.full_name)
        lang = rec["lang"]
        if not is_admin and (await db.get_setting("locked", "0")) == "1":
            await msg.reply_text(LOCKED_TEXT.get(lang, LOCKED_TEXT["en"]), parse_mode=ParseMode.HTML)
            return
        cats = await db.list_categories(include_inactive=False)
        if len(cats) >= 2:
            sent = await msg.reply_text(t("shop_categories_title", lang), parse_mode=ParseMode.HTML, reply_markup=categories_kb(cats, lang))
        else:
            prods = await db.list_products(include_inactive=False)
            if not prods:
                sent = await msg.reply_text(t("no_products", lang), parse_mode=ParseMode.HTML)
            else:
                cat_hdr = f"🌍 <b>{esc(cats[0][0])}</b>\n\n" if len(cats) == 1 and cats[0][0].lower() != "global" else ""
                sent = await msg.reply_text(
                    cat_hdr + t("shop_title", lang),
                    parse_mode=ParseMode.HTML,
                    reply_markup=products_kb(prods, lang, await db.get_featured_product_id()),
                )
        await replace_ui_msg(context.bot, context, chat.id, getattr(sent, "message_id", None))
        return

    # Group / Supergroup: 20s per-chat cooldown to keep group clean
    if not is_admin and (await db.get_setting("locked", "0")) == "1":
        await msg.reply_text("🔒 Duka limefungwa kwa muda / Store temporarily locked.")
        return
    cds: dict[int, float] = bd.setdefault("_grp_shop_cd", {})
    now_m = time.monotonic()
    last_m = cds.get(int(chat.id))
    if not is_admin and last_m is not None and (now_m - last_m) < 20.0:
        return
    cds[int(chat.id)] = now_m
    from app.domain.ttl_cache import prune_expired_stamps
    prune_expired_stamps(cds, now_m, max_age_s=120.0, max_entries=200)

    channels = await load_bound_channels(db)
    chat_keys = {str(chat.id).lower()}
    if getattr(chat, "username", None):
        chat_keys.add(f"@{chat.username}".lower())
    bound = next((c for c in channels if c["chat_id"].lower() in chat_keys), None)
    lg = bound["lang"] if bound else "sw"
    show_tzs = bound["show_tzs"] if bound else True
    price_mode = bound.get("price_mode") if bound else "both"
    scope = bound["scope"] if bound else "ALL"
    uname = await _get_bot_username(context.bot)
    grp_tag = channel_tag_for(bound["chat_id"]) if bound else ""
    txt, kb = await build_channel_board(db, settings, uname, lang=lg, show_tzs=show_tzs, price_mode=price_mode, scope=scope, ch_tag=grp_tag)
    await msg.reply_text(
        txt,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def _get_bot_username(bot) -> str:
    uname = (getattr(bot, "username", "") or "").lstrip("@").strip()
    if not uname and hasattr(bot, "get_me"):
        try:
            me = await bot.get_me()
            uname = (getattr(me, "username", "") or "").lstrip("@").strip()
        except TelegramError:
            uname = ""
    return uname


def _norm_channel_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    cid = str(raw.get("chat_id") or "").strip()
    if not cid:
        return None
    try:
        mid = int(raw.get("msg_id") or 0)
    except (TypeError, ValueError):
        mid = 0
    lang = "sw" if str(raw.get("lang") or "en").lower() == "sw" else "en"
    raw_pm = str(raw.get("price_mode") or "").strip().lower()
    if raw_pm in ("both", "tzs_only", "usdt_only"):
        price_mode = raw_pm
    else:
        price_mode = "both" if bool(raw.get("show_tzs", True)) else "usdt_only"
    show_tzs = price_mode != "usdt_only"
    social_proof = bool(raw.get("social_proof", True))
    scope = str(raw.get("scope") or "ALL").strip() or "ALL"
    return {
        "chat_id": cid,
        "msg_id": max(0, mid),
        "lang": lang,
        "show_tzs": show_tzs,
        "price_mode": price_mode,
        "social_proof": social_proof,
        "scope": scope[:40],
    }


async def load_bound_channels(db: Database) -> list[dict[str, Any]]:
    """Load all bound channels (auto-migrating legacy single channel_board_chat_id seamlessly)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    raw_json = (await db.get_setting("channel_boards_json", "")).strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        norm = _norm_channel_entry(item)
                        if norm and norm["chat_id"].lower() not in seen:
                            seen.add(norm["chat_id"].lower())
                            out.append(norm)
        except (ValueError, TypeError):
            pass

    legacy_ch = (await db.get_setting("channel_board_chat_id", "")).strip()
    if legacy_ch and legacy_ch.lower() not in seen:
        raw_mid = (await db.get_setting("channel_board_msg_id", "")).strip()
        leg_mid = int(raw_mid) if raw_mid.isdigit() else 0
        out.insert(0, {"chat_id": legacy_ch, "msg_id": leg_mid, "lang": "en", "show_tzs": True, "price_mode": "both", "scope": "ALL"})
    elif legacy_ch and out and out[0]["chat_id"].lower() == legacy_ch.lower():
        raw_mid = (await db.get_setting("channel_board_msg_id", "")).strip()
        if raw_mid.isdigit() and int(raw_mid) > 0 and out[0]["msg_id"] == 0:
            out[0]["msg_id"] = int(raw_mid)
    return out[:MAX_CHANNELS]


async def save_bound_channels(db: Database, channels: list[dict[str, Any]]) -> None:
    clean = [n for n in (_norm_channel_entry(c) for c in channels) if n][:MAX_CHANNELS]
    if clean:
        await db.set_setting("channel_boards_json", json.dumps(clean, separators=(",", ":")))
        await db.set_setting("channel_board_chat_id", clean[0]["chat_id"])
        await db.set_setting("channel_board_msg_id", str(clean[0]["msg_id"]) if clean[0]["msg_id"] > 0 else "")
    else:
        await db.set_setting("channel_boards_json", "")
        await db.set_setting("channel_board_chat_id", "")
        await db.set_setting("channel_board_msg_id", "")


def channel_tag_for(chat_id: str) -> str:
    """Stable 9-char Telegram start-payload tag for per-channel click & sales attribution."""
    import hashlib
    return "c" + hashlib.sha1(str(chat_id or "").strip().lower().encode("utf-8")).hexdigest()[:8]


def _resolve_price_mode(price_mode: str | None, show_tzs: bool = True) -> str:
    pm = str(price_mode or "").strip().lower()
    if pm in ("both", "tzs_only", "usdt_only"):
        return pm
    return "both" if bool(show_tzs) else "usdt_only"


def _format_product_cta_label(
    prod: dict[str, Any],
    *,
    lang: str = "sw",
    price_mode: str = "both",
    tzs_v: int = 0,
    with_buy_verb: bool = True,
) -> str:
    sw = lang == "sw"
    pname = ((prod.get("name_sw") if sw else prod.get("name_en")) or prod.get("name_en") or "Plan").strip()
    is_local_only = bool(prod.get("local_price_only"))
    pm = _resolve_price_mode(price_mode, True)
    use_tzs_only = is_local_only or (pm == "tzs_only")
    if use_tzs_only and int(tzs_v) > 0:
        price_txt = f"{fmt_tzs(int(tzs_v))} TZS"
    else:
        price_txt = f"${prod['price_usdt']}"
    if with_buy_verb:
        verb = "Nunua" if sw else "Buy"
        return f"🛒 {verb} {pname[:20]} ({price_txt})"
    return f"🛒 {pname[:24]} ({price_txt})"


async def build_channel_board(
    db: Database,
    settings: Settings,
    bot_username: str,
    *,
    lang: str = "en",
    show_tzs: bool = True,
    price_mode: str | None = None,
    scope: str = "ALL",
    ch_tag: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    eff_mode = _resolve_price_mode(price_mode, show_tzs)
    sc = (scope or "ALL").strip() or "ALL"
    cat_filter = None if sc.upper() == "ALL" else sc
    products = await db.list_products(include_inactive=False, category=cat_filter)
    methods = settings.enabled_payment_methods()
    selcom_enabled = (SELCOM in methods) or ("DALIPAY" in methods)
    has_local_products = any(bool(p.get("local_price_only")) for p in products)
    need_tzs = (selcom_enabled and eff_mode != "usdt_only") or (eff_mode == "tzs_only") or has_local_products
    has_selcom = selcom_enabled and eff_mode == "both"
    rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if need_tzs else settings.usdt_to_tzs_rate
    tzs_overrides = await db.get_all_settings_prefix("tzs_price:") if need_tzs else {}
    flash_cfg = await db.get_flash_sale()
    now_s = int(time.time())

    try:
        tz = ZoneInfo(settings.display_timezone)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")

    flash_banner = ""
    if flash_cfg and flash_cfg.get("active") and int(flash_cfg["start_ts"]) <= now_s < int(flash_cfg["end_ts"]):
        rem_h = max(1, (int(flash_cfg["end_ts"]) - now_s) // 3600)
        pct_f = int(flash_cfg["pct"])
        flash_banner = (
            f"⚡ <b>FLASH SALE LIVE: -{pct_f}% OFF</b> (~saa {rem_h} zimebaki)!\n\n"
            if sw
            else f"⚡ <b>FLASH SALE LIVE: -{pct_f}% OFF</b> (~{rem_h}h left)!\n\n"
        )

    lines: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []
    uname = (bot_username or "").lstrip("@").strip()

    for p in products[:15]:
        pid = int(p["id"])
        stock = int(p.get("stock_count") or 0)
        is_unlimited = (p.get("product_type") or "ESIM").upper() in ("MANUAL", "XUI")
        is_vendor = p.get("vendor_id") is not None
        is_local_only = bool(p.get("local_price_only"))
        fl_pct = 0 if is_vendor else active_flash_pct(flash_cfg, product_id=pid, category=p.get("category"), now_ts=now_s)
        pr = resolve_qty_pricing(p["price_usdt"], 1, vip_pct=0, bundle_tiers=[], flash_pct=fl_pct)
        unit_usdt = pr.unit_usdt

        tzs_v = 0
        tzs_part = ""
        use_tzs_only = is_local_only or (eff_mode == "tzs_only")
        if need_tzs and (has_selcom or use_tzs_only):
            raw_fx = tzs_overrides.get(f"tzs_price:{pid}", "")
            fixed = int(raw_fx) if raw_fx.isdigit() and int(raw_fx) > 0 else None
            if fixed and fl_pct > 0:
                raw_tzs = Decimal(fixed) * pr.multiplier
                tzs_v = compute_tzs_amount(max(Decimal("100"), raw_tzs), 1, None)
            else:
                tzs_v = compute_tzs_amount(unit_usdt, rate, fixed if fl_pct == 0 else None)
            if has_selcom and not use_tzs_only:
                tzs_part = f" / {fmt_tzs(tzs_v)} TZS"

        pname = (p["name_sw"] if sw else p["name_en"]) or p["name_en"]
        if is_unlimited:
            st_badge = "🟢 Inapatikana" if sw else "🟢 Ready"
        elif stock > 0:
            st_badge = f"🟢 {stock} zipo" if sw else f"🟢 {stock} left"
        else:
            st_badge = "⛔ Imeisha" if sw else "⛔ Out of stock"
        fl_tag = f" ⚡-{fl_pct}%" if fl_pct > 0 else ""
        if use_tzs_only and tzs_v > 0:
            price_line_txt = f"<b>{fmt_tzs(tzs_v)} TZS</b>"
            btn_price_txt = f"{fmt_tzs(tzs_v)} TZS"
        else:
            price_line_txt = f"<b>${unit_usdt:.2f}</b>{tzs_part}"
            btn_price_txt = f"${unit_usdt:.2f}"
        lines.append(
            f"• <b>{esc(pname)}</b> — {price_line_txt}{fl_tag} ({st_badge})"
        )
        if uname and (stock > 0 or is_unlimited) and len(rows) < 10:
            rows.append([
                InlineKeyboardButton(
                    text=f"🛒 {pname[:24]} ({btn_price_txt})",
                    url=f"https://t.me/{uname}?start=p_{pid}" + (f"_c_{ch_tag}" if ch_tag else ""),
                )
            ])

    if uname:
        open_lbl = "🛍️ Fungua Duka Zima" if sw else "🛍️ Open Full Store / Fungua Duka"
        rows.append([InlineKeyboardButton(text=open_lbl, url=f"https://t.me/{uname}?start=shop" + (f"_c_{ch_tag}" if ch_tag else ""))])

    scope_tag = f" ({esc(cat_filter)})" if cat_filter else ""
    if sw:
        body = "\n".join(lines) if lines else "<i>Stoo mpya inaingia hivi punde — kaa tayari!</i>"
        text = (
            f"🏪 <b>{esc(settings.store_name)}{scope_tag} — Stoo &amp; Bei za Sasa</b>\n\n"
            f"{flash_banner}"
            f"<blockquote>{body}</blockquote>\n\n"
            f"⚡ <i>Utoaji wa Papo Hapo · Imesasishwa: {esc(now_str)}</i>"
        )
    else:
        body = "\n".join(lines) if lines else "<i>New stock arriving soon — stay tuned!</i>"
        text = (
            f"🏪 <b>{esc(settings.store_name)}{scope_tag} — Live Stock &amp; Prices</b>\n\n"
            f"{flash_banner}"
            f"<blockquote>{body}</blockquote>\n\n"
            f"⚡ <i>Instant Automated Delivery · Updated: {esc(now_str)}</i>"
        )
    return text, InlineKeyboardMarkup(rows)


async def _refresh_one_channel(
    bot, db: Database, settings: Settings, uname: str, ch: dict[str, Any], *, force_new: bool = False
) -> dict[str, Any]:
    chat_ref = _parse_chat_ref(ch["chat_id"])
    text, kb = await build_channel_board(
        db, settings, uname, lang=ch["lang"], show_tzs=ch["show_tzs"],
        price_mode=ch.get("price_mode"), scope=ch["scope"],
        ch_tag=channel_tag_for(ch["chat_id"]),
    )
    mid = int(ch.get("msg_id") or 0)
    if mid > 0 and not force_new:
        try:
            await bot.edit_message_text(
                chat_id=chat_ref,
                message_id=mid,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return {"ok": True, "action": "edited", "message_id": mid}
        except BadRequest as exc:
            if "Message is not modified" in str(exc):
                return {"ok": True, "action": "unchanged", "message_id": mid}
            logger.warning("Channel board edit failed for %s (%s); reposting...", ch["chat_id"], exc)
        except TelegramError as exc:
            logger.warning("Channel board edit failed for %s: %s", ch["chat_id"], exc)
            return {"ok": False, "reason": str(exc)}

    try:
        sent = await bot.send_message(
            chat_id=chat_ref,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        new_mid = int(sent.message_id)
        ch["msg_id"] = new_mid
        if hasattr(bot, "pin_chat_message"):
            try:
                await bot.pin_chat_message(chat_id=chat_ref, message_id=new_mid, disable_notification=True)
            except TelegramError:
                pass
        return {"ok": True, "action": "posted", "message_id": new_mid}
    except TelegramError as exc:
        logger.warning("Channel board post failed for %s: %s", ch["chat_id"], exc)
        return {"ok": False, "reason": str(exc)}


async def refresh_channel_board(
    bot,
    db: Database,
    settings: Settings,
    *,
    force_new: bool = False,
    target_chat_id: str | None = None,
) -> dict[str, Any]:
    """Update all configured pinned Channel Stock & Price Boards (or one target_chat_id)."""
    channels = await load_bound_channels(db)
    if not channels:
        return {"ok": False, "reason": "not_configured"}
    uname = await _get_bot_username(bot)

    ok_cnt = 0
    first_action = ""
    first_mid = 0
    last_err = ""
    targets = [c for c in channels if not target_chat_id or c["chat_id"].lower() == target_chat_id.lower()]
    if not targets:
        return {"ok": False, "reason": "not_found"}

    for ch in targets:
        res = await _refresh_one_channel(bot, db, settings, uname, ch, force_new=force_new)
        if res.get("ok"):
            ok_cnt += 1
            if not first_action:
                first_action = str(res.get("action") or "edited")
                first_mid = int(res.get("message_id") or 0)
        else:
            last_err = str(res.get("reason") or "failed")

    await save_bound_channels(db, channels)
    if ok_cnt > 0:
        await db.set_setting("channel_board_last_ts", str(int(time.time())))
        return {
            "ok": True,
            "action": first_action,
            "message_id": first_mid,
            "updated": ok_cnt,
            "total": len(targets),
        }
    return {"ok": False, "reason": last_err or "failed", "updated": 0, "total": len(targets)}


async def check_welcome_channel_gate(
    bot, db: Database, user_id: int
) -> tuple[bool, str | None, str]:
    """Optional Channel-Join Gate for free Welcome Gifts ONLY.
    Returns (allowed, join_url, channel_label). Fails open if bot lacks channel admin permission."""
    req = (await db.get_setting("welcome_require_channel", "0")).strip().lower() in ("1", "true", "on", "yes")
    if not req:
        return True, None, ""
    ch = (await db.get_setting("welcome_channel_id", "")).strip()
    if not ch:
        channels = await load_bound_channels(db)
        ch = channels[0]["chat_id"] if channels else ""
    if not ch:
        return True, None, ""
    ch_ref = _parse_chat_ref(ch)
    invite = (await db.get_setting("welcome_channel_url", "")).strip()
    join_url = _channel_join_url(ch, invite)
    try:
        member = await bot.get_chat_member(chat_id=ch_ref, user_id=int(user_id))
        status = str(getattr(member, "status", "")).lower()
        is_member = bool(getattr(member, "is_member", False))
        if status in ("member", "administrator", "creator") or (status == "restricted" and is_member):
            return True, join_url, ch
        if status in ("left", "kicked", "restricted"):
            return False, join_url, ch
        return True, join_url, ch
    except TelegramError as exc:
        logger.warning("Welcome channel gate check skipped (%s): %s", ch, exc)
        return True, join_url, ch


async def bind_board_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/bind_board <@channel | -100id | refresh | off> — Owner-only Live Channel Stock Board manager."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    if not await check_tfa_gate_msg(msg, user, context):
        return

    args = context.args or []
    if not args:
        txt, kb = await _render_channel_hub(db, settings)
        await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    sub = args[0].strip()
    low = sub.lower()
    if low == "off":
        await save_bound_channels(db, [])
        await record_audit(db, settings, user, "CHANNEL_BOARD", "OFF")
        await msg.reply_text("✅ Live Channel Boards zote zimezimwa.")
        return
    if low == "refresh":
        res = await refresh_channel_board(context.bot, db, settings, force_new=False)
        if res.get("ok"):
            await msg.reply_text(f"✅ Boards zimesasishwa ({res.get('updated')}/{res.get('total')}, msg #{res.get('message_id')}).")
        else:
            await msg.reply_text(f"⚠️ Imeshindwa kusasisha board: <code>{esc(res.get('reason'))}</code>", parse_mode=ParseMode.HTML)
        return

    target = _parse_channel_target(sub)
    if not target or not (target.startswith("@") or _INT_ID_RE.match(target)):
        await msg.reply_text("⚠️ Weka <code>@ChannelUsername</code> au Channel ID (mf. <code>-1001234567890</code>).", parse_mode=ParseMode.HTML)
        return
    res = await _add_or_rebind_channel(context.bot, db, settings, target)
    if not res.get("ok"):
        await msg.reply_text(
            f"⚠️ Imeshindwa kuchapisha kwenye <code>{esc(target)}</code>: <code>{esc(res.get('reason'))}</code>\n"
            "Hakikisha bot ni <b>Administrator</b> kwenye channel yenye ruhusa ya Post, Edit &amp; Pin.",
            parse_mode=ParseMode.HTML,
        )
        return
    await record_audit(db, settings, user, "CHANNEL_BOARD", f"bound={target} msg={res.get('message_id')}")
    await msg.reply_text(
        f"✅ <b>Live Stock Board Imeunganishwa na Kubandikwa!</b>\n"
        f"Channel: <code>{esc(target)}</code> (Msg #{res.get('message_id')})\n"
        "<i>Unaweza kuongeza channels nyingine kupitia /admin → Promo &amp; Growth → Channel Hub.</i>",
        parse_mode=ParseMode.HTML,
    )


async def gift_channel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gift_channel <@channel | -100id [invite_url] | off> — Owner-only Channel-Join Gate for free Welcome Gifts."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    if not await check_tfa_gate_msg(msg, user, context):
        return

    args = context.args or []
    cur_on = (await db.get_setting("welcome_require_channel", "0")) == "1"
    cur_ch = (await db.get_setting("welcome_channel_id", "")).strip() or (await db.get_setting("channel_board_chat_id", "")).strip()
    if not args:
        await msg.reply_text(
            "📣 <b>Welcome Gift Channel-Join Gate</b>\n\n"
            f"<blockquote>Status: <b>{'🟢 ON' if cur_on else '🔴 OFF'}</b>\n"
            f"Channel: <code>{esc(cur_ch or 'Haijawekwa')}</code>\n\n"
            "<b>Amri:</b>\n"
            "• <code>/gift_channel @ChannelYako</code> — Washa sharti la kujiunga channel kwa zawadi ya bure\n"
            "• <code>/gift_channel -100123456 https://t.me/+InviteLink</code> — Kwa private channel\n"
            "• <code>/gift_channel off</code> — Zima sharti</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    if args[0].strip().lower() == "off":
        await db.set_setting("welcome_require_channel", "0")
        await record_audit(db, settings, user, "GIFT_CHANNEL_GATE", "OFF")
        await msg.reply_text("✅ Sharti la kujiunga Channel kwa Welcome Gift limezimwa.")
        return

    ch = _parse_channel_target(args[0])
    inv = args[1].strip() if len(args) > 1 else ""
    if not ch or not (ch.startswith("@") or _INT_ID_RE.match(ch)):
        await msg.reply_text("⚠️ Weka <code>@ChannelUsername</code> au Channel ID.", parse_mode=ParseMode.HTML)
        return
    await db.set_setting("welcome_channel_id", ch)
    await db.set_setting("welcome_channel_url", inv[:200] if inv else "")
    await db.set_setting("welcome_require_channel", "1")
    await record_audit(db, settings, user, "GIFT_CHANNEL_GATE", f"ON:{ch}")
    await msg.reply_text(
        f"✅ <b>Welcome Gift Channel Gate IMEWASHWA!</b>\n"
        f"Channel: <code>{esc(ch)}</code>\n"
        "<i>Wateja wa zawadi ya bure pekee wataombwa kujiunga na channel kabla ya kukomboa (wanunuzi wa pesa hawasumbuliwi).</i>",
        parse_mode=ParseMode.HTML,
    )


async def _add_or_rebind_channel(bot, db: Database, settings: Settings, target: str) -> dict[str, Any]:
    channels = await load_bound_channels(db)
    existing = next((c for c in channels if c["chat_id"].lower() == target.lower()), None)
    if existing is None:
        if len(channels) >= MAX_CHANNELS:
            return {"ok": False, "reason": f"Kikomo ni channels {MAX_CHANNELS}. Ondoa moja kwanza."}
        entry = {"chat_id": target, "msg_id": 0, "lang": "en", "show_tzs": True, "price_mode": "both", "scope": "ALL"}
        channels.append(entry)
    else:
        entry = existing
        entry["msg_id"] = 0

    uname = await _get_bot_username(bot)
    res = await _refresh_one_channel(bot, db, settings, uname, entry, force_new=True)
    if not res.get("ok"):
        return res
    await save_bound_channels(db, channels)
    await db.set_setting("channel_board_last_ts", str(int(time.time())))
    return res


# ==============================================================================
# INSTANT REFRESH, ANONYMOUS SOCIAL PROOF, ANNOUNCEMENTS & AUTO-EXPIRE FLASH
# ==============================================================================

async def maybe_refresh_channel_board_debounced(
    bot, db: Database, settings: Settings, *, min_gap_s: float = 15.0
) -> bool:
    """Refresh all pinned Channel Boards immediately on sales/restocks/flash sales (debounced)."""
    global _LAST_INSTANT_BOARD_REFRESH
    try:
        channels = await load_bound_channels(db)
        if not channels:
            return False
        now_m = time.monotonic()
        if min_gap_s > 0 and _LAST_INSTANT_BOARD_REFRESH > 0 and (now_m - _LAST_INSTANT_BOARD_REFRESH) < min_gap_s:
            return False
        _LAST_INSTANT_BOARD_REFRESH = now_m
        res = await refresh_channel_board(bot, db, settings, force_new=False)
        return bool(res.get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Debounced channel board refresh skipped: %s", exc)
        return False


async def post_channel_social_proof(
    bot,
    db: Database,
    settings: Settings,
    order: dict[str, Any],
    remaining_stock: int,
    *,
    min_gap_s: float = 45.0,
) -> bool:
    """Post an anonymous live-sale social proof card to matching bound channels (zero buyer PII)."""
    global _LAST_SOCIAL_PROOF_TS
    try:
        if (await db.get_setting("channel_social_proof", "0")) != "1":
            return False
        if order.get("payment_method") == "REDEEM":
            return False
        channels = await load_bound_channels(db)
        if not channels:
            return False
        now_m = time.monotonic()
        if min_gap_s > 0 and _LAST_SOCIAL_PROOF_TS > 0 and (now_m - _LAST_SOCIAL_PROOF_TS) < min_gap_s:
            return False

        pid = int(order.get("product_id") or 0)
        prod = await db.get_product(pid) if pid > 0 else None
        p_cat = (prod.get("category") if prod else None) or "Global"
        pname = esc(str(order.get("product_name_snapshot") or "Digital Plan")[:80])
        is_manual = (order.get("fulfillment_mode") or "AUTO") == "MANUAL"
        uname = await _get_bot_username(bot)

        sent_any = False
        for ch in channels:
            if not ch.get("social_proof", True):
                continue
            sc = (ch.get("scope") or "ALL").strip()
            if sc.upper() != "ALL" and sc.lower() != p_cat.strip().lower():
                continue
            sw = ch.get("lang") == "sw"
            if is_manual:
                stock_line = "🟢 Inapatikana (Agiza Sasa)" if sw else "🟢 Available (Order Now)"
            elif int(remaining_stock) > 0:
                stock_line = f"📦 Stoo iliyobaki: <b>{int(remaining_stock)}</b>" if sw else f"📦 Stock left: <b>{int(remaining_stock)}</b>"
            else:
                stock_line = "⛔ Stoo imeisha — inapakiwa upya hivi punde!" if sw else "⛔ Sold out — restocking soon!"
            c_tag_sp = channel_tag_for(ch["chat_id"])
            kb = (
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton(text=("🛒 Nunua Sasa" if sw else "🛒 Buy Now"), url=f"https://t.me/{uname}?start=p_{pid}_c_{c_tag_sp}")]]
                )
                if uname and pid > 0
                else None
            )
            txt = (
                "⚡ <b>Mauzo ya Papo Hapo (Verified Delivery)</b>\n\n"
                f"<blockquote>📦 <b>Bidhaa:</b> {pname}\n"
                f"✅ <b>Hali:</b> Imewasilishwa kiotomatiki\n"
                f"{stock_line}</blockquote>"
                if sw
                else "⚡ <b>Instant Verified Delivery</b>\n\n"
                f"<blockquote>📦 <b>Product:</b> {pname}\n"
                f"✅ <b>Status:</b> Delivered automatically\n"
                f"{stock_line}</blockquote>"
            )
            try:
                await bot.send_message(
                    chat_id=_parse_chat_ref(ch["chat_id"]),
                    text=txt,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                sent_any = True
            except TelegramError:
                pass
        if sent_any:
            _LAST_SOCIAL_PROOF_TS = now_m
        return sent_any
    except Exception as exc:  # noqa: BLE001
        logger.debug("Channel social proof post skipped: %s", exc)
        return False


async def maybe_notify_channel_on_sale(
    bot, db: Database, settings: Settings, order: dict[str, Any], remaining_stock: int
) -> None:
    """Run debounced Channel Board refresh + optional Anonymous Social Proof after a completed sale."""
    try:
        channels = await load_bound_channels(db)
        if not channels:
            return
        await maybe_refresh_channel_board_debounced(bot, db, settings, min_gap_s=15.0)
        await post_channel_social_proof(bot, db, settings, order, remaining_stock, min_gap_s=45.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Channel sale notification skipped: %s", exc)


async def _load_flash_posts(db: Database) -> list[dict[str, Any]]:
    raw = (await db.get_setting("channel_flash_msgs_json", "")).strip()
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        return [x for x in arr if isinstance(x, dict) and x.get("chat_id") and x.get("message_id")] if isinstance(arr, list) else []
    except (ValueError, TypeError):
        return []


async def _save_flash_posts(db: Database, items: list[dict[str, Any]]) -> None:
    await db.set_setting("channel_flash_msgs_json", json.dumps(items[-25:], separators=(",", ":")) if items else "")


async def announce_flash_sale_to_channel(bot, db: Database, settings: Settings) -> dict[str, Any]:
    """Post localized Flash Sale alerts to all bound channels & track message IDs for auto-expire."""
    from app.pricing import format_flash_scope

    channels = await load_bound_channels(db)
    if not channels:
        return {"ok": False, "reason": "Channel haijawekwa bado."}
    cfg = await db.get_flash_sale()
    now_s = int(time.time())
    if not cfg or not cfg.get("active") or int(cfg["end_ts"]) <= now_s:
        return {"ok": False, "reason": "Hakuna Flash Sale iliyo hai kwa sasa."}

    pct = int(cfg["pct"])
    end_ts = int(cfg["end_ts"])
    rem_h = max(1, (end_ts - now_s) // 3600)
    scope = str(cfg.get("scope") or "ALL")
    scope_lbl = format_flash_scope(scope)
    uname = await _get_bot_username(bot)

    start_arg = "shop"
    if scope.upper().startswith("PROD:"):
        pid_s = scope.split(":", 1)[1].strip().lstrip("#")
        if pid_s.isdigit():
            start_arg = f"p_{pid_s}"

    tracked = await _load_flash_posts(db)
    sent_cnt = 0
    last_err = ""
    for ch in channels:
        sw = ch.get("lang") == "sw"
        c_tag_fl = channel_tag_for(ch["chat_id"])
        kb = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton(
                    text=(f"⚡ Pata Punguzo -{pct}% Sasa!" if sw else f"⚡ Grab -{pct}% OFF Now!"),
                    url=f"https://t.me/{uname}?start={start_arg}_c_{c_tag_fl}",
                )]]
            )
            if uname
            else None
        )
        _sw_fl_tail = (
            "Bei zimeshapunguzwa kiotomatiki (Lipa Namba TZS). Wahi kabla muda haujaisha!</blockquote>"
            if _resolve_price_mode(ch.get("price_mode"), ch.get("show_tzs", True)) == "tzs_only"
            else "Bei zimeshapunguzwa kiotomatiki (USDT, Wallet &amp; Lipa Namba TZS). Wahi kabla muda haujaisha!</blockquote>"
        )
        txt = (
            f"🔥⚡ <b>FLASH SALE LIVE — PUNGUZO LA {pct}%!</b> ⚡🔥\n\n"
            "<blockquote>"
            f"🏷️ <b>Ofa:</b> <b>-{pct}% OFF</b>\n"
            f"🎯 <b>Inahusu:</b> {esc(scope_lbl)}\n"
            f"⏳ <b>Muda uliobaki:</b> ~saa {rem_h}\n\n"
            f"{_sw_fl_tail}"
            if sw
            else f"🔥⚡ <b>FLASH SALE LIVE — {pct}% OFF!</b> ⚡🔥\n\n"
            "<blockquote>"
            f"🏷️ <b>Discount:</b> <b>-{pct}% OFF</b>\n"
            f"🎯 <b>Applies to:</b> {esc(scope_lbl)}\n"
            f"⏳ <b>Time remaining:</b> ~{rem_h}h\n\n"
            "Prices are discounted automatically at checkout. Grab yours before the timer runs out!</blockquote>"
        )
        try:
            sent = await bot.send_message(
                chat_id=_parse_chat_ref(ch["chat_id"]),
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            sent_cnt += 1
            if getattr(sent, "message_id", None):
                tracked.append({
                    "chat_id": ch["chat_id"],
                    "message_id": int(sent.message_id),
                    "end_ts": end_ts,
                    "lang": ch.get("lang", "en"),
                })
        except TelegramError as exc:
            last_err = str(exc)

    if sent_cnt > 0:
        await _save_flash_posts(db, tracked)
        await maybe_refresh_channel_board_debounced(bot, db, settings, min_gap_s=0.0)
        return {"ok": True, "sent": sent_cnt, "total": len(channels)}
    return {"ok": False, "reason": last_err or "failed"}


async def expire_flash_sale_channel_posts(
    bot, db: Database, settings: Settings, *, force: bool = False
) -> int:
    """Automatically edit ended Flash Sale channel announcements so subscribers never click dead offers."""
    tracked = await _load_flash_posts(db)
    if not tracked:
        return 0
    now_s = int(time.time())
    cfg = await db.get_flash_sale()
    active_now = bool(cfg and cfg.get("active") and int(cfg["start_ts"]) <= now_s < int(cfg["end_ts"]))
    uname = await _get_bot_username(bot)

    remaining: list[dict[str, Any]] = []
    expired_cnt = 0
    for item in tracked:
        end_ts = int(item.get("end_ts") or 0)
        is_due = force or (not active_now) or (now_s >= end_ts)
        if not is_due:
            remaining.append(item)
            continue
        sw = item.get("lang") == "sw"
        txt = (
            "⌛ <b>Ofa ya Flash Sale Imeisha!</b>\n\n"
            "<blockquote>Bei zimerudi za kawaida. Angalia ubao wetu uliobandikwa au fungua duka kuona vifurushi vilivyopo 👇</blockquote>"
            if sw
            else "⌛ <b>Flash Sale Ended!</b>\n\n"
            "<blockquote>Prices have returned to normal. Check our pinned stock board or open the store below 👇</blockquote>"
        )
        kb = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton(text=("🛍️ Fungua Duka" if sw else "🛍️ Open Store"), url=f"https://t.me/{uname}?start=shop")]]
            )
            if uname
            else None
        )
        try:
            await bot.edit_message_text(
                chat_id=_parse_chat_ref(str(item["chat_id"])),
                message_id=int(item["message_id"]),
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            expired_cnt += 1
        except BadRequest as exc:
            low = str(exc).lower()
            if "not modified" in low or "not found" in low or "can't be edited" in low:
                expired_cnt += 1
            else:
                remaining.append(item)
        except TelegramError:
            remaining.append(item)

    if len(remaining) != len(tracked):
        await _save_flash_posts(db, remaining)
    return expired_cnt


async def announce_restock_to_channel(
    bot, db: Database, settings: Settings, product_id: int, added_count: int = 0
) -> dict[str, Any]:
    """Post a fresh restock alert for a product to all matching bound channels."""
    channels = await load_bound_channels(db)
    if not channels:
        return {"ok": False, "reason": "Channel haijawekwa bado."}
    prod = await db.get_product(int(product_id))
    if not prod or not prod["is_active"]:
        return {"ok": False, "reason": "Bidhaa haipo au imefichwa."}

    p_cat = (prod.get("category") or "Global").strip()
    stock = int(prod.get("stock_count") or 0)
    has_selcom = any(m in settings.enabled_payment_methods() for m in (SELCOM, "DALIPAY"))
    need_rs_tzs = has_selcom or bool(prod.get("local_price_only")) or any(
        _resolve_price_mode(c.get("price_mode"), c.get("show_tzs", True)) == "tzs_only" for c in channels
    )
    rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if need_rs_tzs else settings.usdt_to_tzs_rate
    fixed = await db.get_product_tzs_price(int(product_id)) if need_rs_tzs else None
    tzs_v = compute_tzs_amount(prod["price_usdt"], rate, fixed) if need_rs_tzs else 0
    uname = await _get_bot_username(bot)

    sent_cnt = 0
    last_err = ""
    for ch in channels:
        sc = (ch.get("scope") or "ALL").strip()
        if sc.upper() != "ALL" and sc.lower() != p_cat.lower():
            continue
        sw = ch.get("lang") == "sw"
        pname = (prod["name_sw"] if sw else prod["name_en"]) or prod["name_en"]
        ch_pm = _resolve_price_mode(ch.get("price_mode"), ch.get("show_tzs", True))
        if (prod.get("local_price_only") or ch_pm == "tzs_only") and tzs_v > 0:
            price_line = f"<b>{fmt_tzs(tzs_v)} TZS</b>"
        else:
            price_line = f"<b>${esc(prod['price_usdt'])} USDT</b>"
            if has_selcom and ch_pm == "both" and tzs_v > 0:
                price_line += f" / <b>{fmt_tzs(tzs_v)} TZS</b>"
        c_tag_rs = channel_tag_for(ch["chat_id"])
        kb = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton(
                    text=(f"🛒 Nunua {pname[:22]} Sasa" if sw else f"🛒 Buy {pname[:22]} Now"),
                    url=f"https://t.me/{uname}?start=p_{product_id}_c_{c_tag_rs}",
                )]]
            )
            if uname
            else None
        )
        add_note = f" (+{int(added_count)} {'mpya' if sw else 'new'})" if int(added_count) > 0 else ""
        txt = (
            f"🆕📦 <b>STOO MPYA IMEINGIA!{add_note}</b>\n\n"
            "<blockquote>"
            f"🌐 <b>Bidhaa:</b> {esc(pname)}\n"
            f"💵 <b>Bei:</b> {price_line}\n"
            f"🎟️ <b>Zilizopo sasa:</b> <b>{stock}</b> tayari kwa utoaji wa papo hapo ⚡"
            "</blockquote>"
            if sw
            else f"🆕📦 <b>FRESH STOCK ARRIVED!{add_note}</b>\n\n"
            "<blockquote>"
            f"🌐 <b>Product:</b> {esc(pname)}\n"
            f"💵 <b>Price:</b> {price_line}\n"
            f"🎟️ <b>Available now:</b> <b>{stock}</b> ready for instant delivery ⚡"
            "</blockquote>"
        )
        try:
            await bot.send_message(
                chat_id=_parse_chat_ref(ch["chat_id"]),
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            sent_cnt += 1
        except TelegramError as exc:
            last_err = str(exc)

    if sent_cnt > 0:
        await maybe_refresh_channel_board_debounced(bot, db, settings, min_gap_s=0.0)
        return {"ok": True, "sent": sent_cnt}
    return {"ok": False, "reason": last_err or "Hakuna channel inayolingana na kategoria ya bidhaa hii."}


# ==============================================================================
# OWNER MULTI-CHANNEL HUB UI (cb:*)
# ==============================================================================

async def _render_channel_hub(db: Database, settings: Settings) -> tuple[str, InlineKeyboardMarkup]:
    from app.button_style import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM, make_button as _mb

    channels = await load_bound_channels(db)
    gift_on = (await db.get_setting("welcome_require_channel", "0")).strip().lower() in ("1", "true", "on", "yes")
    gift_ch = (await db.get_setting("welcome_channel_id", "")).strip() or (channels[0]["chat_id"] if channels else "")
    sp_on = (await db.get_setting("channel_social_proof", "0")) == "1"
    fl_cfg = await db.get_flash_sale()
    has_fl = bool(fl_cfg and fl_cfg.get("active") and int(fl_cfg["end_ts"]) > int(time.time()))

    if channels:
        ch_lines = []
        for idx, c in enumerate(channels, start=1):
            lg_tag = "🇹🇿 SW" if c["lang"] == "sw" else "🇬🇧 EN"
            _pm = _resolve_price_mode(c.get("price_mode"), c.get("show_tzs", True))
            tzs_tag = "TZS Pekee" if _pm == "tzs_only" else ("TZS+USDT" if _pm == "both" else "USDT")
            sp_ic = "🔥" if c.get("social_proof", True) else "🔕"
            sc_tag = c["scope"]
            ch_lines.append(f"{idx}. <code>{esc(c['chat_id'])}</code> · {lg_tag} · {tzs_tag} · {sp_ic} · {esc(sc_tag)}")
        board_block = "\n".join(ch_lines)
    else:
        board_block = "<i>Bado hujaunganisha channel yoyote. Bonyeza ➕ Ongeza Channel hapa chini.</i>"

    gate_st = f"🟢 ON (<code>{esc(gift_ch or '-')}</code>)" if gift_on else f"🔴 OFF ({esc(gift_ch or 'Haijawekwa')})"
    sp_st = "🟢 ON (Bila majina)" if sp_on else "🔴 OFF"

    txt = (
        f"📣 <b>Channels &amp; Groups Hub ({len(channels)}/{MAX_CHANNELS})</b>\n\n"
        f"<blockquote><b>📌 Channels / Groups Zilizounganishwa:</b>\n{board_block}\n\n"
        f"🎁 <b>Sharti la Zawadi ya Bure (Gift Gate):</b> {gate_st}\n"
        f"🔥 <b>Ushuhuda wa Mauzo (Social Proof):</b> {sp_st}\n\n"
        "💡 <i>Bonyeza jina la channel/group hapa chini kubadili lugha (SW/EN), TZS, kategoria au kuiondoa.</i></blockquote>"
    )
    rows: list[list[Any]] = [
        [_mb("📝 Tuma Tangazo lenye Kitufe (Post Builder)", "cb:post", "success")],
        [_SB(text="📊 Takwimu za Channels (Analytics)", callback_data="cb:stats")],
    ]
    for idx, c in enumerate(channels):
        lg = "SW" if c["lang"] == "sw" else "EN"
        rows.append([
            _SB(
                text=f"⚙️ {c['chat_id'][:22]} ({lg} · {c['scope'][:10]})",
                callback_data=f"cb:ch:{idx}",
            )
        ])
    rows.append([
        _SB(text=f"➕ Ongeza Channel/Group ({len(channels)}/{MAX_CHANNELS})", callback_data="cb:bind"),
        _SB(text="🔄 Sasisha Zote", callback_data="cb:ref"),
    ])
    rows.append([
        _SB(text="📌 Repost & Pin Zote", callback_data="cb:repost"),
        _SB(text="🔴 Zima Zote", callback_data="cb:off"),
    ])
    rows.append([
        _SB(text=f"🎁 Gift Gate: {'🟢 ON' if gift_on else '🔴 OFF'}", callback_data="cb:gtg"),
        _SB(text="🔗 Weka Gift Channel", callback_data="cb:gset"),
    ])
    rows.append([
        _SB(text=f"🔥 Social Proof: {'🟢 ON' if sp_on else '🔴 OFF'}", callback_data="cb:sp"),
        *([_SB(text="⚡ Tangaza Flash Sale", callback_data="cb:anfl")] if has_fl else []),
    ])
    rows.append([
        _SB(text="📖 Mwongozo Rahisi (Admin)", callback_data="cb:guide"),
        _SB(text="⬅️ Promo & Growth", callback_data="a:cat:promo"),
    ])
    return txt, _SM(rows)


async def _render_single_channel(channels: list[dict[str, Any]], idx: int) -> tuple[str, InlineKeyboardMarkup]:
    from app.button_style import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM, make_button as _mb

    ch = channels[idx]
    lg_lbl = "🇹🇿 Kiswahili (SW)" if ch["lang"] == "sw" else "🇬🇧 English (EN)"
    pm = _resolve_price_mode(ch.get("price_mode"), ch.get("show_tzs", True))
    if pm == "tzs_only":
        tzs_lbl = "🇹🇿 TZS Pekee (Bila USDT)"
        tzs_btn = "🇹🇿 Bei: TZS Pekee"
    elif pm == "both":
        tzs_lbl = "🟢 TZS + USDT"
        tzs_btn = "🇹🇿 Bei: TZS+USDT"
    else:
        tzs_lbl = "💵 USDT Pekee"
        tzs_btn = "💵 Bei: USDT"
    sp_on_ch = bool(ch.get("social_proof", True))
    sp_lbl = "🟢 ON (Inapokea Mauzo)" if sp_on_ch else "🔴 OFF (Haipokei)"
    txt = (
        f"⚙️ <b>Mipangilio ya Channel #{idx + 1}</b>\n\n"
        "<blockquote>"
        f"📢 <b>Channel:</b> <code>{esc(ch['chat_id'])}</code>\n"
        f"📌 <b>Board Msg ID:</b> <code>{ch.get('msg_id') or '-'}</code>\n"
        f"🌐 <b>Lugha ya Board/Posts:</b> <b>{lg_lbl}</b>\n"
        f"💰 <b>Muundo wa Bei:</b> <b>{tzs_lbl}</b>\n"
        f"🔥 <b>Social Proof:</b> <b>{sp_lbl}</b>\n"
        f"🎯 <b>Kategoria (Scope):</b> <b>{esc(ch['scope'])}</b>"
        "</blockquote>"
    )
    kb = _SM([
        [
            _SB(text=f"🌐 Badili Lugha ({'EN' if ch['lang'] == 'sw' else 'SW'})", callback_data=f"cb:chlg:{idx}"),
            _SB(text=tzs_btn, callback_data=f"cb:chtz:{idx}"),
        ],
        [
            _SB(text=f"🔥 Social Proof: {'🟢 ON' if sp_on_ch else '🔴 OFF'}", callback_data=f"cb:chsp:{idx}"),
            _SB(text=f"🎯 Scope ({ch['scope'][:12]})", callback_data=f"cb:chsc:{idx}"),
        ],
        [
            _SB(text="🔄 Sasisha Board Hii", callback_data=f"cb:chrf:{idx}"),
            _SB(text="📌 Repost & Pin Hii", callback_data=f"cb:chrp:{idx}"),
        ],
        [_mb("🗑️ Ondoa Channel Hii", f"cb:chrm:{idx}", "danger")],
        [_SB(text="⬅️ Multi-Channel Hub", callback_data="cb:home")],
    ])
    return txt, kb


async def _render_post_builder_targets(
    db: Database, channels: list[dict[str, Any]], selected_ch: str = "ALL", settings: Settings | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    from app.button_style import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM

    prods = await db.list_products(include_inactive=False)
    sel_lbl = f"📢 Channels Zote ({len(channels)})" if selected_ch == "ALL" else f"📢 {selected_ch}"
    sel_dests = channels if selected_ch == "ALL" else [c for c in channels if c["chat_id"].lower() == selected_ch.lower()]
    if sel_dests and all(_resolve_price_mode(c.get("price_mode"), c.get("show_tzs", True)) == "tzs_only" for c in sel_dests):
        preview_pm = "tzs_only"
    elif sel_dests and len(sel_dests) == 1:
        preview_pm = _resolve_price_mode(sel_dests[0].get("price_mode"), sel_dests[0].get("show_tzs", True))
    else:
        preview_pm = "both"
    preview_lang = sel_dests[0]["lang"] if (sel_dests and len(sel_dests) == 1) else "sw"
    fallback_rate = settings.usdt_to_tzs_rate if settings is not None else 2650
    rate = await db.get_tzs_rate(fallback_rate)
    tzs_overrides = await db.get_all_settings_prefix("tzs_price:")
    rows: list[list[Any]] = []
    if len(channels) > 1:
        ch_row: list[Any] = [
            _SB(text=("✅ Zote" if selected_ch == "ALL" else "📢 Zote"), callback_data="cb:pch:all")
        ]
        for idx, c in enumerate(channels[:4]):
            mark = "✅ " if selected_ch.lower() == c["chat_id"].lower() else ""
            ch_row.append(_SB(text=f"{mark}{c['chat_id'][:14]}", callback_data=f"cb:pch:{idx}"))
        rows.append(ch_row[:3])
        if len(ch_row) > 3:
            rows.append(ch_row[3:])

    rows.append([_SB(text="🛍️ Button: Fungua Duka Zima", callback_data="cb:ptgt:shop")])
    rows.append([_SB(text="📝 Post ya Kawaida (Bila Button)", callback_data="cb:ptgt:none")])
    for p in prods[:15]:
        raw_fx = tzs_overrides.get(f"tzs_price:{p['id']}", "")
        fixed = int(raw_fx) if raw_fx.isdigit() and int(raw_fx) > 0 else None
        tzs_v = compute_tzs_amount(p["price_usdt"], rate, fixed)
        btn_txt = _format_product_cta_label(p, lang=preview_lang, price_mode=preview_pm, tzs_v=tzs_v, with_buy_verb=False)
        rows.append([
            _SB(text=btn_txt, callback_data=f"cb:ptgt:{p['id']}")
        ])
    rows.append([_SB(text="⬅️ Multi-Channel Hub", callback_data="cb:home")])
    txt = (
        "📝 <b>Channel Post Builder — Hatua 1/2</b>\n\n"
        f"<blockquote>🎯 <b>Inakwenda:</b> <b>{esc(sel_lbl)}</b>\n\n"
        "Chagua channel (kama una zaidi ya 1) kisha bonyeza kitufe cha <b>🛒 Nunua Sasa</b> unachotaka chini ya posti yako:</blockquote>"
    )
    return txt, _SM(rows)


async def _safe_edit_cb(query, bot, chat_id: int, text: str, kb) -> None:
    try:
        await query.edit_message_text(
            text=text, parse_mode=ParseMode.HTML, reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramError:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))


async def channel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only Multi-Channel Hub callbacks (cb:*)."""
    from app.button_style import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM
    from app.handlers.admin import clear_all_admin_states
    from app.handlers.totp_admin import check_tfa_gate
    from app.keyboards import category_key

    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Use Channel Hub in private chat.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    chat_id = query.message.chat_id if query.message else user.id

    if data == "cb:stats":
        await query.answer()
        channels = await load_bound_channels(db)
        tag_to_name = {channel_tag_for(c["chat_id"]): c["chat_id"] for c in channels}
        rows_an = await db.get_channel_analytics(days=30)
        if not rows_an:
            body_an = (
                "<i>Bado hakuna takwimu zilizorekodiwa.</i>\n"
                "Sasisha Live Board (<b>🔄 Sasisha Zote</b>) au tuma posti kupitia <b>Post Builder</b> "
                "ili viungo vyako vianze kufuatilia clicks, wateja wapya na mauzo ya kila channel!"
            )
        else:
            lines_an = []
            for idx_a, r_a in enumerate(rows_an[:12], start=1):
                c_name = tag_to_name.get(r_a["channel_tag"], f"#{r_a['channel_tag']}")
                cl_tot = int(r_a["clicks_total"])
                cl_30 = int(r_a["clicks_period"])
                new_u = int(r_a["new_users"])
                p_ord = int(r_a["paid_orders"])
                conv = (100.0 * p_ord / cl_tot) if cl_tot > 0 else 0.0
                rev_parts = []
                if r_a["rev_usdt"] > 0:
                    rev_parts.append(f"${r_a['rev_usdt']:.2f}")
                if r_a["rev_tzs"] > 0:
                    rev_parts.append(f"{r_a['rev_tzs']:,} TZS")
                rev_s = " + ".join(rev_parts) if rev_parts else "$0.00"
                lines_an.append(
                    f"<b>{idx_a}. {esc(c_name)}</b>\n"
                    f"   👆 Clicks: <b>{cl_30}</b> (30d) · {cl_tot} jumla | 🆕 Wapya: <b>{new_u}</b>\n"
                    f"   ✅ Mauzo: <b>{p_ord}</b> ({conv:.1f}%) | 💰 <b>{esc(rev_s)}</b>"
                )
            body_an = "\n\n".join(lines_an)
        kb_an = _SM([
            [_SB(text="🔄 Onyesha Upya", callback_data="cb:stats")],
            [_SB(text="⬅️ Multi-Channel Hub", callback_data="cb:home")],
        ])
        await _safe_edit_cb(
            query,
            context.bot,
            chat_id,
            f"📊 <b>Channel Analytics (Siku 30 &amp; Jumla)</b>\n\n<blockquote>{body_an}</blockquote>",
            kb_an,
        )
        return

    if data in ("cb:home", "cb:cancel"):
        context.user_data.pop("channel_state", None)
        context.user_data.pop("channel_post_ch", None)
        await query.answer("Imeghairiwa" if data == "cb:cancel" else None)
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data == "cb:guide":
        await query.answer()
        guide_txt = (
            "📖 <b>Mwongozo Mweupe — Channels, Groups &amp; Support</b>\n\n"
            "<blockquote>"
            "<b>1️⃣ Kuunganisha Channel au Group (Hadi 6):</b>\n"
            "• Muongeze bot kama <b>Admin</b> (Post, Edit, Pin Messages).\n"
            "• Bonyeza <b>➕ Ongeza Channel/Group</b> kisha:\n"
            "  – Tuma <code>@Username</code> (kama ni public), AU\n"
            "  – <b>Forward posti yoyote</b> kutoka kwenye Channel yako, AU\n"
            "  – Tuma <code>/chatid</code> ndani ya Private Group upate ID (<code>-100...</code>) uibandike hapa.\n\n"
            "<b>2️⃣ Kazi za Vitufe:</b>\n"
            "• <b>⚙️ Jina la Channel:</b> Badili lugha (SW/EN), washa/zima bei za TZS, au chagua kategoria 1 pekee.\n"
            "• <b>📝 Post Builder:</b> Tuma picha/video/ujumbe wako na bot iuweke kitufe cha <b>🛒 Nunua Sasa</b>.\n"
            "• <b>🔥 Social Proof:</b> Kila mauzo yakikamilika, bot inatangaza bila kutaja jina la mteja.\n"
            "• <b>🎁 Gift Gate:</b> Wateja wa zawadi ya bure lazima wajiunge channel kwanza.\n"
            "• <b>⚡ Flash Sale:</b> Ikishaisha muda, tangazo lake kwenye channel linajisasisha kuwa <i>Ofa Imeisha</i>.\n\n"
            "<b>3️⃣ Amri za Group &amp; Faragha Yako:</b>\n"
            "• Wateja kwenye group wanaweza kutuma <code>/shop</code> kuona vifurushi na kununua DM.\n"
            "• Wateja hawaoni username yako binafsi — wanatumia <b>💬 Msaada (Live Support)</b> na <b>/inbox</b> ndani ya bot pekee."
            "</blockquote>"
        )
        await _safe_edit_cb(query, context.bot, chat_id, guide_txt, _SM([[_SB(text="⬅️ Rudi Channels & Groups Hub", callback_data="cb:home")]]))
        return

    if data.startswith("cb:ch:") and len(parts) > 2 and parts[2].isdigit():
        idx = int(parts[2])
        channels = await load_bound_channels(db)
        if not (0 <= idx < len(channels)):
            await query.answer("Channel not found.", show_alert=True)
            return
        await query.answer()
        txt, kb = await _render_single_channel(channels, idx)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    # Write / publish actions -> honor Owner 2FA if enabled
    if not await check_tfa_gate(query, user, context):
        return

    if data == "cb:ref":
        res = await refresh_channel_board(context.bot, db, settings, force_new=False)
        if res.get("ok"):
            await query.answer(f"✅ Boards {res.get('updated')}/{res.get('total')} zimesasishwa!")
        else:
            await query.answer(f"⚠️ {str(res.get('reason') or 'Failed')[:160]}", show_alert=True)
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    # ---- Per-channel config actions ----
    if data.startswith(("cb:chlg:", "cb:chtz:", "cb:chsp:", "cb:chsc:", "cb:chss:", "cb:chrf:", "cb:chrp:", "cb:chrm:")):
        act = parts[1]
        idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        channels = await load_bound_channels(db)
        if not (0 <= idx < len(channels)):
            await query.answer("Channel not found.", show_alert=True)
            return
        ch = channels[idx]

        if act == "chlg":
            ch["lang"] = "en" if ch["lang"] == "sw" else "sw"
            await save_bound_channels(db, channels)
            await refresh_channel_board(context.bot, db, settings, target_chat_id=ch["chat_id"])
            await query.answer(f"🌐 Lugha: {ch['lang'].upper()}")
            txt, kb = await _render_single_channel(channels, idx)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

        if act == "chtz":
            cur_pm = _resolve_price_mode(ch.get("price_mode"), ch.get("show_tzs", True))
            next_pm = {"both": "usdt_only", "usdt_only": "tzs_only", "tzs_only": "both"}[cur_pm]
            ch["price_mode"] = next_pm
            ch["show_tzs"] = next_pm != "usdt_only"
            await save_bound_channels(db, channels)
            await refresh_channel_board(context.bot, db, settings, target_chat_id=ch["chat_id"])
            toast = {"tzs_only": "🇹🇿 TZS Pekee", "both": "🟢 TZS + USDT", "usdt_only": "💵 USDT Pekee"}[next_pm]
            await query.answer(toast)
            txt, kb = await _render_single_channel(channels, idx)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

        if act == "chsp":
            ch["social_proof"] = not bool(ch.get("social_proof", True))
            await save_bound_channels(db, channels)
            await record_audit(db, settings, user, "CHANNEL_SOCIAL_PROOF_CH", ch["chat_id"], f"enabled={int(ch['social_proof'])}")
            await query.answer("🔥 Social Proof (Channel hii): ON" if ch["social_proof"] else "🔴 Social Proof (Channel hii): OFF")
            txt, kb = await _render_single_channel(channels, idx)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

        if act == "chsc":
            await query.answer()
            cats = await db.list_categories(include_inactive=False)
            rows_sc = [[_SB(text=("✅ 🌐 ALL (Bidhaa Zote)" if ch["scope"] == "ALL" else "🌐 ALL (Bidhaa Zote)"), callback_data=f"cb:chss:{idx}:all")]]
            for cname, cnt in cats[:20]:
                mk = "✅ " if ch["scope"].lower() == cname.lower() else ""
                rows_sc.append([_SB(text=f"{mk}🌍 {cname[:28]} ({cnt})", callback_data=f"cb:chss:{idx}:{category_key(cname)}")])
            rows_sc.append([_SB(text="⬅️ Rudi Channel", callback_data=f"cb:ch:{idx}")])
            await _safe_edit_cb(
                query, context.bot, chat_id,
                f"🎯 <b>Chagua Kategoria — <code>{esc(ch['chat_id'])}</code></b>\n\n"
                "<blockquote>Channel hii itaonyesha bidhaa za kategoria uliyochagua pekee (au ALL kwa zote):</blockquote>",
                _SM(rows_sc),
            )
            return

        if act == "chss" and len(parts) > 3:
            sel_k = parts[3]
            if sel_k == "all":
                ch["scope"] = "ALL"
            else:
                cats = await db.list_categories(include_inactive=False)
                by_h = {category_key(c): c for c, _ in cats}
                if sel_k in by_h:
                    ch["scope"] = by_h[sel_k]
            await save_bound_channels(db, channels)
            await refresh_channel_board(context.bot, db, settings, target_chat_id=ch["chat_id"])
            await query.answer(f"🎯 Scope: {ch['scope']}")
            txt, kb = await _render_single_channel(channels, idx)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

        if act in ("chrf", "chrp"):
            res = await refresh_channel_board(context.bot, db, settings, force_new=(act == "chrp"), target_chat_id=ch["chat_id"])
            if res.get("ok"):
                await query.answer(f"✅ {res.get('action')} (Msg #{res.get('message_id')})")
            else:
                await query.answer(f"⚠️ {str(res.get('reason') or 'Failed')[:160]}", show_alert=True)
            channels = await load_bound_channels(db)
            txt, kb = await _render_single_channel(channels, idx)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

        if act == "chrm":
            removed = channels.pop(idx)
            await save_bound_channels(db, channels)
            await record_audit(db, settings, user, "CHANNEL_REMOVE", removed["chat_id"])
            await query.answer(f"🗑️ {removed['chat_id']} imeondolewa.")
            txt, kb = await _render_channel_hub(db, settings)
            await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
            return

    if data == "cb:bind":
        channels = await load_bound_channels(db)
        if len(channels) >= MAX_CHANNELS:
            await query.answer(f"⚠️ Kikomo ni channels {MAX_CHANNELS}. Ondoa moja kwanza.", show_alert=True)
            return
        clear_all_admin_states(context)
        context.user_data["channel_state"] = {"action": "bind_board"}
        await query.answer()
        await _safe_edit_cb(
            query, context.bot, chat_id,
            f"➕ <b>Ongeza Channel / Group ({len(channels)}/{MAX_CHANNELS})</b>\n\n"
            "<blockquote>Tumia njia YOYOTE kati ya hizi 3 rahisi:\n"
            "1️⃣ <b>Public:</b> Tuma <code>@Username</code> (mf. <code>@GlobalEsimTZ</code>)\n"
            "2️⃣ <b>Private Channel:</b> <b>Forward</b> ujumbe wowote kutoka kwenye channel hiyo moja kwa moja hapa!\n"
            "3️⃣ <b>Private Group:</b> Tuma <code>/chatid</code> ndani ya group upate <code>-100...</code> kisha uibandike hapa.\n\n"
            "<i>Hakikisha bot ni Admin yenye ruhusa ya Post, Edit &amp; Pin.</i></blockquote>",
            _SM([[_SB(text="❌ Ghairi", callback_data="cb:cancel")]]),
        )
        return

    if data == "cb:repost":
        channels = await load_bound_channels(db)
        if not channels:
            await query.answer("⚠️ Ongeza Channel kwanza kupitia ➕ Ongeza Channel.", show_alert=True)
            return
        res = await refresh_channel_board(context.bot, db, settings, force_new=True)
        if res.get("ok"):
            await record_audit(db, settings, user, "CHANNEL_BOARD_REPOST", f"updated={res.get('updated')}/{res.get('total')}")
            await query.answer(f"📌 Boards {res.get('updated')}/{res.get('total')} zimebandikwa!")
        else:
            await query.answer(f"⚠️ {str(res.get('reason') or 'Failed')[:160]}", show_alert=True)
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data == "cb:off":
        await save_bound_channels(db, [])
        await record_audit(db, settings, user, "CHANNEL_BOARD", "OFF_ALL")
        await query.answer("🔴 Live Channel Boards zote zimezimwa.")
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data == "cb:gtg":
        channels = await load_bound_channels(db)
        ch_cfg = (await db.get_setting("welcome_channel_id", "")).strip() or (channels[0]["chat_id"] if channels else "")
        if not ch_cfg:
            await query.answer("⚠️ Weka Channel kwanza kupitia 🔗 Weka Gift Channel au ➕ Ongeza Channel.", show_alert=True)
            return
        cur_on = (await db.get_setting("welcome_require_channel", "0")).strip().lower() in ("1", "true", "on", "yes")
        new_val = "0" if cur_on else "1"
        await db.set_setting("welcome_require_channel", new_val)
        await record_audit(db, settings, user, "GIFT_CHANNEL_GATE", f"enabled={new_val}")
        await query.answer("🟢 Welcome Gift Gate: ON" if new_val == "1" else "🔴 Welcome Gift Gate: OFF")
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data == "cb:gset":
        clear_all_admin_states(context)
        context.user_data["channel_state"] = {"action": "set_gift_channel"}
        await query.answer()
        await _safe_edit_cb(
            query, context.bot, chat_id,
            "🎁 <b>Weka Channel ya Welcome Gift Gate</b>\n\n"
            "<blockquote>• Kwa public channel tuma: <code>@UsernameYaChannel</code>\n"
            "• Kwa private channel tuma: <code>-1001234567890 https://t.me/+InviteLink</code>\n\n"
            "<i>Wanunuzi wa pesa hawasumbuliwi — sharti hili ni kwa zawadi ya bure pekee.</i></blockquote>",
            _SM([[_SB(text="❌ Ghairi", callback_data="cb:cancel")]]),
        )
        return

    if data == "cb:sp":
        if not await load_bound_channels(db):
            await query.answer("⚠️ Ongeza Channel kwanza kabla ya kuwasha Social Proof.", show_alert=True)
            return
        cur_sp = (await db.get_setting("channel_social_proof", "0")) == "1"
        new_sp = "0" if cur_sp else "1"
        await db.set_setting("channel_social_proof", new_sp)
        await record_audit(db, settings, user, "CHANNEL_SOCIAL_PROOF", f"enabled={new_sp}")
        await query.answer("🔥 Live Social Proof: ON" if new_sp == "1" else "🔴 Live Social Proof: OFF")
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data == "cb:anfl":
        res = await announce_flash_sale_to_channel(context.bot, db, settings)
        if res.get("ok"):
            await record_audit(db, settings, user, "CHANNEL_ANNOUNCE_FLASH", f"sent={res.get('sent')}")
            await query.answer(f"⚡ Flash Sale imetangazwa kwenye channels {res.get('sent')}!", show_alert=True)
        else:
            await query.answer(f"⚠️ {str(res.get('reason') or 'Failed')[:160]}", show_alert=True)
        return

    if data.startswith("cb:anrs:"):
        pid_r = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        add_r = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        if pid_r <= 0:
            await query.answer()
            return
        res = await announce_restock_to_channel(context.bot, db, settings, pid_r, added_count=add_r)
        if res.get("ok"):
            await record_audit(db, settings, user, "CHANNEL_ANNOUNCE_RESTOCK", f"pid={pid_r} sent={res.get('sent')}")
            await query.answer(f"📣 Stoo mpya imetangazwa kwenye channels {res.get('sent')}!", show_alert=True)
        else:
            await query.answer(f"⚠️ {str(res.get('reason') or 'Failed')[:160]}", show_alert=True)
        return

    if data == "cb:post" or data.startswith("cb:pch:"):
        channels = await load_bound_channels(db)
        if not channels:
            await query.answer("⚠️ Ongeza Channel kwanza kupitia ➕ Ongeza Channel.", show_alert=True)
            return
        if data.startswith("cb:pch:"):
            sel_raw = parts[2] if len(parts) > 2 else "all"
            if sel_raw == "all":
                selected_ch = "ALL"
            elif sel_raw.isdigit() and 0 <= int(sel_raw) < len(channels):
                selected_ch = channels[int(sel_raw)]["chat_id"]
            else:
                selected_ch = "ALL"
            context.user_data["channel_post_ch"] = selected_ch
        else:
            selected_ch = "ALL"
            context.user_data["channel_post_ch"] = "ALL"
        await query.answer()
        txt, kb = await _render_post_builder_targets(db, channels, selected_ch=selected_ch, settings=settings)
        await _safe_edit_cb(query, context.bot, chat_id, txt, kb)
        return

    if data.startswith("cb:ptgt:"):
        tgt = data.split(":", 2)[2]
        post_ch = str(context.user_data.get("channel_post_ch") or "ALL")
        if tgt == "shop":
            btn_label = "🛍️ Fungua Duka / Open Store"
        elif tgt == "none":
            btn_label = "(Bila Button)"
        elif tgt.isdigit():
            pr = await db.get_product(int(tgt))
            if not pr:
                await query.answer("Bidhaa haikupatikana.", show_alert=True)
                return
            all_chs = await load_bound_channels(db)
            sel_chs = all_chs if post_ch == "ALL" else [c for c in all_chs if c["chat_id"].lower() == post_ch.lower()]
            if sel_chs and all(_resolve_price_mode(c.get("price_mode"), c.get("show_tzs", True)) == "tzs_only" for c in sel_chs):
                pm_p = "tzs_only"
            elif sel_chs and len(sel_chs) == 1:
                pm_p = _resolve_price_mode(sel_chs[0].get("price_mode"), sel_chs[0].get("show_tzs", True))
            else:
                pm_p = "both"
            lg_p = sel_chs[0]["lang"] if (sel_chs and len(sel_chs) == 1) else "sw"
            rate_p = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
            fixed_p = await db.get_product_tzs_price(int(pr["id"]))
            tzs_p = compute_tzs_amount(pr["price_usdt"], rate_p, fixed_p)
            btn_label = _format_product_cta_label(pr, lang=lg_p, price_mode=pm_p, tzs_v=tzs_p, with_buy_verb=True)
        else:
            await query.answer()
            return
        clear_all_admin_states(context)
        context.user_data["channel_state"] = {
            "action": "post_compose",
            "target": tgt,
            "btn_label": btn_label,
            "post_ch": post_ch,
        }
        await query.answer()
        await _safe_edit_cb(
            query, context.bot, chat_id,
            "✍️ <b>Channel Post Builder — Hatua 2/2</b>\n\n"
            f"<blockquote>📢 <b>Inakwenda:</b> <code>{esc(post_ch)}</code>\n"
            f"🔘 <b>Button:</b> {esc(btn_label)}\n\n"
            "Tuma ujumbe wako sasa: unaweza kutuma <b>maandishi</b>, <b>picha yenye maelezo</b>, "
            "<b>video</b>, au <b>faili</b>. Utaona kitufe cha kuthibitisha kabla haijachapishwa.</blockquote>",
            _SM([[_SB(text="❌ Ghairi", callback_data="cb:cancel")]]),
        )
        return

    if data == "cb:pgo":
        st = context.user_data.pop("channel_state", None)
        context.user_data.pop("channel_post_ch", None)
        if not isinstance(st, dict) or st.get("action") != "post_confirm":
            await query.answer("⚠️ Hakuna posti iliyo tayari. Anza upya.", show_alert=True)
            return
        channels = await load_bound_channels(db)
        if not channels:
            await query.answer("⚠️ Hakuna channel iliyounganishwa.", show_alert=True)
            return
        post_ch = str(st.get("post_ch") or "ALL")
        dests = channels if post_ch == "ALL" else [c for c in channels if c["chat_id"].lower() == post_ch.lower()]
        if not dests:
            await query.answer("⚠️ Channel iliyochaguliwa haipo tena.", show_alert=True)
            return
        uname = await _get_bot_username(context.bot)
        tgt = str(st.get("target") or "none")
        btn_lbl = str(st.get("btn_label") or "🛒 Nunua Sasa")

        pr_pub = await db.get_product(int(tgt)) if tgt.isdigit() else None
        tzs_pub = 0
        if pr_pub:
            rate_pub = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
            fixed_pub = await db.get_product_tzs_price(int(pr_pub["id"]))
            tzs_pub = compute_tzs_amount(pr_pub["price_usdt"], rate_pub, fixed_pub)
        sent_ok = 0
        last_err = ""
        for d in dests:
            c_tag_p = channel_tag_for(d["chat_id"])
            post_kb = None
            if tgt == "shop" and uname:
                shop_lbl = "🛍️ Fungua Duka" if d.get("lang") == "sw" else "🛍️ Open Store"
                post_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=shop_lbl, url=f"https://t.me/{uname}?start=shop_c_{c_tag_p}")]])
            elif tgt.isdigit() and uname:
                ch_btn_lbl = (
                    _format_product_cta_label(
                        pr_pub,
                        lang=d.get("lang", "sw"),
                        price_mode=_resolve_price_mode(d.get("price_mode"), d.get("show_tzs", True)),
                        tzs_v=tzs_pub,
                        with_buy_verb=True,
                    )
                    if pr_pub
                    else btn_lbl
                )
                post_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=ch_btn_lbl, url=f"https://t.me/{uname}?start=p_{tgt}_c_{c_tag_p}")]])
            try:
                await context.bot.copy_message(
                    chat_id=_parse_chat_ref(d["chat_id"]),
                    from_chat_id=int(st["from_chat_id"]),
                    message_id=int(st["src_message_id"]),
                    reply_markup=post_kb,
                )
                sent_ok += 1
            except TelegramError as exc:
                last_err = str(exc)
        if sent_ok <= 0:
            await query.answer(f"⚠️ Imeshindwa kuchapisha: {last_err[:140]}", show_alert=True)
            return
        await record_audit(db, settings, user, "CHANNEL_POST", f"target={tgt} dest={post_ch} sent={sent_ok}")
        await query.answer(f"🚀 Imeshachapishwa kwenye channels {sent_ok}!", show_alert=True)
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, f"✅ <b>Posti imechapishwa (channels {sent_ok}/{len(dests)})!</b>\n\n{txt}", kb)
        return

    if data.startswith("cb:psch:"):
        hrs_s = parts[2] if len(parts) > 2 else ""
        if not hrs_s.isdigit() or not (1 <= int(hrs_s) <= 168):
            await query.answer("Muda si sahihi.", show_alert=True)
            return
        st = context.user_data.pop("channel_state", None)
        context.user_data.pop("channel_post_ch", None)
        if not isinstance(st, dict) or st.get("action") != "post_confirm":
            await query.answer("⚠️ Hakuna posti iliyo tayari. Anza upya.", show_alert=True)
            return
        hrs = int(hrs_s)
        due_ts = int(time.time()) + hrs * 3600
        q_items = await _load_scheduled_posts(db)
        q_items.append({
            "due_ts": due_ts,
            "target": str(st.get("target") or "none"),
            "btn_label": str(st.get("btn_label") or "🛒 Nunua Sasa"),
            "post_ch": str(st.get("post_ch") or "ALL"),
            "from_chat_id": int(st["from_chat_id"]),
            "src_message_id": int(st["src_message_id"]),
        })
        await _save_scheduled_posts(db, q_items)
        await record_audit(db, settings, user, "CHANNEL_POST_SCHEDULE", f"+{hrs}h dest={st.get('post_ch')}")
        await query.answer(f"⏰ Imepangwa kuchapishwa baada ya saa {hrs}!", show_alert=True)
        txt, kb = await _render_channel_hub(db, settings)
        await _safe_edit_cb(query, context.bot, chat_id, f"⏰ <b>Posti imepangwa kuchapishwa baada ya saa {hrs}!</b>\n\n{txt}", kb)
        return

    await query.answer()


async def _load_scheduled_posts(db: Database) -> list[dict[str, Any]]:
    raw = (await db.get_setting("channel_sched_posts_json", "")).strip()
    if not raw:
        return []
    try:
        arr = json.loads(raw)
        return [x for x in arr if isinstance(x, dict) and x.get("due_ts") and x.get("src_message_id")] if isinstance(arr, list) else []
    except (ValueError, TypeError):
        return []


async def _save_scheduled_posts(db: Database, items: list[dict[str, Any]]) -> None:
    await db.set_setting("channel_sched_posts_json", json.dumps(items[-25:], separators=(",", ":")) if items else "")


async def publish_due_scheduled_posts(bot, db: Database, settings: Settings) -> int:
    """Auto-publish any due scheduled Channel Post Builder items (runs from lifecycle_maintenance_job)."""
    items = await _load_scheduled_posts(db)
    if not items:
        return 0
    now_s = int(time.time())
    channels = await load_bound_channels(db)
    uname = await _get_bot_username(bot)
    remaining: list[dict[str, Any]] = []
    published = 0
    for it in items:
        if int(it.get("due_ts") or 0) > now_s:
            remaining.append(it)
            continue
        post_ch = str(it.get("post_ch") or "ALL")
        dests = channels if post_ch == "ALL" else [c for c in channels if c["chat_id"].lower() == post_ch.lower()]
        tgt = str(it.get("target") or "none")
        btn_lbl = str(it.get("btn_label") or "🛒 Nunua Sasa")
        pr_sc = await db.get_product(int(tgt)) if tgt.isdigit() else None
        tzs_sc = 0
        if pr_sc:
            rate_sc = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
            fixed_sc = await db.get_product_tzs_price(int(pr_sc["id"]))
            tzs_sc = compute_tzs_amount(pr_sc["price_usdt"], rate_sc, fixed_sc)
        for d in dests:
            c_tag_p = channel_tag_for(d["chat_id"])
            post_kb = None
            if tgt == "shop" and uname:
                shop_lbl = "🛍️ Fungua Duka" if d.get("lang") == "sw" else "🛍️ Open Store"
                post_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=shop_lbl, url=f"https://t.me/{uname}?start=shop_c_{c_tag_p}")]])
            elif tgt.isdigit() and uname:
                ch_btn_lbl = (
                    _format_product_cta_label(
                        pr_sc,
                        lang=d.get("lang", "sw"),
                        price_mode=_resolve_price_mode(d.get("price_mode"), d.get("show_tzs", True)),
                        tzs_v=tzs_sc,
                        with_buy_verb=True,
                    )
                    if pr_sc
                    else btn_lbl
                )
                post_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=ch_btn_lbl, url=f"https://t.me/{uname}?start=p_{tgt}_c_{c_tag_p}")]])
            try:
                await bot.copy_message(
                    chat_id=_parse_chat_ref(d["chat_id"]),
                    from_chat_id=int(it["from_chat_id"]),
                    message_id=int(it["src_message_id"]),
                    reply_markup=post_kb,
                )
                published += 1
            except TelegramError as exc:
                logger.warning("Scheduled channel post failed for %s: %s", d["chat_id"], exc)
    if len(remaining) != len(items):
        await _save_scheduled_posts(db, remaining)
    return published


async def handle_channel_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process Owner inputs for Multi-Channel Hub (bind_board, set_gift_channel, post_compose)."""
    from app.button_style import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM, make_button as _mb

    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        context.user_data.pop("channel_state", None)
        return
    if not await check_tfa_gate_msg(msg, user, context):
        return

    st = context.user_data.get("channel_state")
    if not isinstance(st, dict):
        context.user_data.pop("channel_state", None)
        return
    action = st.get("action")

    if action == "bind_board":
        fwd = _extract_forwarded_chat_target(msg)
        raw = (msg.text or "").strip()
        target = fwd or _parse_channel_target(raw)
        if not target or not (target.startswith("@") or _INT_ID_RE.match(target)):
            await msg.reply_text(
                "⚠️ Tuma <code>@Username</code>, ID (<code>-1001234567890</code>), au <b>forward</b> ujumbe kutoka kwenye Channel yako.",
                parse_mode=ParseMode.HTML,
            )
            return
        res = await _add_or_rebind_channel(context.bot, db, settings, target)
        if not res.get("ok"):
            await msg.reply_text(
                f"⚠️ Imeshindwa kuchapisha kwenye <code>{esc(target)}</code>: <code>{esc(res.get('reason'))}</code>\n"
                "Hakikisha bot ni <b>Administrator</b> kwenye channel yenye ruhusa ya Post, Edit &amp; Pin.",
                parse_mode=ParseMode.HTML,
            )
            return
        context.user_data.pop("channel_state", None)
        await record_audit(db, settings, user, "CHANNEL_BOARD", f"bound={target} msg={res.get('message_id')}")
        txt, kb = await _render_channel_hub(db, settings)
        await msg.reply_text(
            f"✅ <b>Live Board Imeunganishwa &amp; Kubandikwa ({esc(target)})!</b>\n\n{txt}",
            parse_mode=ParseMode.HTML, reply_markup=kb,
        )
        return

    if action == "set_gift_channel":
        fwd = _extract_forwarded_chat_target(msg)
        parts = (msg.text or "").strip().split()
        ch = fwd or (_parse_channel_target(parts[0]) if parts else "")
        inv = (parts[0].strip() if (fwd and parts and parts[0].startswith("http")) else (parts[1].strip() if len(parts) > 1 else ""))
        if not ch or not (ch.startswith("@") or _INT_ID_RE.match(ch)):
            await msg.reply_text(
                "⚠️ Tuma <code>@ChannelUsername</code>, <code>-100ID https://t.me/+InviteLink</code>, au <b>forward</b> posti kutoka kwenye channel.",
                parse_mode=ParseMode.HTML,
            )
            return
        await db.set_setting("welcome_channel_id", ch)
        await db.set_setting("welcome_channel_url", inv[:200] if inv else "")
        await db.set_setting("welcome_require_channel", "1")
        context.user_data.pop("channel_state", None)
        await record_audit(db, settings, user, "GIFT_CHANNEL_GATE", f"ON:{ch}")
        txt, kb = await _render_channel_hub(db, settings)
        await msg.reply_text(
            f"✅ <b>Welcome Gift Gate IMEWASHWA ({esc(ch)})!</b>\n\n{txt}",
            parse_mode=ParseMode.HTML, reply_markup=kb,
        )
        return

    if action == "post_compose":
        post_ch = str(st.get("post_ch") or "ALL")
        channels = await load_bound_channels(db)
        dest_lbl = f"Channels Zote ({len(channels)})" if post_ch == "ALL" else post_ch
        context.user_data["channel_state"] = {
            "action": "post_confirm",
            "target": st.get("target", "none"),
            "btn_label": st.get("btn_label", "🛒 Nunua Sasa"),
            "post_ch": post_ch,
            "from_chat_id": msg.chat_id,
            "src_message_id": msg.message_id,
        }
        kb = _SM([
            [_mb(f"🚀 Chapisha Sasa ({dest_lbl[:20]})", "cb:pgo", "success")],
            [
                _SB(text="⏰ Baada ya Saa 1", callback_data="cb:psch:1"),
                _SB(text="⏰ Saa 3", callback_data="cb:psch:3"),
                _SB(text="⏰ Saa 6", callback_data="cb:psch:6"),
            ],
            [
                _SB(text="⏰ Saa 12", callback_data="cb:psch:12"),
                _SB(text="⏰ Saa 24", callback_data="cb:psch:24"),
            ],
            [_SB(text="❌ Ghairi", callback_data="cb:cancel")],
        ])
        await msg.reply_text(
            "📋 <b>Thibitisha Posti ya Channel</b>\n\n"
            f"<blockquote>📢 <b>Inakwenda:</b> <code>{esc(dest_lbl)}</code>\n"
            f"🔘 <b>Button:</b> {esc(st.get('btn_label') or '-')}</blockquote>\n"
            "Bonyeza <b>🚀 Chapisha</b> hapo chini kutuma ujumbe ulioutuma hapo juu kwenye Channel:",
            parse_mode=ParseMode.HTML, reply_markup=kb,
        )
        return
