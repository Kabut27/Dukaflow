from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import CouponInvalidError, Database, ManualApprovalLimit, OrderLimitReached
from app.handlers.redeem_customer import process_redeem, prompt_redeem
from app.handlers.states import clear_await, set_await
from app.keyboards import (
    account_kb,
    back_home_kb,
    cancel_await_kb,
    categories_kb,
    main_menu_kb,
    order_detail_kb,
    order_payment_kb,
    orders_list_kb,
    out_of_stock_waitlist_kb,
    payment_methods_kb,
    support_menu_kb,
    wallet_kb,
    products_kb,
    referral_kb,
)
from app.guards import WELCOME_MSG_BUCKET, clear_ui_msg, on_cooldown, replace_ui_msg, send_with_retry, untrack_ui_msg
from app.locales import esc, method_label, status_label, t
from app.menu import LABEL_TO_ACTION, LOCKED_TEXT, reply_menu_kb
from app.qr_utils import generate_qr_png
from app.selcom import SELCOM, fmt_tzs, notify_admins_proof, order_amount_text, compute_tzs_amount
from app.verifier import PaymentVerifier, send_qr_delivery

logger = logging.getLogger(__name__)

VERIFY_COOLDOWN_SECONDS = 8
# Max button taps per user inside the sliding window (anti-flood)
FLOOD_MAX_ACTIONS = 12
FLOOD_WINDOW_SECONDS = 10
# Flood control (seconds) for /start and bottom-keyboard taps (callbacks use _is_flooding below)
START_COOLDOWN_SECONDS = 3
MENU_COOLDOWN_SECONDS = 2


def _arg_int(data: str, index: int) -> int | None:
    """Safely read an integer from callback data like 'o:chk:12'."""
    try:
        value = int(data.split(":")[index])
    except (IndexError, ValueError):
        return None
    return value if value > 0 else None


def _is_flooding(context: ContextTypes.DEFAULT_TYPE) -> bool:
    now = time.time()
    stamps = [x for x in context.user_data.get("flood", []) if now - x < FLOOD_WINDOW_SECONDS]
    stamps.append(now)
    context.user_data["flood"] = stamps
    return len(stamps) > FLOOD_MAX_ACTIONS


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


def _fmt_utc_hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M")


def _fmt_utc_full(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


async def _safe_edit(query, text: str, reply_markup=None) -> None:
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def is_store_locked(db: Database) -> bool:
    return (await db.get_setting("locked", "0")) == "1"


_is_locked = is_store_locked


_UNLOCK_FRAMES = {
    "sw": ("🔐 <b>Inathibitisha...</b>", "🔓 <b>Karibu!</b>"),
    "en": ("🔐 <b>Verifying...</b>", "🔓 <b>Welcome!</b>"),
}


async def _play_unlock_animation(anim, lang: str) -> None:
    """🔒 → 🔐 → 🔓 then the message disappears. Cosmetic only: any failure is ignored."""
    try:
        f1, f2 = _UNLOCK_FRAMES.get(lang, _UNLOCK_FRAMES["en"])
        await asyncio.sleep(0.35)
        await anim.edit_text(f1, parse_mode=ParseMode.HTML)
        await asyncio.sleep(0.35)
        await anim.edit_text(f2, parse_mode=ParseMode.HTML)
        await asyncio.sleep(0.3)
    except Exception:  # noqa: BLE001 - never let the animation block the real answer
        pass
    try:
        await anim.delete()
    except Exception:  # noqa: BLE001
        pass


def _miniapp_url(settings: Settings) -> str:
    dom = str(getattr(settings, "webhook_domain", "") or "").strip().strip("/").lower()
    if dom and "." in dom and not any(ch.isspace() for ch in dom):
        return f"https://{dom}/app"
    return ""


async def _cart_count_safe(db: Database, user_id: int) -> int:
    if not hasattr(db, "count_cart_items"):
        return 0
    try:
        return int(await db.count_cart_items(user_id))
    except Exception:
        return 0


async def _welcome_text(db: Database, settings: Settings, lang: str, is_admin: bool) -> str:
    text = t("welcome", lang, store_name=esc(settings.store_name))
    if not is_admin and await _is_locked(db):
        text += "\n\n" + LOCKED_TEXT.get(lang, LOCKED_TEXT["en"])
    return text


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db, settings, _ = _deps(context)
    user = update.effective_user
    msg = update.effective_message
    chat = update.effective_chat
    if not user or not msg or not chat:
        return
    if chat.type != "private":
        return

    for _st_k in ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state"):
        context.user_data.pop(_st_k, None)
    clear_await(context)
    bot = context.bot

    if on_cooldown(context, "start", START_COOLDOWN_SECONDS):
        try:
            await msg.delete()
        except TelegramError:
            pass
        return

    # 1) instant feedback so the user never feels the bot is "dead"
    anim = None
    try:
        anim = await bot.send_message(chat_id=chat.id, text="🔒")
    except TelegramError as exc:
        logger.warning("start animation could not be sent: %s", exc)

    # 2) the /start message vanishes
    try:
        await msg.delete()
    except TelegramError:
        pass

    is_brand_new = not await db.user_exists(user.id)
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    is_admin = settings.is_operator(user.id)

    # 2.4 Deep links: shop | ref_<uid> | p_<pid>[_r_<uid>] | shop_<vid>[_r_<uid>]
    deep_product_id: int | None = None
    deep_vendor_id: int | None = None
    deep_open_shop = False
    deep_ch_tag = ""
    if context.args:
        arg0 = context.args[0].strip()
        if "_c_" in arg0:
            arg0, _, _ct = arg0.partition("_c_")
            deep_ch_tag = "".join(ch for ch in _ct.strip().lower() if ch.isalnum() or ch in ("-", "_"))[:32]
        ref_id = 0
        if arg0 == "shop":
            deep_open_shop = True
        elif arg0.startswith("ref_"):
            try:
                ref_id = int(arg0[4:])
            except ValueError:
                ref_id = 0
        elif arg0.startswith("p_"):
            rest = arg0[2:]
            p_part, _, r_part = rest.partition("_r_")
            if p_part.isdigit():
                deep_product_id = int(p_part)
            if r_part.isdigit():
                ref_id = int(r_part)
        elif arg0.startswith("shop_"):
            rest = arg0[5:]
            v_part, _, r_part = rest.partition("_r_")
            if v_part.isdigit():
                deep_vendor_id = int(v_part)
            if r_part.isdigit():
                ref_id = int(r_part)
        if ref_id > 0:
            await db.set_referrer_if_new(user.id, ref_id)
        if deep_ch_tag:
            _ch_tgt = "product" if deep_product_id else ("vendor" if deep_vendor_id else "shop")
            await db.record_channel_click(
                deep_ch_tag,
                user.id,
                is_new_user=is_brand_new,
                target_type=_ch_tgt,
                product_id=deep_product_id,
            )

    # 3) unlock animation, then 4) the real answer with the persistent keyboard
    if anim is not None:
        await _play_unlock_animation(anim, lang)

    welcome_body = (
        await _welcome_text(db, settings, lang, is_admin)
        + (
            "\n\n🌐 <i>Badili lugha kwenda English:</i> /lang"
            if lang == "sw"
            else "\n\n🌐 <i>Switch language to Kiswahili:</i> /lang"
        )
    )
    sent_welcome = None
    banner_on = (await db.get_setting("welcome_banner_enabled", "1")) == "1"
    if banner_on and hasattr(bot, "send_photo"):
        try:
            from app.banner_utils import generate_welcome_banner_png
            tier_lbl = ""
            if hasattr(db, "get_user_loyalty_info"):
                try:
                    li = await db.get_user_loyalty_info(user.id, default_tzs_rate=settings.usdt_to_tzs_rate)
                    tier_lbl = str((li or {}).get("tier_name") or "")
                except Exception:
                    tier_lbl = ""
            wal_b = await db.get_wallet_balance_usdt(user.id)
            png_bytes = await asyncio.to_thread(
                generate_welcome_banner_png,
                settings.store_name,
                lang=lang,
                tier_label=tier_lbl,
                wallet_usdt=wal_b,
            )
            buf_w = io.BytesIO(png_bytes)
            buf_w.name = "welcome.png"
            cap_w = welcome_body if len(welcome_body) <= 1020 else t("welcome", lang, store_name=esc(settings.store_name))
            sent_welcome = await send_with_retry(
                bot.send_photo,
                chat_id=chat.id,
                photo=buf_w,
                caption=cap_w,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_menu_kb(lang, is_admin=is_admin),
            )
        except Exception as _bexc:  # noqa: BLE001
            logger.debug("Welcome banner fallback to text: %s", _bexc)
            sent_welcome = None
    if sent_welcome is None:
        sent_welcome = await send_with_retry(
            bot.send_message,
            chat_id=chat.id,
            text=welcome_body,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_menu_kb(lang, is_admin=is_admin),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await clear_ui_msg(bot, context, chat.id)
    await replace_ui_msg(
        bot, context, chat.id, getattr(sent_welcome, "message_id", None), bucket=WELCOME_MSG_BUCKET
    )

    # Direct Product, Vendor Shop, or Full Store Deep-Link jump
    if (deep_product_id or deep_vendor_id or deep_open_shop) and (is_admin or not await _is_locked(db)):
        if deep_product_id:
            dp = await db.get_product(deep_product_id)
            v_ok = True
            if dp and dp.get("vendor_id") is not None:
                v_row = await db.get_vendor(int(dp["vendor_id"]))
                v_ok = bool(v_row and v_row["status"] == "ACTIVE")
            if dp and dp["is_active"] and (dp.get("approval_status") or "APPROVED") == "APPROVED" and v_ok:
                if int(dp["stock_count"]) > 0:
                    context.user_data["order_qty"] = {deep_product_id: 1}
                    vip_p = await db.get_user_reseller_discount(user.id)
                    dp_txt, dp_kb = await render_product_view(
                        db, settings, dp, lang, coupon_code=context.user_data.get("active_coupon"),
                        qty=1, reseller_pct=vip_p, user_id=user.id,
                    )
                else:
                    dp_name = dp["name_sw"] if lang == "sw" else dp["name_en"]
                    dp_desc = dp["desc_sw"] if lang == "sw" else dp["desc_en"]
                    joined = await db.is_on_waitlist(user.id, deep_product_id)
                    _dp_loc = bool(dp.get("local_price_only"))
                    _dp_price = f"<b>{esc(dp['price_usdt'])} USDT</b>"
                    if _dp_loc or any(m in settings.enabled_payment_methods() for m in ("SELCOM_LIPA", "DALIPAY")):
                        _dp_fx = await db.get_product_tzs_price(deep_product_id)
                        _dp_rt = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
                        _dp_tzs = compute_tzs_amount(dp["price_usdt"], _dp_rt, _dp_fx)
                        _dp_ap = "" if _dp_fx else "~"
                        _dp_price = f"<b>{_dp_ap}{fmt_tzs(_dp_tzs)} TZS</b>" if _dp_loc else f"{_dp_price} / {_dp_ap}{fmt_tzs(_dp_tzs)} TZS"
                    dp_txt = t("out_of_stock_detail", lang, name=esc(dp_name), desc=esc(dp_desc), price=_dp_price)
                    dp_kb = out_of_stock_waitlist_kb(deep_product_id, lang, already_joined=joined)
                s_dp = await send_with_retry(
                    bot.send_message, chat_id=chat.id, text=dp_txt, parse_mode=ParseMode.HTML,
                    reply_markup=dp_kb, link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                await replace_ui_msg(bot, context, chat.id, getattr(s_dp, "message_id", None))
        elif deep_vendor_id:
            sh_txt, sh_kb = await render_vendor_shop_view(db, deep_vendor_id, lang)
            if sh_txt:
                s_sh = await send_with_retry(
                    bot.send_message, chat_id=chat.id, text=sh_txt, parse_mode=ParseMode.HTML,
                    reply_markup=sh_kb, link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                await replace_ui_msg(bot, context, chat.id, getattr(s_sh, "message_id", None))
        elif deep_open_shop:
            cats = await db.list_categories(include_inactive=False)
            show_tr_ds = await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id)
            if len(cats) >= 2:
                ds_kb = _prepend_trial_btn(categories_kb(cats, lang), lang) if show_tr_ds else categories_kb(cats, lang)
                s_st = await send_with_retry(
                    bot.send_message, chat_id=chat.id, text=t("shop_categories_title", lang),
                    parse_mode=ParseMode.HTML, reply_markup=ds_kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            else:
                prods_s = await db.list_products(include_inactive=False)
                if prods_s:
                    cat_hdr = f"🌍 <b>{esc(cats[0][0])}</b>\n\n" if len(cats) == 1 and cats[0][0].lower() != "global" else ""
                    ps_kb = products_kb(prods_s, lang, await db.get_featured_product_id())
                    if show_tr_ds:
                        ps_kb = _prepend_trial_btn(ps_kb, lang)
                    s_st = await send_with_retry(
                        bot.send_message, chat_id=chat.id, text=cat_hdr + t("shop_title", lang),
                        parse_mode=ParseMode.HTML, reply_markup=ps_kb,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                else:
                    s_st = await send_with_retry(
                        bot.send_message, chat_id=chat.id, text=t("no_products", lang),
                        parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
            await replace_ui_msg(bot, context, chat.id, getattr(s_st, "message_id", None))

    if is_brand_new and (is_admin or not await _is_locked(db)):
        auto_enabled = (await db.get_setting("new_user_auto_redeem", "0")).strip().lower() in ("1", "true", "on", "yes")
        if auto_enabled:
            # H5: DB-backed velocity circuit breaker survives restarts & concurrency
            try:
                cap = max(1, int((await db.get_setting("welcome_gift_hourly_cap", "20")).strip() or "20"))
            except ValueError:
                cap = 20
            recent_gifts = await db.count_recent_welcome_gifts(3600)
            if recent_gifts >= cap:
                await db.set_setting("new_user_auto_redeem", "0")
                _, _, _ver = _deps(context)
                await _ver.alert_admins(
                    bot,
                    f"🚨 <b>Welcome Gift Auto-Paused (Circuit Breaker)</b>\n\n"
                    f"Reached <b>{cap}</b> new-user gifts within 1 hour. "
                    "<code>new_user_auto_redeem</code> was turned OFF automatically to protect stock.\n"
                    "Re-enable anytime in /admin → Promo &amp; Growth → New-User Auto Redeem.",
                )
                free_code = None
            else:
                free_code = await db.claim_new_user_redeem_code(user.id, hourly_cap=cap)
            if free_code:
                gift_text = (
                    f"🎁 <b>Zawadi ya Karibu / Welcome Redeem Code</b>\n\n"
                    f"<code>{esc(free_code)}</code>\n\n"
                    "<blockquote>Bonyeza kitufe cha <b>Komboa Sasa</b> hapa chini kupokea zawadi yako papo hapo (halali kwa saa 24).</blockquote>"
                    if lang == "sw"
                    else f"🎁 <b>Welcome Redeem Code</b>\n\n"
                    f"<code>{esc(free_code)}</code>\n\n"
                    "<blockquote>Tap <b>Redeem Now</b> below to claim your gift instantly (valid for 24 hours).</blockquote>"
                )
                gift_kb = InlineKeyboardMarkup(
                    [[
                        InlineKeyboardButton(
                            text=("🎁 Komboa Sasa" if lang == "sw" else "🎁 Redeem Now"),
                            callback_data="m:claim_welcome",
                        )
                    ]]
                )
                await send_with_retry(
                    bot.send_message,
                    chat_id=chat.id,
                    text=gift_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=gift_kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )


async def lang_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/lang — instant 1-tap switch between Kiswahili and English + refresh bottom keyboard."""
    db, settings, _ = _deps(context)
    user, chat, msg = update.effective_user, update.effective_chat, update.effective_message
    if not user or not chat or not msg or chat.type != "private":
        return
    record = await db.upsert_user(user.id, user.username, user.full_name)
    new_lang = "sw" if record["lang"] == "en" else "en"
    await db.set_user_lang(user.id, new_lang)
    is_admin = settings.is_operator(user.id)
    sent_lg = await send_with_retry(
        context.bot.send_message,
        chat_id=chat.id,
        text=t("lang_switched", new_lang),
        parse_mode=ParseMode.HTML,
        reply_markup=reply_menu_kb(new_lang, is_admin=is_admin),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await clear_ui_msg(context.bot, context, chat.id)
    await replace_ui_msg(
        context.bot, context, chat.id, getattr(sent_lg, "message_id", None), bucket=WELCOME_MSG_BUCKET
    )


def _format_support_screen_text(base_text: str, lang: str) -> str:
    from app.ui_kit import format_product_types_line

    types_line = format_product_types_line(" · ")
    if not types_line:
        return base_text
    prefix = "🧩 <b>Huduma:</b>" if lang == "sw" else "🧩 <b>Services:</b>"
    return f"{base_text}\n\n{prefix} <code>{esc(types_line)}</code>"


async def _account_text(db: Database, user, lang: str) -> str:
    from app.ui_kit import summarize_order_counts

    orders = await db.get_user_orders(user.id, limit=200)
    counts = summarize_order_counts(orders)
    last = orders[0] if orders else None
    sw = lang == "sw"
    ref = await db.get_referral_stats(user.id)
    vip_pct = await db.get_user_reseller_discount(user.id)
    lines = [
        f"🆔 <b>ID:</b> <code>{user.id}</code>",
        f"👋 <b>{'Jina' if sw else 'Name'}:</b> {esc(user.full_name)}",
        f"🌐 <b>{'Lugha' if sw else 'Language'}:</b> {'Kiswahili' if sw else 'English'}",
    ]
    if vip_pct > 0:
        lines.append(f"👑 <b>{'Wakala VIP' if sw else 'VIP Reseller'}:</b> -{vip_pct}%")
    if hasattr(db, "get_user_loyalty_status"):
        loy = await db.get_user_loyalty_status(user.id)
        if loy.get("enabled"):
            if loy.get("cashback_pct", 0) > 0:
                loy_txt = f"{loy['badge']} {loy['tier_name']} ({loy['cashback_pct']}% Cashback)"
            else:
                loy_txt = f"{loy['badge']} {loy['tier_name']}"
            if loy.get("next_spend") is not None and loy.get("remaining_usdt", 0) > 0:
                nxt = f" · +${loy['remaining_usdt']:.2f} → {loy['next_pct']}%"
                loy_txt += nxt
            lines.append(f"🏆 <b>{'Uaminifu' if sw else 'Loyalty'}:</b> {esc(loy_txt)}")
    lines += [
        f"👛 <b>{'Salio la Wallet' if sw else 'Wallet Balance'}:</b> {ref['wallet_usdt']:.2f} USDT",
        f"🤝 <b>{'Walioalikwa' if sw else 'Referrals'}:</b> {ref['invited_count']} ({ref['earned_usdt']:.2f} USDT)",
        f"📦 <b>{'Oda zote' if sw else 'All orders'}:</b> {counts['total']}",
        f"✅ <b>{'Zilizolipwa' if sw else 'Paid'}:</b> {counts['paid']}",
        f"⏳ <b>{'Zinazosubiri' if sw else 'Pending'}:</b> {counts['pending']}",
    ]
    if last:
        lines.append(
            f"🧾 <b>{'Oda ya mwisho' if sw else 'Last order'}:</b> "
            f"#{esc(last['order_code'])} — {status_label(last['status'], lang)}"
        )
    from app.ui_kit import format_section_card

    card_title = "👤 Akaunti Yangu" if sw else "👤 My Info"
    return format_section_card(card_title, lines)


async def menu_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles taps on the persistent bottom keyboard."""
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat or chat.type != "private":
        return
    action = LABEL_TO_ACTION.get((msg.text or "").strip())
    if not action:
        return

    if on_cooldown(context, "menu", MENU_COOLDOWN_SECONDS):
        try:
            await msg.delete()
        except TelegramError:
            pass
        return

    db, settings, _ = _deps(context)
    is_admin = settings.is_operator(user.id)
    if action in ("admin", "find"):
        if not is_admin:
            return
        from app.handlers.admin import admin_cmd, find_cmd  # local import: avoids a circular import

        context.args = []
        await (admin_cmd if action == "admin" else find_cmd)(update, context)
        try:
            await msg.delete()
        except TelegramError:
            pass
        return

    for _st_k in ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state"):
        context.user_data.pop(_st_k, None)
    clear_await(context)
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    bot = context.bot
    send = lambda **kw: send_with_retry(  # noqa: E731
        bot.send_message,
        chat_id=chat.id,
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        **kw,
    )

    sent_screen = None
    if action == "miniapp":
        wurl = _miniapp_url(settings)
        if not wurl:
            sent_screen = await send(
                text=(
                    "⚠️ Mini App haijasanidiwa bado. Tafadhali wasiliana na msaada."
                    if lang == "sw"
                    else "⚠️ Mini App is not configured yet. Please contact support."
                )
            )
        else:
            from telegram import WebAppInfo as _WebAppInfo
            btn_txt = "🛍️ Fungua Mini App (Store)" if lang == "sw" else "🛍️ Open Mini App Store"
            body_txt = (
                "🛍️ <b>Duka la Mini App</b>\n\n"
                "Bonyeza kitufe hapa chini kufungua duka na <b>kuingia moja kwa moja (Auto-Login 100%)</b> 👇"
                if lang == "sw"
                else "🛍️ <b>Mini App Store</b>\n\n"
                "Tap the button below to launch the store with <b>instant Auto-Login (100%)</b> 👇"
            )
            mk_wa = InlineKeyboardMarkup([[InlineKeyboardButton(text=btn_txt, web_app=_WebAppInfo(url=wurl))]])
            sent_screen = await send(text=body_txt, reply_markup=mk_wa)
    elif action == "shop":
        if not is_admin and await _is_locked(db):
            sent_screen = await send(text=LOCKED_TEXT.get(lang, LOCKED_TEXT["en"]))
        else:
            cats = await db.list_categories(include_inactive=False)
            show_tr_m = await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id)
            if len(cats) >= 2:
                mk_cat = _prepend_trial_btn(categories_kb(cats, lang), lang) if show_tr_m else categories_kb(cats, lang)
                sent_screen = await send(text=t("shop_categories_title", lang), reply_markup=mk_cat)
            else:
                products = await db.list_products(include_inactive=False)
                if not products:
                    sent_screen = await send(text=t("no_products", lang))
                else:
                    cat_hdr = f"🌍 <b>{esc(cats[0][0])}</b>\n\n" if len(cats) == 1 and cats[0][0].lower() != "global" else ""
                    mk_pr = products_kb(products, lang, await db.get_featured_product_id())
                    if show_tr_m:
                        mk_pr = _prepend_trial_btn(mk_pr, lang)
                    sent_screen = await send(text=cat_hdr + t("shop_title", lang), reply_markup=mk_pr)
    elif action == "redeem":
        await prompt_redeem(context, chat.id, lang)
    elif action == "services":
        context.args = []
        await services_cmd(update, context)
        try:
            await msg.delete()
        except TelegramError:
            pass
        return
    elif action == "orders":
        orders = await db.get_user_orders(user.id, limit=12)
        if not orders:
            sent_screen = await send(text=t("orders_empty", lang))
        else:
            from app.ui_kit import format_orders_header
            sent_screen = await send(text=format_orders_header(t("orders_title", lang), orders, lang), reply_markup=orders_list_kb(orders, lang))
    elif action == "info":
        is_rsl = (await db.get_user_reseller_discount(user.id)) > 0
        sent_screen = await send(text=await _account_text(db, user, lang), reply_markup=account_kb(lang, is_reseller=is_rsl))
    elif action == "help":
        sent_screen = await send(text=_format_support_screen_text(t("support_text", lang, support=esc(settings.support_contact)), lang), reply_markup=support_menu_kb(lang))
    elif action == "lang":
        new_lang = "sw" if lang == "en" else "en"
        await db.set_user_lang(user.id, new_lang)
        sent_lg = await send(
            text=t("lang_switched", new_lang),
            reply_markup=reply_menu_kb(new_lang, is_admin=is_admin),
        )
        await clear_ui_msg(bot, context, chat.id)
        await replace_ui_msg(bot, context, chat.id, getattr(sent_lg, "message_id", None), bucket=WELCOME_MSG_BUCKET)

    if sent_screen is not None:
        await replace_ui_msg(bot, context, chat.id, getattr(sent_screen, "message_id", None))

    # keep the chat clean: the tapped label disappears after the answer is shown
    try:
        await msg.delete()
    except TelegramError:
        pass



def _selcom_network_steps(net: str, lipa_number: str, amount_tzs: str, lang: str) -> str:
    sw = lang == "sw"
    ln = esc(lipa_number)
    amt = esc(amount_tzs)
    steps = {
        "mpesa": (
            f"🔴 <b>Hatua za Kulipa — M-Pesa (<code>*150*00#</code>):</b>\n"
            f"1. Piga <code>*150*00#</code> → <b>4 Lipa kwa M-Pesa</b>\n"
            f"2. <b>1 Lipa kwa Simu</b> → <b>Ingiza Lipa Namba</b> → <b>Selcom / TanQR</b>\n"
            f"3. Weka Lipa Namba: <code>{ln}</code>\n"
            f"4. Weka Kiasi: <code>{amt}</code> TZS → Thibitisha → Weka PIN."
            if sw else
            f"🔴 <b>M-Pesa Steps (<code>*150*00#</code>):</b>\n"
            f"1. Dial <code>*150*00#</code> → <b>4 Lipa kwa M-Pesa</b>\n"
            f"2. <b>1 Lipa kwa Simu</b> → <b>Enter Lipa Namba</b> → <b>Selcom / TanQR</b>\n"
            f"3. Enter Lipa Namba: <code>{ln}</code>\n"
            f"4. Enter Amount: <code>{amt}</code> TZS → Confirm → Enter PIN."
        ),
        "mixx": (
            f"🟡 <b>Hatua za Kulipa — Mixx by Yas (<code>*150*01#</code>):</b>\n"
            f"1. Piga <code>*150*01#</code> → <b>5 Lipa kwa Simu</b>\n"
            f"2. <b>TanQR / Mitandao mingine</b>\n"
            f"3. Weka Lipa Namba: <code>{ln}</code>\n"
            f"4. Weka Kiasi: <code>{amt}</code> TZS → Thibitisha → Weka PIN."
            if sw else
            f"🟡 <b>Mixx by Yas Steps (<code>*150*01#</code>):</b>\n"
            f"1. Dial <code>*150*01#</code> → <b>5 Lipa kwa Simu</b>\n"
            f"2. <b>TanQR / Other networks</b>\n"
            f"3. Enter Lipa Namba: <code>{ln}</code>\n"
            f"4. Enter Amount: <code>{amt}</code> TZS → Confirm → Enter PIN."
        ),
        "airtel": (
            f"🔴 <b>Hatua za Kulipa — Airtel Money (<code>*150*60#</code>):</b>\n"
            f"1. Piga <code>*150*60#</code> → <b>5 Lipa Bili</b>\n"
            f"2. <b>1 Lipa kwa Simu (Mitandao yote)</b> → <b>Selcom / TanQR</b>\n"
            f"3. Weka Kiasi: <code>{amt}</code> TZS → Lipa Namba: <code>{ln}</code>\n"
            f"4. Thibitisha → Weka PIN."
            if sw else
            f"🔴 <b>Airtel Money Steps (<code>*150*60#</code>):</b>\n"
            f"1. Dial <code>*150*60#</code> → <b>5 Lipa Bili</b>\n"
            f"2. <b>1 Lipa kwa Simu (All networks)</b> → <b>Selcom / TanQR</b>\n"
            f"3. Enter Amount: <code>{amt}</code> TZS → Lipa Namba: <code>{ln}</code>\n"
            f"4. Confirm → Enter PIN."
        ),
        "halo": (
            f"🟠 <b>Hatua za Kulipa — HaloPesa (<code>*150*88#</code>):</b>\n"
            f"1. Piga <code>*150*88#</code> → <b>5 Lipa</b>\n"
            f"2. <b>TanQR / Selcom</b>\n"
            f"3. Weka Lipa Namba: <code>{ln}</code>\n"
            f"4. Weka Kiasi: <code>{amt}</code> TZS → Thibitisha → Weka PIN."
            if sw else
            f"🟠 <b>HaloPesa Steps (<code>*150*88#</code>):</b>\n"
            f"1. Dial <code>*150*88#</code> → <b>5 Lipa</b>\n"
            f"2. <b>TanQR / Selcom</b>\n"
            f"3. Enter Lipa Namba: <code>{ln}</code>\n"
            f"4. Enter Amount: <code>{amt}</code> TZS → Confirm → Enter PIN."
        ),
        "bank": (
            f"🏦 <b>Hatua za Kulipa — Benki / Selcom Pesa (TIPS):</b>\n"
            f"1. Fungua App ya Benki yako (CRDB, NMB, NBC, n.k.) au <b>Selcom Pesa</b>\n"
            f"2. Chagua <b>Lipa kwa TIPS / Lipa Namba / Scan TanQR</b>\n"
            f"3. Weka Lipa Namba: <code>{ln}</code> na Kiasi: <code>{amt}</code> TZS\n"
            f"4. Thibitisha jina la biashara kisha kamilisha malipo."
            if sw else
            f"🏦 <b>Bank / Selcom Pesa App (TIPS) Steps:</b>\n"
            f"1. Open your Tanzanian Bank App or <b>Selcom Pesa</b>\n"
            f"2. Choose <b>Pay via TIPS / Lipa Namba / Scan TanQR</b>\n"
            f"3. Enter Lipa Namba: <code>{ln}</code> and Amount: <code>{amt}</code> TZS\n"
            f"4. Verify merchant name and confirm payment."
        ),
    }
    return steps.get(net, "")

def _payment_text(order: dict, method: str, settings: Settings, lang: str, selected_net: str | None = None) -> str:
    expires_utc = _fmt_utc_hm(order["expires_at"])
    if method == "DALIPAY":
        from app.dalipay import mask_phone, provider_display_name
        amt_str = fmt_tzs(order.get("expected_amount_tzs"))
        sw = lang == "sw"
        dp_uuid = str(order.get("dalipay_uuid") or "").strip()
        dp_st = str(order.get("dalipay_status") or "").strip().lower()
        dp_prov = provider_display_name(order.get("dalipay_provider"))
        dp_phone = mask_phone(order.get("dalipay_phone"))
        dp_ref = str(order.get("dalipay_reference") or "").strip()
        dp_err = str(order.get("dalipay_error") or "").strip()
        if dp_uuid and dp_st == "processing":
            ref_line = f"🔖 <b>Ref:</b> <code>{esc(dp_ref)}</code>\n" if dp_ref else ""
            if sw:
                return (
                    f"📲 <b>Weka PIN Kwenye Simu Yako — #{esc(order['order_code'])}</b>\n"
                    f"📦 <b>Kifurushi:</b> {esc(order['product_name_snapshot'])}\n\n"
                    "<blockquote>"
                    f"💰 <b>Kiasi:</b> <code>{amt_str}</code> <b>TZS</b>\n"
                    f"📡 <b>Mtandao:</b> {esc(dp_prov)}\n"
                    f"📱 <b>Namba:</b> <code>{esc(dp_phone)}</code>\n"
                    f"{ref_line}"
                    f"⏳ <b>Muda wa oda:</b> hadi {expires_utc} UTC"
                    "</blockquote>\n\n"
                    "⚡ <i>Ombi la malipo (USSD Push) limetumwa kwenye simu yako. "
                    "Weka <b>PIN</b> yako kukamilisha — bidhaa yako itatumwa <b>kiotomatiki papo hapo</b> bila kutuma SMS yoyote!</i>"
                )
            return (
                f"📲 <b>Enter PIN on Your Phone — #{esc(order['order_code'])}</b>\n"
                f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n\n"
                "<blockquote>"
                f"💰 <b>Amount:</b> <code>{amt_str}</code> <b>TZS</b>\n"
                f"📡 <b>Network:</b> {esc(dp_prov)}\n"
                f"📱 <b>Number:</b> <code>{esc(dp_phone)}</code>\n"
                f"{ref_line}"
                f"⏳ <b>Valid until:</b> {expires_utc} UTC"
                "</blockquote>\n\n"
                "⚡ <i>A USSD Push payment prompt has been sent to your phone. "
                "Enter your <b>PIN</b> to confirm — your order will be delivered <b>automatically</b> right away!</i>"
            )
        fail_note = ""
        if dp_st == "failed":
            fail_note = (
                f"\n\n⚠️ <b>Jaribio la mwisho lilishindikana:</b> {esc(dp_err or 'Muamala umekataliwa.')}"
                if sw
                else f"\n\n⚠️ <b>Last attempt failed:</b> {esc(dp_err or 'Transaction declined.')}"
            )
        if sw:
            return (
                f"🇹🇿 <b>Lipa kwa Simu (AutoPay) — #{esc(order['order_code'])}</b>\n"
                f"📦 <b>Kifurushi:</b> {esc(order['product_name_snapshot'])}\n\n"
                "<blockquote>"
                f"💰 <b>Kiasi cha kulipa:</b> <code>{amt_str}</code> <b>TZS</b>\n"
                f"⏳ <b>Lipa kabla ya:</b> {expires_utc} UTC (dakika {settings.selcom_order_expire_minutes})"
                "</blockquote>\n\n"
                "👇 <b>Hatua 1/2:</b> Chagua mtandao wako hapa chini (<b>M-Pesa, Mixx by Yas, Airtel Money, HaloPesa, au AzamPesa</b>) "
                "kisha weka namba yako ya simu ili upokee menyu ya <b>PIN</b> moja kwa moja kwenye simu yako!"
                f"{fail_note}"
            )
        return (
            f"🇹🇿 <b>Instant Mobile Money (AutoPay) — #{esc(order['order_code'])}</b>\n"
            f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n\n"
            "<blockquote>"
            f"💰 <b>Amount to pay:</b> <code>{amt_str}</code> <b>TZS</b>\n"
            f"⏳ <b>Pay before:</b> {expires_utc} UTC ({settings.selcom_order_expire_minutes} min)"
            "</blockquote>\n\n"
            "👇 <b>Step 1/2:</b> Choose your mobile money network below and enter your Tanzanian phone number "
            "to receive an instant <b>USSD PIN prompt</b> directly on your phone!"
            f"{fail_note}"
        )
    if method == SELCOM:
        amt_str = fmt_tzs(order.get("expected_amount_tzs"))
        if selected_net in ("mpesa", "mixx", "airtel", "halo"):
            steps_txt = _selcom_network_steps(selected_net, settings.selcom_lipa_number, amt_str, lang)
            sw = lang == "sw"
            hdr = (
                f"🧾 <b>Oda #{esc(order['order_code'])}</b>\n"
                f"📦 <b>Kifurushi:</b> {esc(order['product_name_snapshot'])}\n\n"
                "<blockquote>"
                f"💰 <b>Kiasi cha kulipa:</b> <code>{amt_str}</code> <b>TZS</b>\n"
                f"🏪 <b>Lipa Namba (Tanzania Pekee):</b> <code>{esc(settings.selcom_lipa_number)}</code>\n"
                f"⏳ <b>Lipa kabla ya:</b> {expires_utc} UTC (dakika {settings.selcom_order_expire_minutes})"
                "</blockquote>\n\n"
                f"{steps_txt}\n\n"
                "📩 <i>Ukishalipa, bonyeza <b>Tuma SMS ya Selcom</b> kisha utume meseji kutoka <b>Selcom</b> — malipo yako yatathibitishwa kiotomatiki papo hapo.</i>"
                if sw else
                f"🧾 <b>Order #{esc(order['order_code'])}</b>\n"
                f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n\n"
                "<blockquote>"
                f"💰 <b>Amount to pay:</b> <code>{amt_str}</code> <b>TZS</b>\n"
                f"🏪 <b>Lipa Namba (TZ Only):</b> <code>{esc(settings.selcom_lipa_number)}</code>\n"
                f"⏳ <b>Pay before:</b> {expires_utc} UTC ({settings.selcom_order_expire_minutes} min)"
                "</blockquote>\n\n"
                f"{steps_txt}\n\n"
                "📩 <i>After paying, tap <b>Send Selcom SMS</b> and paste the SMS from <b>Selcom</b> — your payment will be confirmed automatically right away.</i>"
            )
            return hdr
        return t(
            "pay_selcom",
            lang,
            order_code=esc(order["order_code"]),
            product_name=esc(order["product_name_snapshot"]),
            amount_tzs=amt_str,
            lipa_number=esc(settings.selcom_lipa_number),
            minutes=settings.selcom_order_expire_minutes,
            expires_utc=expires_utc,
        )
    if method == "BINANCE_PAY":
        oc = esc(order["order_code"])
        pname = esc(order["product_name_snapshot"])
        amt = esc(order["expected_amount"])
        pid = esc(settings.binance_pay_id)
        nick = esc(settings.binance_pay_nickname)
        if lang == "sw":
            return (
                f"💳 <b>Malipo — Binance Pay</b>\n\n"
                "<blockquote>"
                f"🧾 <b>Oda:</b> <code>{oc}</code>\n"
                f"📦 <b>Bidhaa:</b> {pname}\n"
                f"💵 <b>Kiasi Kamili:</b> <code>{amt}</code> USDT\n"
                f"🆔 <b>Binance Pay ID:</b> <code>{pid}</code>\n"
                f"🏷️ <b>Jina:</b> {nick}\n"
                f"📝 <b>Note (Weka hii):</b> <code>{oc}</code>"
                "</blockquote>\n\n"
                "✅ <b>Jinsi ya Kuthibitisha Haraka:</b>\n"
                f"1️⃣ Tuma <b>{amt} USDT</b> na uweke <code>{oc}</code> kwenye sehemu ya <b>Note</b> — bidhaa itatumwa <b>kiotomatiki</b>.\n"
                "2️⃣ Kama ulisahau kuweka Note, bonyeza kitufe cha kuweka <b>Order ID / Transaction ID</b> hapa chini na uibandike.\n\n"
                f"⏳ <i>Muda wa oda: dakika {settings.order_expire_minutes} (hadi {expires_utc} UTC)</i>"
            )
        return (
            f"💳 <b>Payment — Binance Pay</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Order:</b> <code>{oc}</code>\n"
            f"📦 <b>Item:</b> {pname}\n"
            f"💵 <b>Exact Amount:</b> <code>{amt}</code> USDT\n"
            f"🆔 <b>Binance Pay ID:</b> <code>{pid}</code>\n"
            f"🏷️ <b>Nickname:</b> {nick}\n"
            f"📝 <b>Note (Recommended):</b> <code>{oc}</code>"
            "</blockquote>\n\n"
            "✅ <b>Fast Verification:</b>\n"
            f"1️⃣ Send <b>{amt} USDT</b> and put <code>{oc}</code> in the <b>Note</b> field — delivery is <b>automatic</b>.\n"
            "2️⃣ Forgot the Note? Tap the <b>Order ID / Transaction ID</b> button below and paste your Binance Pay Order ID.\n\n"
            f"⏳ <i>Order expires in {settings.order_expire_minutes} min ({expires_utc} UTC)</i>"
        )
    return t(
        "pay_onchain",
        lang,
        order_code=esc(order["order_code"]),
        product_name=esc(order["product_name_snapshot"]),
        network="BEP20 (BSC)",
        amount=esc(order["expected_amount"]),
        address=esc(settings.usdt_bep20_address),
        minutes=settings.order_expire_minutes,
        expires_utc=expires_utc,
        interval=settings.check_interval_seconds,
    )


async def render_product_view(
    db: Database,
    settings: Settings,
    product: dict,
    lang: str,
    coupon_code: str | None = None,
    qty: int = 1,
    reseller_pct: int = 0,
    user_id: int | None = None,
    is_gift: bool = False,
) -> tuple[str, object]:
    """Build product detail text + keyboard, applying VIP reseller discount, bulk qty, and promo code."""
    from decimal import Decimal, ROUND_HALF_UP

    product_id = int(product["id"])
    stock = int(product["stock_count"])
    qty = max(1, min(int(qty), max(1, stock), 10))
    vip_pct = max(0, min(80, int(reseller_pct)))
    vip_mult = (Decimal("100") - Decimal(vip_pct)) / Decimal("100")

    name = product["name_sw"] if lang == "sw" else product["name_en"]
    desc = product["desc_sw"] if lang == "sw" else product["desc_en"]
    from app.pricing import resolve_qty_pricing
    is_v_prod = product.get("vendor_id") is not None
    tiers = [] if is_v_prod else await db.get_bundle_tiers()
    fl_pct = 0 if is_v_prod else await db.get_active_flash_pct(int(product["id"]), product.get("category"))
    pr_res = resolve_qty_pricing(product["price_usdt"], qty, vip_pct=(0 if is_v_prod else vip_pct), bundle_tiers=tiers, flash_pct=fl_pct)
    vip_pct = pr_res.effective_pct
    vip_mult = pr_res.multiplier
    raw_total = pr_res.raw_total_usdt
    subtotal_usdt = pr_res.subtotal_usdt
    final_usdt = subtotal_usdt
    applied_code: str | None = None
    cp_info = None
    if coupon_code:
        cp_info, status = await db.validate_coupon(
            coupon_code, subtotal_usdt, user_id=user_id, product_vendor_id=product.get("vendor_id")
        )
        if status == "ok" and cp_info:
            final_usdt = Decimal(cp_info["final_price_usdt"])
            applied_code = cp_info["code"]

    tags: list[str] = []
    if pr_res.source == "VIP":
        tags.append(f"👑 VIP -{pr_res.effective_pct}%")
    elif pr_res.source == "FLASH":
        tags.append(f"⚡ Flash -{pr_res.effective_pct}%")
    elif pr_res.source == "BUNDLE":
        tags.append(f"📦 Bundle -{pr_res.effective_pct}%")
    if applied_code:
        tags.append(f"🏷️ {esc(applied_code)}")
    tag_str = f" ({' · '.join(tags)})" if tags else ""

    if final_usdt < raw_total:
        price_str = f"<s>{raw_total:.2f}</s> <b>{final_usdt:.2f} USDT</b>{tag_str}"
    else:
        price_str = f"<b>{final_usdt:.2f} USDT</b>"

    is_local_only = bool(product.get("local_price_only"))
    if is_local_only or "SELCOM_LIPA" in settings.enabled_payment_methods() or "DALIPAY" in settings.enabled_payment_methods():
        fixed = await db.get_product_tzs_price(product_id)
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        if fixed:
            raw_tzs = Decimal(fixed) * Decimal(qty)
            if vip_pct > 0:
                raw_tzs = raw_tzs * vip_mult
            if applied_code and cp_info:
                if cp_info["discount_type"] == "PERCENT":
                    raw_tzs = raw_tzs * (Decimal("100") - Decimal(str(cp_info["value"]))) / Decimal("100")
                else:
                    raw_tzs = raw_tzs - (Decimal(cp_info["discount_usdt"]) * Decimal(rate))
            tzs_val = compute_tzs_amount(max(Decimal("100"), raw_tzs), 1, None)
        else:
            tzs_val = compute_tzs_amount(final_usdt, rate, None)
        approx = "" if fixed else "~"
        if is_local_only:
            price_str = f"<b>{approx}{fmt_tzs(tzs_val)} TZS</b>"
        else:
            price_str = f"{price_str} / {approx}{fmt_tzs(tzs_val)} TZS"

    if qty > 1:
        qty_note = f"📦 <b>{'Idadi' if lang == 'sw' else 'Quantity'}:</b> {qty}x\n"
        price_str = f"{price_str}\n{qty_note}".rstrip("\n")

    text = t("product_detail", lang, name=esc(name), desc=esc(desc), price=price_str, stock=stock)
    if len(esc(desc)) >= 240:
        text = text.replace(f"<blockquote>{esc(desc)}</blockquote>", f"<blockquote expandable>{esc(desc)}</blockquote>", 1)
    if user_id is not None and not is_local_only:
        try:
            u_fx = await db.get_user(user_id)
            v_ph = str((u_fx or {}).get("verified_phone") or "").strip()
            if v_ph:
                from app.currency_fx import format_local_fx_hint
                fx_ov = await db.get_all_settings_prefix("fx_rate:") if hasattr(db, "get_all_settings_prefix") else {}
                tz_shown = ("SELCOM_LIPA" in settings.enabled_payment_methods() or "DALIPAY" in settings.enabled_payment_methods())
                fx_h = format_local_fx_hint(
                    final_usdt, v_ph, tzs_rate=await db.get_tzs_rate(settings.usdt_to_tzs_rate),
                    overrides=fx_ov, exclude_currencies=("TZS",) if tz_shown else (),
                )
                if fx_h:
                    text = text.replace("\n\n<blockquote>", f"\n💱 <i>{esc(fx_h)}</i>\n\n<blockquote>", 1)
        except Exception:
            pass
    trust_bits: list[str] = []
    if product.get("vendor_id") is not None:
        v_obj = await db.get_vendor(int(product["vendor_id"]))
        if v_obj:
            v_st = await db.get_vendor_trust_stats(int(v_obj["id"])) if hasattr(db, "get_vendor_trust_stats") else {"ratings": 0, "pos_pct": 0}
            v_rate = f" · ⭐ {v_st['pos_pct']}%" if v_st.get("ratings", 0) > 0 else ""
            trust_bits.append(f"🏪 <b>{esc(v_obj['shop_name'])}</b>{v_rate}")
    if hasattr(db, "get_product_trust_stats"):
        pt = await db.get_product_trust_stats(product_id)
        if pt["ratings"] > 0:
            trust_bits.append(f"⭐ <b>{pt['pos_pct']}% Positive</b> ({pt['sold']} sold)")
        elif pt["sold"] >= 3:
            trust_bits.append(f"🔥 <b>{pt['sold']}</b> {'zimeuzwa' if lang == 'sw' else 'sold'}")
    if trust_bits:
        text = text.replace("\n\n<blockquote>", f"\n{' · '.join(trust_bits)}\n\n<blockquote>", 1)
    wallet_usdt_str: str | None = None
    wallet_can_pay = False
    if user_id is not None:
        from decimal import ROUND_DOWN
        w_units = await db.get_wallet_balance_units(user_id)
        if w_units > 0:
            w_bal = (Decimal(w_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            wallet_usdt_str = f"{w_bal:.2f}"
            wallet_can_pay = w_units >= int((final_usdt * 10000).to_integral_value(ROUND_HALF_UP))
    can_gift = (product.get("product_type") or "ESIM").upper() not in ("MANUAL", "XUI")
    gift_active = bool(is_gift and can_gift)
    if gift_active:
        g_note = (
            "\n🎁 <i><b>Hali ya Zawadi:</b> Utapokea <b>Redeem Code</b> ya kumtumia rafiki/mteja wako.</i>"
            if lang == "sw"
            else "\n🎁 <i><b>Gift Mode ON:</b> You will receive a shareable <b>Redeem Code</b> instead of direct QR.</i>"
        )
        text = text + g_note
    eff_methods = settings.enabled_payment_methods()
    if is_local_only:
        if "DALIPAY" in eff_methods:
            eff_methods = ["DALIPAY"]
        elif "SELCOM_LIPA" in eff_methods:
            eff_methods = ["SELCOM_LIPA"]
    can_cart = (
        not is_v_prod
        and not is_local_only
        and (product.get("product_type") or "ESIM").upper() in ("ESIM", "CODE", "FILE")
    )
    kb = payment_methods_kb(
        product_id,
        eff_methods,
        lang,
        coupon_code=applied_code,
        qty=qty,
        stock=stock,
        wallet_usdt=None if is_local_only else wallet_usdt_str,
        wallet_can_pay=False if is_local_only else wallet_can_pay,
        is_gift=gift_active,
        can_gift=can_gift,
        can_cart=can_cart,
    )
    if (
        user_id is not None
        and bool(getattr(settings, "xui_trial_enabled", False))
        and (product.get("product_type") or "").upper() == "XUI"
        and bool(product.get("xui_trial_enabled"))
        and int(product.get("xui_inbound_id") or 0) > 0
        and not db.is_user_banned_fast(user_id)
    ):
        already_p = await db.has_claimed_xui_trial(user_id, product_id)
        max_t = int(getattr(settings, "xui_trial_max_per_user", 3) or 0)
        under_cap = (max_t <= 0) or (await db.count_user_xui_trial_claims(user_id) < max_t)
        if not already_p and under_cap:
            tr_row = [InlineKeyboardButton(
                text=("🎁 Jaribu Bure (Free Trial)" if lang == "sw" else "🎁 Try Free Trial"),
                callback_data=f"m:trial:p:{product_id}",
            )]
            kb = InlineKeyboardMarkup([tr_row, *[list(r) for r in kb.inline_keyboard]])
    return text, kb


async def render_vendor_shop_view(db: Database, vendor_id: int, lang: str) -> tuple[str | None, object]:
    v = await db.get_vendor(int(vendor_id))
    if not v or v["status"] != "ACTIVE":
        return None, None
    prods = await db.list_public_vendor_products(int(vendor_id))
    st = await db.get_vendor_trust_stats(int(vendor_id))
    sw = lang == "sw"
    rating_s = (
        f"⭐ <b>{st['pos_pct']}% Positive</b> ({st['ratings']} {'maoni' if sw else 'reviews'})"
        if st["ratings"] > 0
        else ("🆕 Duka Jipya" if sw else "🆕 New Shop")
    )
    desc_s = f"\n📝 {esc(v['description'])}" if v.get("description") else ""
    hdr = (
        f"🏪 <b>{esc(v['shop_name'])}</b>\n"
        f"<blockquote>{rating_s} · 🛒 {st['sold']} {'mauzo' if sw else 'sales'}{desc_s}</blockquote>\n\n"
    )
    if not prods:
        return hdr + ("<i>Duka hili bado halina bidhaa sokoni.</i>" if sw else "<i>No live products in this shop yet.</i>"), back_home_kb(lang)
    return hdr + ("👇 <b>Chagua bidhaa hapa chini:</b>" if sw else "👇 <b>Select a product below:</b>"), products_kb(prods, lang, has_categories=True)



async def ensure_product_country_access(
    context: ContextTypes.DEFAULT_TYPE, user, chat_id: int, product_id: int, lang: str,
    *, pending_action: str = "order", method: str = "", redeem_code: str = "", query=None,
) -> bool:
    from app.country_lock import parse_country_lock, phone_matches_prefixes, verify_contact_kb
    db, _, _ = _deps(context)
    product = await db.get_product(product_id)
    if not product:
        return True
    rule = (product.get("allowed_country_prefixes") or "").strip()
    mode, prefs = parse_country_lock(rule)
    if mode == "global" or not prefs:
        return True
    vphone = await db.get_user_verified_phone(user.id)
    if vphone and phone_matches_prefixes(vphone, rule):
        return True
    sw = lang == "sw"
    if vphone:
        msg_txt = (
            "🚫 Samahani, ofa hii haipatikani katika nchi yako."
            if sw else
            "🚫 Sorry, this offer is not available in your country."
        )
        if query:
            await query.answer(msg_txt, show_alert=True)
        else:
            await send_with_retry(context.bot.send_message, chat_id=chat_id, text=msg_txt, parse_mode=ParseMode.HTML)
        return False
    if query:
        await query.answer()
    context.user_data.pop("admin_state", None)
    set_await(context, "verify_phone", product_id=int(product_id), pending_action=pending_action, method=method, redeem_code=redeem_code)
    pname = product["name_sw"] if sw else product["name_en"]
    ptxt = (
        f"🌍 <b>Uthibitisho wa Eneo — {esc(pname)}</b>\n\n"
        "<blockquote>Ofa hii inapatikana kwa wateja wa eneo husika pekee.\n"
        "Bonyeza <b>✅ Done</b> hapa chini mara moja tu ili kuendelea.</blockquote>"
        if sw else
        f"🌍 <b>Region Verification — {esc(pname)}</b>\n\n"
        "<blockquote>This offer is available for eligible regions only.\n"
        "Tap <b>✅ Done</b> below once to continue.</blockquote>"
    )
    await send_with_retry(context.bot.send_message, chat_id=chat_id, text=ptxt, parse_mode=ParseMode.HTML, reply_markup=verify_contact_kb(lang), link_preview_options=LinkPreviewOptions(is_disabled=True))
    return False


async def prompt_coupon_country_verification(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, product_id: int, coupon_code: str, rule: str, lang: str
) -> None:
    from app.country_lock import verify_contact_kb
    sw = lang == "sw"
    set_await(context, "verify_phone", product_id=int(product_id), pending_action="coupon", coupon_code=coupon_code)
    ptxt = (
        f"🌍 <b>Uthibitisho wa Eneo — Promo <code>{esc(coupon_code)}</code></b>\n\n"
        "<blockquote>Ofa hii inapatikana kwa wateja wa eneo husika pekee.\n"
        "Bonyeza <b>✅ Done</b> hapa chini mara moja tu ili kuendelea.</blockquote>"
        if sw else
        f"🌍 <b>Region Verification — Promo <code>{esc(coupon_code)}</code></b>\n\n"
        "<blockquote>This offer is available for eligible regions only.\n"
        "Tap <b>✅ Done</b> below once to continue.</blockquote>"
    )
    await send_with_retry(context.bot.send_message, chat_id=chat_id, text=ptxt, parse_mode=ParseMode.HTML, reply_markup=verify_contact_kb(lang), link_preview_options=LinkPreviewOptions(is_disabled=True))


async def process_contact_verification(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict | None) -> None:
    from app.country_lock import normalize_phone, phone_matches_prefixes, verify_contact_kb
    from app.menu import reply_menu_kb
    db, settings, _ = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or not msg.contact:
        return
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang, sw, is_adm = rec["lang"], rec["lang"] == "sw", settings.is_operator(user.id)
    contact = msg.contact
    if contact.user_id is None or int(contact.user_id) != int(user.id):
        w = (
            "🚫 <b>Tafadhali bonyeza kitufe cha ✅ Done hapa chini moja kwa moja.</b>"
            if sw else
            "🚫 <b>Please tap the ✅ Done button below directly.</b>"
        )
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text=w, parse_mode=ParseMode.HTML, reply_markup=verify_contact_kb(lang))
        return
    norm = normalize_phone(contact.phone_number)
    if not norm:
        clear_await(context)
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text="⚠️ Uthibitisho umeshindikana. Jaribu tena." if sw else "⚠️ Verification failed. Please try again.", reply_markup=reply_menu_kb(lang, is_admin=is_adm))
        return
    await db.set_user_verified_phone(user.id, norm)
    clear_await(context)
    if not state or state.get("type") != "verify_phone":
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text="✅ <b>Imethibitishwa!</b>" if sw else "✅ <b>Verified!</b>", parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
        return

    pid = int(state.get("product_id") or 0)
    pact = str(state.get("pending_action") or "order")
    method = str(state.get("method") or "")

    if pact == "coupon":
        cp_code = str(state.get("coupon_code") or "").strip().upper()
        cp = await db.get_coupon_by_code(cp_code)
        c_rule = str((cp.get("allowed_country_prefixes") if cp else "") or "").strip()
        if c_rule and not phone_matches_prefixes(norm, c_rule):
            denied = (
                "🚫 <b>Samahani, promo code hii haipatikani katika nchi yako.</b>"
                if sw else
                "🚫 <b>Sorry, this promo code is not available in your country.</b>"
            )
            await send_with_retry(context.bot.send_message, chat_id=chat.id, text=denied, parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
            return
        product = await db.get_product(pid) if pid else None
        if not product or not product["is_active"] or int(product["stock_count"]) <= 0:
            await send_with_retry(context.bot.send_message, chat_id=chat.id, text="✅ <b>Imethibitishwa!</b>" if sw else "✅ <b>Verified!</b>", parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
            return
        is_v_c = product.get("vendor_id") is not None
        vip_pct = 0 if is_v_c else await db.get_user_reseller_discount(user.id)
        qty = max(1, min(int((context.user_data.get("order_qty") or {}).get(pid, 1)), int(product["stock_count"]), 10))
        from app.pricing import resolve_qty_pricing
        fl_c = 0 if is_v_c else await db.get_active_flash_pct(int(product["id"]), product.get("category"))
        bt_c = [] if is_v_c else await db.get_bundle_tiers()
        pr_c = resolve_qty_pricing(product["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=bt_c, flash_pct=fl_c)
        cp_info, _ = await db.validate_coupon(cp_code, pr_c.subtotal_usdt, user_id=user.id, product_vendor_id=product.get('vendor_id'))
        if not cp_info:
            await send_with_retry(context.bot.send_message, chat_id=chat.id, text=t("coupon_invalid", lang), parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
            return
        context.user_data["active_coupon"] = cp_info["code"]
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text="✅ <b>Imethibitishwa!</b> Promo code imetumika." if sw else "✅ <b>Verified!</b> Promo code applied.", parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
        banner = t("coupon_applied_banner", lang, code=esc(cp_info["code"]), discount=esc(cp_info["discount_usdt"]))
        is_gc = bool((context.user_data.get("gift_mode") or {}).get(pid, False))
        text_v, kb_v = await render_product_view(db, settings, product, lang, coupon_code=cp_info["code"], qty=qty, reseller_pct=vip_pct, user_id=user.id, is_gift=is_gc)
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text=f"{banner}\n\n{text_v}", parse_mode=ParseMode.HTML, reply_markup=kb_v, link_preview_options=LinkPreviewOptions(is_disabled=True))
        return

    product = await db.get_product(pid) if pid else None
    if not product:
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text="✅ <b>Imethibitishwa!</b>" if sw else "✅ <b>Verified!</b>", parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
        return
    rule = (product.get("allowed_country_prefixes") or "").strip()
    if rule and not phone_matches_prefixes(norm, rule):
        denied = (
            "🚫 <b>Samahani, ofa hii haipatikani katika nchi yako.</b>\n\n"
            "<blockquote>Unaweza kuendelea kufurahia huduma na vifurushi vyetu vya <b>Global</b> vinavyopatikana katika nchi zote.</blockquote>"
            if sw else
            "🚫 <b>Sorry, this offer is not available in your country.</b>\n\n"
            "<blockquote>You can continue enjoying our <b>Global</b> plans and services available in all countries.</blockquote>"
        )
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text=denied, parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))
        return

    ok_go = "✅ <b>Imethibitishwa!</b> Inaendelea..." if sw else "✅ <b>Verified!</b> Continuing..."
    await send_with_retry(context.bot.send_message, chat_id=chat.id, text=ok_go, parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_adm))

    if pact == "redeem":
        rc = str(state.get("redeem_code") or "").strip()
        if rc:
            from app.handlers.redeem_customer import process_redeem
            await process_redeem(update, context, rc, skip_delete=True)
        return
    if not product["is_active"]:
        return
    if pact == "order" and method in settings.enabled_payment_methods():
        await create_and_show_order(context, user, chat_id=chat.id, product_id=pid, method=method, lang=lang)
    elif pact == "wallet":
        from app.button_style import InlineKeyboardMarkup, make_button
        kb = InlineKeyboardMarkup([[make_button("👛 Endelea Kulipa kwa Wallet" if sw else "👛 Continue with Wallet", f"o:wal:{pid}", "success")]])
        await send_with_retry(context.bot.send_message, chat_id=chat.id, text="👇 Bonyeza kuendelea na Wallet:" if sw else "👇 Tap to continue Wallet checkout:", reply_markup=kb)




async def trigger_dalipay_order_push(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    order_id: int,
    provider: str,
    raw_phone: str,
    lang: str,
    *,
    query=None,
    chat_id: int | None = None,
) -> bool:
    """Send a Dalipay USSD Push for a PENDING DALIPAY order and render status UI."""
    from app.dalipay import make_external_id, normalize_provider, normalize_tz_phone, provider_display_name

    db, settings, verifier = _deps(context)
    dp = context.application.bot_data.get("dalipay")
    sw = lang == "sw"
    tgt_chat = chat_id or (query.message.chat_id if (query and query.message) else user.id)

    async def _reply(txt: str, kb=None, alert: bool = False) -> None:
        if query:
            if alert:
                await query.answer(txt[:190], show_alert=True)
            else:
                await _safe_edit(query, txt, kb)
        else:
            await send_with_retry(
                context.bot.send_message,
                chat_id=tgt_chat,
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    order = await db.get_order(order_id)
    if not order or int(order["user_id"]) != int(user.id) or order["payment_method"] != "DALIPAY":
        await _reply(t("order_not_found", lang), alert=True)
        return False
    if order["status"] != "PENDING":
        await _reply(t("verify_already_done", lang), alert=True)
        return False
    if dp is None or not getattr(dp, "is_configured", False):
        await _reply("⚠️ Dalipay AutoPay haijaunganishwa kwa sasa." if sw else "⚠️ Dalipay AutoPay is currently unavailable.", alert=True)
        return False

    canon_prov = normalize_provider(provider)
    phone = normalize_tz_phone(raw_phone)
    if not canon_prov or not phone:
        await _reply(
            "⚠️ Tafadhali ingiza namba sahihi ya simu ya Tanzania (mfano <code>0712345678</code>)."
            if sw else "⚠️ Please enter a valid Tanzanian mobile number (e.g. <code>0712345678</code>).",
            kb=cancel_await_kb(lang),
        )
        return False

    pushed_at = int(order.get("dalipay_pushed_at") or 0)
    if order.get("dalipay_status") == "processing" and pushed_at > 0 and (int(time.time()) - pushed_at) < 15:
        await _reply(
            "⏳ Ombi la PIN limeshatumwa sekunde chache zilizopita — angalia simu yako au subiri sekunde 15."
            if sw else "⏳ USSD prompt was already sent a few seconds ago — check your phone or wait 15s.",
            alert=True,
        )
        return False

    clear_await(context)
    if query:
        await query.answer("📲 Inatuma ombi la PIN kwenye simu yako..." if sw else "📲 Sending PIN prompt to your phone...")
    else:
        await send_with_retry(
            context.bot.send_message,
            chat_id=tgt_chat,
            text=(
                f"⏳ Inatuma ombi la malipo ({esc(provider_display_name(canon_prov))}) kwenda <code>{esc(phone)}</code>..."
                if sw
                else f"⏳ Sending USSD Push ({esc(provider_display_name(canon_prov))}) to <code>{esc(phone)}</code>..."
            ),
            parse_mode=ParseMode.HTML,
        )

    ext_id = make_external_id("ORD", order["order_code"])
    res = await dp.ainitiate_collection(
        account_number=phone,
        amount_tzs=int(order.get("expected_amount_tzs") or 0),
        provider=canon_prov,
        external_id=ext_id,
        customer_name=getattr(user, "full_name", "") or "",
    )
    if not res.get("ok"):
        err_msg = str(res.get("error") or "Gateway error")
        await db.mark_dalipay_order_failed(order_id, err_msg)
        fresh = await db.get_order(order_id) or order
        await _reply(
            _payment_text(fresh, "DALIPAY", settings, lang),
            order_payment_kb(order_id, lang, method="DALIPAY", dalipay_pushed=False),
        )
        return False

    updated = await db.record_dalipay_order_push(
        order_id,
        uuid=res["uuid"],
        reference=res.get("reference", ""),
        external_id=res.get("external_id", ext_id),
        provider=canon_prov,
        phone=phone,
        status=res.get("status", "processing"),
    ) or order

    if res.get("status") == "success":
        await verifier.handle_dalipay_event(context.bot, res)
        fresh_paid = await db.get_order(order_id) or updated
        if fresh_paid.get("status") in ("PAID", "PAID_NO_STOCK"):
            await _reply(
                f"✅ <b>#{esc(fresh_paid['order_code'])}</b> — {status_label('PAID', lang)}",
                back_home_kb(lang),
            )
            return True

    txt_p = _payment_text(updated, "DALIPAY", settings, lang)
    kb_p = order_payment_kb(order_id, lang, method="DALIPAY", dalipay_pushed=True)
    if query:
        await _safe_edit(query, txt_p, kb_p)
    else:
        sent = await send_with_retry(
            context.bot.send_message,
            chat_id=tgt_chat,
            text=txt_p,
            parse_mode=ParseMode.HTML,
            reply_markup=kb_p,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        if getattr(sent, "message_id", None):
            await db.set_order_payment_message_id(order_id, sent.message_id)
            untrack_ui_msg(context, tgt_chat, sent.message_id)
    return True


async def process_dalipay_phone_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: dict[str, Any],
) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    db, _settings, _ = _deps(context)
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang = rec["lang"]
    order_id = int(state.get("order_id") or 0)
    provider = str(state.get("provider") or "")
    raw_phone = (msg.text or "").strip()
    await trigger_dalipay_order_push(
        context, user, order_id, provider, raw_phone, lang, chat_id=msg.chat_id
    )


async def create_and_show_order(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    chat_id: int,
    product_id: int,
    method: str,
    lang: str,
    payer_id: str | None = None,
    query=None,
    coupon_code: str | None = None,
    qty: int | None = None,
) -> bool:
    """Create the order at the exact package price and show the payment instructions.
    `query` given -> the callback message is edited in place; otherwise a new message is sent."""
    db, settings, _ = _deps(context)
    bot = context.bot

    async def refuse(key: str) -> None:
        if query:
            await query.answer(t(key, lang), show_alert=True)
        else:
            await send_with_retry(bot.send_message, chat_id=chat_id, text=t(key, lang))

    if not await ensure_product_country_access(
        context, user, chat_id, product_id, lang, pending_action="order", method=method, query=query
    ):
        return False
    prod_pre = await db.get_product(product_id)
    if qty is not None and qty > 0:
        context.user_data.setdefault("order_qty", {})[product_id] = max(1, min(10, int(qty)))
    cp_raw_o = coupon_code if coupon_code else context.user_data.get("active_coupon")
    cp_for_order = cp_raw_o
    if cp_raw_o and prod_pre and prod_pre.get("vendor_id") is not None:
        _vc_ok, _vc_st = await db.validate_coupon(
            cp_raw_o, prod_pre["price_usdt"], user_id=user.id, product_vendor_id=prod_pre.get("vendor_id")
        )
        if _vc_st != "ok" or not _vc_ok:
            cp_for_order = None
    try:
        order = await db.create_order(
            user_id=user.id,
            chat_id=chat_id,
            product_id=product_id,
            payment_method=method,
            expire_minutes=settings.selcom_order_expire_minutes if method in (SELCOM, "DALIPAY") else settings.order_expire_minutes,
            lang=lang,
            grace_minutes=settings.late_payment_grace_minutes,
            payer_binance_id=payer_id,
            max_unpaid=settings.max_unpaid_orders,
            unpaid_window_minutes=settings.unpaid_window_minutes,
            default_tzs_rate=settings.usdt_to_tzs_rate,
            max_awaiting=settings.max_awaiting_approval,
            coupon_code=cp_for_order,
            quantity=int((context.user_data.get("order_qty") or {}).get(product_id, 1)),
            is_gift=bool((context.user_data.get("gift_mode") or {}).get(product_id, False)),
        )
    except ManualApprovalLimit:
        await refuse("selcom_limit")
        return False
    except OrderLimitReached:
        await refuse("order_limit")
        return False
    except CouponInvalidError:
        context.user_data.pop("active_coupon", None)
        await refuse("coupon_invalid")
        return False
    if not order:
        await refuse("out_of_stock_alert")
        return False
    context.user_data.pop("active_coupon", None)
    context.user_data.pop("order_qty", None)
    context.user_data.pop("gift_mode", None)

    if query:
        await query.answer()

    # an older open order was replaced: its payment message must not stay payable
    for old in order.pop("superseded", []):
        mid = old.get("payment_message_id")
        if not mid or (query and query.message and query.message.message_id == mid):
            continue
        try:
            await bot.edit_message_text(
                chat_id=old["chat_id"],
                message_id=int(mid),
                text=t("order_superseded_closed", lang, order_code=esc(old["order_code"])),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass

    text = _payment_text(order, method, settings, lang)
    has_qr = method == SELCOM and bool(await db.get_setting("selcom_qr_file_id", ""))
    kb = order_payment_kb(order["id"], lang, method, has_selcom_qr=has_qr)
    message_id: int | None = None
    if query:
        await _safe_edit(query, text, kb)
        message_id = query.message.message_id if query.message else None
    else:
        sent = await send_with_retry(
            bot.send_message,
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        message_id = sent.message_id
    if message_id:
        await db.set_order_payment_message_id(order["id"], message_id)
        untrack_ui_msg(context, chat_id, message_id)
    return True


def _xui_trial_params(settings, product: dict | None = None) -> dict:
    def_gb = float(getattr(settings, "xui_trial_gb", 0.5) or 0.5)
    def_hrs = int(getattr(settings, "xui_trial_hours", 24) or 24)
    gb_val = def_gb
    hrs_val = def_hrs
    if product is not None:
        if product.get("xui_trial_gb") is not None and float(product.get("xui_trial_gb") or 0) > 0:
            gb_val = float(product["xui_trial_gb"])
        if product.get("xui_trial_hours") is not None and int(product.get("xui_trial_hours") or 0) > 0:
            hrs_val = int(product["xui_trial_hours"])
        ib_id = int(product.get("xui_inbound_id") or 0)
        proto = str(product.get("xui_protocol") or settings.xui_protocol or "vmess").strip().lower()
        if proto not in ("vless", "vmess", "trojan"):
            proto = "vmess"
        host = str(product.get("xui_host") or settings.xui_host or "").strip()
        sni = str(product.get("xui_sni") or "").strip()
        port = int(product.get("xui_port") or settings.xui_port or 443)
        return {
            "product_id": int(product["id"]),
            "inbound_id": ib_id,
            "gb": gb_val,
            "hours": hrs_val,
            "protocol": proto,
            "host": host,
            "sni": sni,
            "port": port,
        }
    ib_id = int(getattr(settings, "xui_trial_inbound_id", 0) or settings.xui_inbound_id or 0)
    proto = str(getattr(settings, "xui_trial_protocol", "") or settings.xui_protocol or "vmess").strip().lower()
    if proto not in ("vless", "vmess", "trojan"):
        proto = "vmess"
    host = str(getattr(settings, "xui_trial_host", "") or settings.xui_host or "").strip()
    sni = str(getattr(settings, "xui_trial_sni", "") or "").strip()
    port = int(getattr(settings, "xui_trial_port", 0) or settings.xui_port or 443)
    return {
        "product_id": 0,
        "inbound_id": ib_id,
        "gb": gb_val,
        "hours": hrs_val,
        "protocol": proto,
        "host": host,
        "sni": sni,
        "port": port,
    }


async def _xui_trial_eligible(db, settings, xui, user_id: int) -> bool:
    if not bool(getattr(settings, "xui_trial_enabled", False)):
        return False
    if xui is None or not getattr(xui, "configured", False):
        return False
    if db.is_user_banned_fast(user_id):
        return False
    p_def = _xui_trial_params(settings)
    if p_def["gb"] <= 0 or p_def["hours"] <= 0:
        return False
    max_t = int(getattr(settings, "xui_trial_max_per_user", 3) or 0)
    if max_t > 0 and await db.count_user_xui_trial_claims(user_id) >= max_t:
        return False
    t_prods = await db.list_xui_trial_products()
    if t_prods:
        claimed_pids = {
            int(c["product_id"])
            for c in await db.list_user_xui_trial_claims(user_id)
            if c.get("status") == "CLAIMED"
        }
        return any(int(pr["id"]) not in claimed_pids for pr in t_prods)
    if p_def["inbound_id"] <= 0:
        return False
    return not await db.has_claimed_xui_trial(user_id, 0)


def _fmt_trial_gb(gb_val: float) -> str:
    if gb_val < 1.0:
        return f"{int(round(gb_val * 1024))} MB ({gb_val:g} GB)"
    return f"{gb_val:g} GB"


def _render_trial_picker(
    lang: str,
    user_id: int,
    settings,
    t_prods: list[dict],
    claims_by_pid: dict[int, dict],
) -> tuple[str, InlineKeyboardMarkup]:
    gb_s = _fmt_trial_gb(float(getattr(settings, "xui_trial_gb", 0.5) or 0.5))
    hrs_s = int(getattr(settings, "xui_trial_hours", 24) or 24)
    max_t = int(getattr(settings, "xui_trial_max_per_user", 3) or 0)
    claimed_cnt = sum(1 for c in claims_by_pid.values() if c.get("status") == "CLAIMED")
    cap_line = (
        f"\n🔢 <b>Umetumia:</b> <code>{claimed_cnt}/{max_t}</code>"
        if (lang == "sw" and max_t > 0)
        else (f"\n🔢 <b>Used:</b> <code>{claimed_cnt}/{max_t}</code>" if max_t > 0 else "")
    )
    if lang == "sw":
        txt = (
            "🎁 <b>Chagua Bidhaa ya Kujaribu Bure (3x-ui Free Trial)</b>\n\n"
            "<blockquote>"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code> · ⏳ <b>Muda:</b> <code>{hrs_s} masaa</code>"
            f"{cap_line}\n"
            "♻️ <b>Auto-Revoke:</b> Ukijaribu bidhaa mpya, trial ya awali inafutwa moja kwa moja (1 active kwa wakati mmoja).\n"
            f"🔒 <b>Telegram ID Lock:</b> <code>{user_id}</code> (Mara 1 kwa kila bidhaa)"
            "</blockquote>\n\n"
            "👇 <i>Chagua bidhaa unayotaka kupima kasi yake:</i>"
        )
    else:
        txt = (
            "🎁 <b>Choose a Product to Test (3x-ui Free Trial)</b>\n\n"
            "<blockquote>"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code> · ⏳ <b>Duration:</b> <code>{hrs_s} hours</code>"
            f"{cap_line}\n"
            "♻️ <b>Auto-Revoke:</b> Claiming a new product automatically revokes your previous active trial (1 active at a time).\n"
            f"🔒 <b>Telegram ID Lock:</b> <code>{user_id}</code> (1 per product)"
            "</blockquote>\n\n"
            "👇 <i>Select a product below to test its speed:</i>"
        )
    rows = []
    for pr in t_prods:
        pid = int(pr["id"])
        pname = pr["name_sw"] if lang == "sw" else pr["name_en"]
        cl = claims_by_pid.get(pid)
        p_gb_s = f"{float(pr['xui_trial_gb']):g}GB" if (pr.get("xui_trial_gb") and float(pr["xui_trial_gb"]) > 0) else ""
        p_hr_s = f"{int(pr['xui_trial_hours'])}h" if (pr.get("xui_trial_hours") and int(pr["xui_trial_hours"]) > 0) else ""
        spec_s = f" [{p_gb_s}{'/' if (p_gb_s and p_hr_s) else ''}{p_hr_s}]" if (p_gb_s or p_hr_s) else ""
        if cl and cl.get("status") == "CLAIMED":
            badge = "✅" if int(cl.get("revoked_at") or 0) == 0 else "🔒"
            lbl = f"{badge} {pname}{spec_s} ({'Ulishadai' if lang == 'sw' else 'Claimed'})"
        else:
            lbl = f"🎁 {pname}{spec_s}"
        rows.append([InlineKeyboardButton(lbl, callback_data=f"m:trial:p:{pid}")])
    rows.append([InlineKeyboardButton("🛒 Nunua Kifurushi" if lang == "sw" else "🛒 Browse Shop", callback_data="m:shop")])
    rows.append([InlineKeyboardButton("⬅️ Menyu Kuu" if lang == "sw" else "⬅️ Main Menu", callback_data="m:home")])
    return txt, InlineKeyboardMarkup(rows)


def _render_trial_card(
    lang: str,
    user_id: int,
    p: dict,
    existing_claim: dict | None = None,
    product: dict | None = None,
    has_other_active: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    pid = int(product["id"]) if product is not None else 0
    pname = (product["name_sw"] if lang == "sw" else product["name_en"]) if product is not None else ""
    title_suffix = f" — {esc(pname)}" if pname else ""
    claim_cb = f"m:trial:go:{pid}" if pid > 0 else "m:trial:go"
    back_cb = "m:trial" if pid > 0 else "m:home"
    buy_cb = f"p:v:{pid}" if pid > 0 else "m:shop"

    if existing_claim and existing_claim.get("status") == "CLAIMED":
        uri_s = str(existing_claim.get("uri") or "").strip()
        gb_s = _fmt_trial_gb(float(existing_claim.get("gb_limit") or p["gb"]))
        hrs_s = int(existing_claim.get("hours_limit") or p["hours"])
        is_rev = int(existing_claim.get("revoked_at") or 0) > 0
        rev_note = (
            "\n♻️ <i>Trial hii ilifutwa kiotomatiki ulipohamia kujaribu bidhaa nyingine.</i>"
            if (is_rev and lang == "sw")
            else ("\n♻️ <i>This trial was auto-revoked when you switched to another product.</i>" if is_rev else "")
        )
        uri_block = (
            f"\n\n🔑 <b>Config yako ya Free Trial:</b>\n<code>{esc(uri_s)}</code>"
            if (uri_s and not is_rev)
            else ""
        )
        if lang == "sw":
            txt = (
                f"🎁 <b>Free Trial Ilishatolewa{title_suffix}</b>\n\n"
                "<blockquote>"
                f"🔒 Akaunti yako (<code>{user_id}</code>) imeshapokea Free Trial ya bidhaa hii (mara 1 pekee).\n"
                f"📦 <b>Data:</b> {esc(gb_s)} · ⏳ <b>Muda:</b> {hrs_s}h"
                f"{rev_note}{uri_block}"
                "</blockquote>\n\n"
                "🛒 <i>Bonyeza hapa chini kununua kifurushi kamili.</i>"
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 Nunua Kifurushi Hiki" if pid > 0 else "🛒 Nunua Kifurushi Kamili", callback_data=buy_cb)],
                [InlineKeyboardButton("🎁 Jaribu Bidhaa Nyingine" if pid > 0 else "⬅️ Menyu Kuu", callback_data=back_cb)],
            ])
        else:
            txt = (
                f"🎁 <b>Free Trial Already Claimed{title_suffix}</b>\n\n"
                "<blockquote>"
                f"🔒 Your account (<code>{user_id}</code>) already claimed the Free Trial for this product (1 per product).\n"
                f"📦 <b>Data:</b> {esc(gb_s)} · ⏳ <b>Duration:</b> {hrs_s}h"
                f"{rev_note}{uri_block}"
                "</blockquote>\n\n"
                "🛒 <i>Tap below to purchase a full plan.</i>"
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 Buy This Plan" if pid > 0 else "🛒 Browse Full Plans", callback_data=buy_cb)],
                [InlineKeyboardButton("🎁 Try Another Product" if pid > 0 else "⬅️ Main Menu", callback_data=back_cb)],
            ])
        return txt, kb

    gb_s = _fmt_trial_gb(p["gb"])
    hrs_s = p["hours"]
    proto_s = p["protocol"].upper()
    revoke_warn = ""
    if has_other_active:
        revoke_warn = (
            "\n♻️ <b>Kumbuka:</b> Trial yako ya awali itafutwa kiotomatiki ukianzisha hii."
            if lang == "sw"
            else "\n♻️ <b>Note:</b> Your previous active trial will be auto-revoked when you claim this one."
        )
    if lang == "sw":
        txt = (
            f"🎁 <b>3x-ui VPN Free Trial{title_suffix}</b>\n\n"
            "<blockquote>"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code>\n"
            f"⏳ <b>Muda:</b> <code>{hrs_s} masaa</code>\n"
            f"🛡️ <b>Protocol:</b> <code>{esc(proto_s)}</code>\n"
            f"🔒 <b>Telegram ID Lock:</b> <code>{user_id}</code> (Mara 1 kwa bidhaa hii)"
            f"{revoke_warn}"
            "</blockquote>\n\n"
            "👇 <i>Bonyeza kitufe hapa chini kupokea config yako ya majaribio papo hapo.</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎁 Pata Free Trial Sasa", callback_data=claim_cb)],
            [InlineKeyboardButton("⬅️ Rudi", callback_data=back_cb)],
        ])
    else:
        txt = (
            f"🎁 <b>3x-ui VPN Free Trial{title_suffix}</b>\n\n"
            "<blockquote>"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code>\n"
            f"⏳ <b>Duration:</b> <code>{hrs_s} hours</code>\n"
            f"🛡️ <b>Protocol:</b> <code>{esc(proto_s)}</code>\n"
            f"🔒 <b>Telegram ID Lock:</b> <code>{user_id}</code> (1 per product)"
            f"{revoke_warn}"
            "</blockquote>\n\n"
            "👇 <i>Tap below to generate your free trial config instantly.</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎁 Claim Free Trial Now", callback_data=claim_cb)],
            [InlineKeyboardButton("⬅️ Back", callback_data=back_cb)],
        ])
    return txt, kb


def _prepend_trial_btn(kb: InlineKeyboardMarkup, lang: str) -> InlineKeyboardMarkup:
    btn = [InlineKeyboardButton(
        text=("🎁 Jaribu Bure (Free Trial)" if lang == "sw" else "🎁 Free Trial"),
        callback_data="m:trial",
    )]
    return InlineKeyboardMarkup([btn, *[list(r) for r in kb.inline_keyboard]])


async def _execute_xui_trial_claim(
    query,
    db,
    settings,
    xui_c,
    user,
    lang: str,
    product_id: int = 0,
) -> None:
    import asyncio as _tr_aio
    from app.xui_client import XuiError as _TrXuiError

    if db.is_user_banned_fast(user.id):
        await query.answer("⛔ Akaunti yako imezuiwa.", show_alert=True)
        return
    if not bool(getattr(settings, "xui_trial_enabled", False)) or xui_c is None or not getattr(xui_c, "configured", False):
        await query.answer(
            "ℹ️ Free Trial haipatikani kwa sasa." if lang == "sw" else "ℹ️ Free Trial is currently disabled.",
            show_alert=True,
        )
        return

    product: dict | None = None
    if product_id > 0:
        product = await db.get_product(product_id)
        if (
            not product
            or not product.get("is_active")
            or (product.get("approval_status") or "APPROVED") != "APPROVED"
            or (product.get("product_type") or "").upper() != "XUI"
            or not bool(product.get("xui_trial_enabled"))
            or int(product.get("xui_inbound_id") or 0) <= 0
        ):
            await query.answer(
                "ℹ️ Free Trial haipatikani kwa bidhaa hii." if lang == "sw" else "ℹ️ Free Trial is not enabled for this product.",
                show_alert=True,
            )
            return

    p = _xui_trial_params(settings, product=product)
    if p["inbound_id"] <= 0 or p["gb"] <= 0 or p["hours"] <= 0:
        await query.answer(
            "ℹ️ Free Trial haijasanidiwa kikamilifu." if lang == "sw" else "ℹ️ Free Trial is not configured yet.",
            show_alert=True,
        )
        return

    max_t = int(getattr(settings, "xui_trial_max_per_user", 3) or 0)
    res_tr = await db.reserve_xui_trial_atomic(user.id, product_id, max_trials=max_t)
    if not res_tr.get("ok"):
        err_tr = res_tr.get("error")
        if err_tr == "banned":
            await query.answer("⛔ Akaunti yako imezuiwa.", show_alert=True)
        elif err_tr == "in_progress":
            await query.answer(
                "⏳ Ombi lako la Free Trial linachakatwa..." if lang == "sw" else "⏳ Your Free Trial is being created...",
                show_alert=True,
            )
        elif err_tr == "max_reached":
            await query.answer(
                f"🔒 Umefikia kikomo cha juu cha Free Trials ({res_tr.get('max_trials')}) kwa akaunti yako."
                if lang == "sw"
                else f"🔒 You have reached the maximum of {res_tr.get('max_trials')} Free Trials for your account.",
                show_alert=True,
            )
        elif err_tr == "already_claimed":
            await query.answer(
                "🔒 Umeshawahi kuchukua Free Trial ya bidhaa hii."
                if lang == "sw"
                else "🔒 You have already claimed the Free Trial for this product.",
                show_alert=True,
            )
            txt_ex, kb_ex = _render_trial_card(lang, user.id, p, existing_claim=res_tr.get("claim"), product=product)
            await _safe_edit(query, txt_ex, kb_ex)
        else:
            await query.answer("⚠️ Imeshindikana.", show_alert=True)
        return

    await query.answer("⏳ Inatengeneza Free Trial yako..." if lang == "sw" else "⏳ Creating your Free Trial...")

    # Auto-Revoke any previously active trial on 3x-ui BEFORE creating the new one
    revoked_count = 0
    for prev in res_tr.get("revoke_targets") or []:
        prev_em = str(prev.get("client_email") or "").strip()
        prev_uid = str(prev.get("client_uuid") or "").strip()
        prev_ib = int(prev.get("inbound_id") or 0)
        prev_pid = int(prev.get("product_id") or 0)
        if not prev_em:
            continue
        try:
            await _tr_aio.to_thread(
                xui_c.delete_client,
                prev_em,
                inbound_id=prev_ib,
                client_uuid=prev_uid,
            )
        except Exception as _rexc:  # noqa: BLE001
            # Treat 404 / not-found as already deleted on panel; fail closed on network/auth errors
            _rtxt = str(_rexc).lower()
            if "404" not in _rtxt and "not found" not in _rtxt:
                await db.release_xui_trial_pending(user.id, product_id)
                logger.warning("Auto-revoke failed for user %s prev %s: %s", user.id, prev_em, _rexc)
                await _safe_edit(
                    query,
                    (
                        "⚠️ <b>Imeshindikana kufuta trial yako ya awali kwenye server.</b>\n\n"
                        "<blockquote>Tafadhali jaribu tena baada ya muda mfupi.</blockquote>"
                        if lang == "sw"
                        else "⚠️ <b>Could not revoke your previous trial right now.</b>\n\n"
                        "<blockquote>Please try again shortly.</blockquote>"
                    ),
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔄 Jaribu Tena" if lang == "sw" else "🔄 Try Again", callback_data=(f"m:trial:p:{product_id}" if product_id > 0 else "m:trial"))],
                        [InlineKeyboardButton("⬅️ Menyu Kuu" if lang == "sw" else "⬅️ Main Menu", callback_data="m:home")],
                    ]),
                )
                return
        await db.mark_xui_trial_revoked(user.id, prev_pid)
        revoked_count += 1

    exact_em = f"Trial_P{product_id}_TG_{user.id}" if product_id > 0 else f"Trial_TG_{user.id}"
    cmt = f"FreeTrial P{product_id} TG:{user.id}" if product_id > 0 else f"FreeTrial TG:{user.id}"
    try:
        prov = await _tr_aio.to_thread(
            xui_c.add_client,
            inbound_id=p["inbound_id"],
            exact_email=exact_em,
            total_gb=p["gb"],
            validity_hours=p["hours"],
            protocol=p["protocol"],
            host=p["host"],
            port=p["port"],
            sni=p["sni"],
            tg_id=user.id,
            limit_ip=1,
            comment=cmt,
        )
    except Exception as _trexc:  # noqa: BLE001
        await db.release_xui_trial_pending(user.id, product_id)
        logger.warning("3x-ui Free Trial provisioning failed for user %s (pid=%s): %s", user.id, product_id, _trexc)
        await _safe_edit(
            query,
            (
                "⚠️ <b>Imeshindikana kutengeneza Free Trial kwa sasa.</b>\n\n"
                "<blockquote>Tafadhali jaribu tena baada ya muda mfupi. Nafasi yako ya Free Trial bado ipo salama.</blockquote>"
                if lang == "sw"
                else "⚠️ <b>Could not create your Free Trial right now.</b>\n\n"
                "<blockquote>Please try again shortly. Your Free Trial slot is still available.</blockquote>"
            ),
            InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Jaribu Tena" if lang == "sw" else "🔄 Try Again", callback_data=(f"m:trial:p:{product_id}" if product_id > 0 else "m:trial"))],
                [InlineKeyboardButton("⬅️ Menyu Kuu" if lang == "sw" else "⬅️ Main Menu", callback_data="m:home")],
            ]),
        )
        return

    exp_ts_tr = int(int(prov.get("expiry_ms") or 0) // 1000)
    await db.finalize_xui_trial_claim(
        user.id,
        product_id=product_id,
        client_email=str(prov.get("email") or exact_em),
        client_uuid=str(prov.get("client_id") or ""),
        inbound_id=int(prov.get("inbound_id") or p["inbound_id"]),
        protocol=str(prov.get("protocol") or p["protocol"]),
        gb_limit=p["gb"],
        hours_limit=p["hours"],
        uri=str(prov.get("uri") or ""),
        expiry_ts=exp_ts_tr,
    )
    gb_s = _fmt_trial_gb(p["gb"])
    uri_s = str(prov.get("uri") or "")
    pname = (product["name_sw"] if lang == "sw" else product["name_en"]) if product is not None else ""
    title_s = f" ({esc(pname)})" if pname else ""
    rev_line = (
        "\n♻️ <i>Trial yako ya awali imefutwa kiotomatiki (1 active kwa wakati mmoja).</i>"
        if (revoked_count > 0 and lang == "sw")
        else ("\n♻️ <i>Your previous active trial was auto-revoked (1 active at a time).</i>" if revoked_count > 0 else "")
    )
    buy_cb = f"p:v:{product_id}" if product_id > 0 else "m:shop"
    if lang == "sw":
        done_txt = (
            f"🎉 <b>Free Trial Yako Iko Tayari{title_s}!</b>\n\n"
            "<blockquote>"
            f"👤 <b>Client:</b> <code>{esc(str(prov.get('email') or exact_em))}</code>\n"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code> · ⏳ <b>Muda:</b> <code>{p['hours']} masaa</code>\n"
            f"🛡️ <b>Protocol:</b> <code>{esc(str(prov.get('protocol') or p['protocol']).upper())}</code>\n"
            f"🔒 <b>Locked to Telegram ID:</b> <code>{user.id}</code>{rev_line}\n\n"
            f"📋 <b>Gusa kunakili Config (Import kwenye V2rayNG / NPV / Hiddify):</b>\n"
            f"<code>{esc(uri_s)}</code>"
            "</blockquote>\n\n"
            "🛒 <i>Ukifurahia kasi yetu, nunua kifurushi kamili muda wowote!</i>"
        )
        done_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Nunua Kifurushi Hiki" if product_id > 0 else "🛒 Nunua Kifurushi Kamili", callback_data=buy_cb)],
            *([[InlineKeyboardButton("🎁 Jaribu Bidhaa Nyingine", callback_data="m:trial")]] if product_id > 0 else []),
            [InlineKeyboardButton("⬅️ Menyu Kuu", callback_data="m:home")],
        ])
    else:
        done_txt = (
            f"🎉 <b>Your Free Trial Is Ready{title_s}!</b>\n\n"
            "<blockquote>"
            f"👤 <b>Client:</b> <code>{esc(str(prov.get('email') or exact_em))}</code>\n"
            f"📦 <b>Data:</b> <code>{esc(gb_s)}</code> · ⏳ <b>Duration:</b> <code>{p['hours']} hours</code>\n"
            f"🛡️ <b>Protocol:</b> <code>{esc(str(prov.get('protocol') or p['protocol']).upper())}</code>\n"
            f"🔒 <b>Locked to Telegram ID:</b> <code>{user.id}</code>{rev_line}\n\n"
            f"📋 <b>Tap to copy Config (Import in V2rayNG / NPV / Hiddify):</b>\n"
            f"<code>{esc(uri_s)}</code>"
            "</blockquote>\n\n"
            "🛒 <i>Enjoying the speed? Upgrade to a full plan anytime!</i>"
        )
        done_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Buy This Plan" if product_id > 0 else "🛒 Buy a Full Plan", callback_data=buy_cb)],
            *([[InlineKeyboardButton("🎁 Try Another Product", callback_data="m:trial")]] if product_id > 0 else []),
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="m:home")],
        ])
    await _safe_edit(query, done_txt, done_kb)




def _usage_progress_bar(used_bytes: int, total_bytes: int, width: int = 10) -> str:
    if total_bytes <= 0:
        return "♾️"
    pct = max(0.0, min(100.0, (float(used_bytes) / float(total_bytes)) * 100.0))
    filled = min(width, max(0, int(round((pct / 100.0) * width))))
    return f"{'▓' * filled}{'░' * (width - filled)} {pct:.0f}%"


def _fmt_time_left_short(exp_ts: int | None, now_ts: int, lang: str = "en") -> str:
    if not exp_ts or int(exp_ts) <= 0:
        return "Bila kikomo" if lang == "sw" else "No expiry"
    diff = int(exp_ts) - int(now_ts)
    if diff <= 0:
        return "Imeisha" if lang == "sw" else "Expired"
    days = diff // 86400
    hrs = (diff % 86400) // 3600
    mins = (diff % 3600) // 60
    if days > 0:
        return f"{days}d {hrs}h zimebaki" if lang == "sw" else f"{days}d {hrs}h left"
    if hrs > 0:
        return f"{hrs}h {mins}m zimebaki" if lang == "sw" else f"{hrs}h {mins}m left"
    return f"{max(1, mins)}m zimebaki" if lang == "sw" else f"{max(1, mins)}m left"


async def _build_active_services_view(
    db,
    xui_c,
    user_id: int,
    lang: str = "en",
) -> tuple[str, InlineKeyboardMarkup]:
    from app.product_types import fmt_gb_bytes

    now_ts = int(time.time())
    sw = lang == "sw"
    xui_ready = bool(xui_c and getattr(xui_c, "configured", False))
    orders = await db.get_user_orders(user_id, limit=30)
    claims = await db.list_user_xui_trial_claims(user_id)

    xui_orders: list[dict] = []
    seen_emails: set[str] = set()
    manual_active: list[dict] = []
    other_paid: list[dict] = []
    waiting_stock: list[dict] = []

    for o in (orders or []):
        st_o = str(o.get("status") or "").upper()
        if o.get("refunded_at"):
            continue
        if st_o == "PAID_NO_STOCK":
            waiting_stock.append(o)
            continue
        if st_o != "PAID":
            continue
        raw_ems = [e.strip() for e in str(o.get("xui_client_email") or "").split(",") if e.strip()]
        if raw_ems:
            new_ems = [e for e in raw_ems if e.lower() not in seen_emails]
            if new_ems:
                for e in new_ems:
                    seen_emails.add(e.lower())
                o_copy = dict(o)
                o_copy["_emails"] = new_ems[:3]
                xui_orders.append(o_copy)
        elif str(o.get("fulfillment_mode") or "").upper() == "MANUAL":
            if int(o.get("escrow_released") or 0) == 0:
                manual_active.append(o)
            else:
                other_paid.append(o)
        else:
            other_paid.append(o)

    xui_orders = xui_orders[:5]
    active_trials = [
        c for c in (claims or [])
        if c.get("status") == "CLAIMED"
        and int(c.get("revoked_at") or 0) == 0
        and str(c.get("client_email") or "").strip() != ""
        and (int(c.get("expiry_ts") or 0) == 0 or int(c.get("expiry_ts") or 0) > now_ts)
    ][:2]

    # Fetch all 3x-ui usages concurrently
    emails_to_fetch: list[str] = []
    for o in xui_orders:
        emails_to_fetch.extend(o["_emails"])
    for tr in active_trials:
        emails_to_fetch.append(str(tr.get("client_email") or "").strip())

    usage_map: dict[str, dict | None] = {}
    if xui_ready and emails_to_fetch:
        sem = asyncio.Semaphore(4)

        async def _fetch_one(em: str) -> tuple[str, dict | None]:
            async with sem:
                try:
                    return em, await asyncio.to_thread(xui_c.get_client_usage, em)
                except Exception:
                    return em, None

        unique_ems = list(dict.fromkeys(emails_to_fetch))
        usage_map = dict(await asyncio.gather(*(_fetch_one(em) for em in unique_ems)))

    blocks: list[str] = []
    action_rows: list[list[InlineKeyboardButton]] = []
    has_active_trial = False
    prod_cache: dict[int, dict | None] = {}

    async def _get_prod(pid_val: int) -> dict:
        if pid_val <= 0:
            return {}
        if pid_val not in prod_cache:
            prod_cache[pid_val] = await db.get_product(pid_val)
        return prod_cache[pid_val] or {}

    # 1. Active 3x-ui VPN & XUI_FILE (.npvt) services
    for o in xui_orders:
        oid = int(o["id"])
        pname = esc(str(o.get("product_name_snapshot") or "3x-ui Plan"))
        ocode = str(o.get("order_code") or oid)
        is_npv = bool(o.get("qr_stock_id"))
        icon = "📁" if is_npv else "🛡️"
        sub_lines: list[str] = []
        any_live_or_recent = False
        needs_renew = False

        for em in o["_emails"]:
            st = usage_map.get(em) if xui_ready else None
            if not xui_ready:
                any_live_or_recent = True
                sub_lines.append(f"• <code>{esc(em)}</code> · 🟢 Active")
                continue
            if not st:
                continue

            used_b = int(st.get("used_bytes") or 0)
            tot_b = int(st.get("total_bytes") or 0)
            rem_b = st.get("rem_bytes")
            exp_ts = st.get("expiry_ts")
            enabled = bool(st.get("enable", True))

            expired = bool(exp_ts and int(exp_ts) <= now_ts)
            exhausted = bool(tot_b > 0 and rem_b is not None and int(rem_b) <= 0)
            if expired and (now_ts - int(exp_ts)) > 7 * 86400:
                continue

            any_live_or_recent = True
            expiring_soon = bool(exp_ts and not expired and (int(exp_ts) - now_ts) <= 48 * 3600)
            low_data = bool(tot_b > 0 and not exhausted and (float(used_b) / float(tot_b)) >= 0.85)

            if not enabled or expired or exhausted:
                st_lbl = "🔴 Imeisha / Disabled" if sw else "🔴 Expired / Off"
                needs_renew = True
            elif expiring_soon or low_data:
                st_lbl = "🟡 Inakaribia kuisha" if sw else "🟡 Expiring soon"
                needs_renew = True
            else:
                st_lbl = "🟢 Active"

            bar = _usage_progress_bar(used_b, tot_b)
            used_s = fmt_gb_bytes(used_b)
            if tot_b > 0:
                q_s = (
                    f"{bar} · <b>{used_s}</b> / {fmt_gb_bytes(tot_b)} (Imebaki: <b>{fmt_gb_bytes(rem_b)}</b>)"
                    if sw
                    else f"{bar} · <b>{used_s}</b> / {fmt_gb_bytes(tot_b)} (Left: <b>{fmt_gb_bytes(rem_b)}</b>)"
                )
            else:
                q_s = (
                    f"♾️ Imetumika: <b>{used_s}</b> · <b>Bila kikomo</b>"
                    if sw
                    else f"♾️ Used: <b>{used_s}</b> · <b>Unlimited</b>"
                )
            left_s = _fmt_time_left_short(exp_ts, now_ts, lang)
            exp_utc = _fmt_utc_full(exp_ts) if exp_ts else "-"
            sub_lines.append(
                f"• <code>{esc(em)}</code> ({st_lbl})\n"
                f"  📊 {q_s}\n"
                f"  ⏳ {esc(left_s)} ({esc(exp_utc)} UTC)"
            )

        if any_live_or_recent and sub_lines:
            ar_tag = " · 🔁 Auto-Renew" if int(o.get("auto_renew") or 0) == 1 else ""
            blocks.append("<blockquote>" + f"{icon} <b>{pname}</b> (<code>#{esc(ocode)}</code>{ar_tag})\n" + "\n".join(sub_lines) + "</blockquote>")
            if len(action_rows) < 6:
                rnw_tid = int(o.get("renew_target_order_id") or oid)
                rnw_lbl = (f"🔄 Renew #{ocode}" if needs_renew else f"🔄 Ongeza #{ocode}") if sw else f"🔄 Renew #{ocode}"
                action_rows.append([
                    InlineKeyboardButton(rnw_lbl, callback_data=f"o:rnw:{rnw_tid}"),
                    InlineKeyboardButton(f"📄 #{ocode}", callback_data=f"o:v:{oid}"),
                ])

    # 2. Active Free Trials
    for tr in active_trials:
        tem = str(tr.get("client_email") or "").strip()
        st_t = usage_map.get(tem) if xui_ready else None
        if xui_ready and not st_t:
            continue
        if st_t:
            exp_t = st_t.get("expiry_ts")
            if exp_t and int(exp_t) <= now_ts:
                continue
            used_b = int(st_t.get("used_bytes") or 0)
            tot_b = int(st_t.get("total_bytes") or 0)
            rem_b = st_t.get("rem_bytes")
            bar = _usage_progress_bar(used_b, tot_b)
            used_s = fmt_gb_bytes(used_b)
            q_t = (
                f"{bar} · <b>{used_s}</b> / {fmt_gb_bytes(tot_b)} (Imebaki: <b>{fmt_gb_bytes(rem_b)}</b>)"
                if (tot_b > 0 and sw)
                else f"{bar} · <b>{used_s}</b> / {fmt_gb_bytes(tot_b)} (Left: <b>{fmt_gb_bytes(rem_b)}</b>)"
                if tot_b > 0
                else f"♾️ Used: <b>{used_s}</b>"
            )
            left_t = _fmt_time_left_short(exp_t, now_ts, lang)
            t_txt = f"🎁 <b>Free Trial</b> (🟢 Active)\n• <code>{esc(tem)}</code>\n  📊 {q_t}\n  ⏳ {esc(left_t)}"
        else:
            t_txt = f"🎁 <b>Free Trial</b> (🟢 Active)\n• <code>{esc(tem)}</code>"
        blocks.append("<blockquote>" + t_txt + "</blockquote>")
        has_active_trial = True

    # 3. Active Manual / Vendor Escrow Services
    for o in manual_active[:3]:
        oid = int(o["id"])
        pname = esc(str(o.get("product_name_snapshot") or "Service"))
        ocode = str(o.get("order_code") or oid)
        if o.get("vendor_delivered_at"):
            m_st = "📦 Imefikishwa — Thibitisha" if sw else "📦 Delivered — Confirm Receipt"
        else:
            m_st = "⏳ Inaandaliwa na Muuzaji" if sw else "⏳ In Progress with Seller"
        blocks.append(
            "<blockquote>"
            f"🛠️ <b>{pname}</b> (<code>#{esc(ocode)}</code>)\n"
            f"  {m_st}"
            "</blockquote>"
        )
        if len(action_rows) < 6:
            action_rows.append([
                InlineKeyboardButton(f"💬 Chat #{ocode}", callback_data=f"och:open:{oid}"),
                InlineKeyboardButton(f"📄 #{ocode}", callback_data=f"o:v:{oid}"),
            ])

    # 4. Active eSIM, SSH_FILE, CODE, FILE & Gift Services
    type_icons = {
        "ESIM": "📶",
        "SSH_FILE": "🔐",
        "CODE": "🔑",
        "FILE": "📄",
        "MANUAL": "🛠️",
    }
    other_shown = 0
    for o in other_paid:
        if other_shown >= 5:
            break
        pid = int(o.get("product_id") or 0)
        prod = await _get_prod(pid)
        ptype = str(prod.get("product_type") or "ESIM").upper()
        v_days = int(prod.get("validity_days") or 0)
        base_ts = int(o.get("delivered_at") or o.get("paid_at") or 0)
        if base_ts <= 0:
            continue

        is_gift = bool(o.get("is_gift"))
        if v_days > 0:
            exp_ts = base_ts + v_days * 86400
            if exp_ts <= now_ts:
                continue
            left_s = _fmt_time_left_short(exp_ts, now_ts, lang)
            exp_utc = _fmt_utc_full(exp_ts)
            expiring_soon = (exp_ts - now_ts) <= 48 * 3600
            st_badge = ("🟡 Inakaribia kuisha" if sw else "🟡 Expiring soon") if expiring_soon else "🟢 Active"
            time_line = f"{st_badge} · ⏳ {esc(left_s)} ({esc(exp_utc)} UTC)"
        else:
            # No validity_days set: show recent non-eSIM digital items / gifts (last 14 days; SSH_FILE 30 days)
            window_days = 30 if ptype == "SSH_FILE" else (14 if (ptype in ("CODE", "FILE") or is_gift) else 0)
            if window_days <= 0 or (now_ts - base_ts) > window_days * 86400:
                continue
            deliv_utc = _fmt_utc_full(base_ts)
            time_line = (
                f"🟢 Active · 📅 Ilipokelewa {esc(deliv_utc)} UTC"
                if sw
                else f"🟢 Active · 📅 Delivered {esc(deliv_utc)} UTC"
            )

        other_shown += 1
        oid = int(o["id"])
        pname = esc(str(o.get("product_name_snapshot") or prod.get("name_en") or "Service"))
        ocode = str(o.get("order_code") or oid)
        icon = "🎁" if is_gift else type_icons.get(ptype, "📦")
        blocks.append(
            "<blockquote>"
            f"{icon} <b>{pname}</b> (<code>#{esc(ocode)}</code>{' · 🔁 Auto-Renew' if int(o.get('auto_renew') or 0) == 1 else ''})\n"
            f"  {time_line}"
            "</blockquote>"
        )
        if len(action_rows) < 6:
            if is_gift:
                btn_lbl = f"🎁 #{ocode} · {'Code' if sw else 'Gift Code'}"
            elif ptype == "ESIM":
                btn_lbl = f"📲 #{ocode} · {'QR / Maelezo' if sw else 'QR / Details'}"
            elif ptype in ("SSH_FILE", "FILE"):
                btn_lbl = f"📁 #{ocode} · {'Faili / Maelezo' if sw else 'File / Details'}"
            else:
                btn_lbl = f"🔑 #{ocode} · {'Ona Maelezo' if sw else 'View Details'}"
            action_rows.append([InlineKeyboardButton(btn_lbl, callback_data=f"o:v:{oid}")])

    # 5. Paid orders awaiting stock / refund
    for o in waiting_stock[:2]:
        oid = int(o["id"])
        pname = esc(str(o.get("product_name_snapshot") or "Order"))
        ocode = str(o.get("order_code") or oid)
        w_txt = "⏳ Inasubiri Stock (au Refund kwenda Wallet)" if sw else "⏳ Awaiting Stock (or Refund to Wallet)"
        blocks.append(f"<blockquote>⏳ <b>{pname}</b> (<code>#{esc(ocode)}</code>)\n  {w_txt}</blockquote>")
        if len(action_rows) < 6:
            action_rows.append([InlineKeyboardButton(f"📄 #{ocode}", callback_data=f"o:v:{oid}")])

    header = (
        "📡 <b>Huduma Zangu Hai (Active Services)</b>\n\n"
        if sw
        else "📡 <b>My Active Services</b>\n\n"
    )
    if not blocks:
        empty_b = (
            "<blockquote>Huna huduma iliyo hai sasa hivi. Unaweza kununua kifurushi kipya au kuangalia historia kwenye Oda Zangu.</blockquote>"
            if sw
            else "<blockquote>You have no active services right now. Browse the shop to activate a plan or view past orders in My Orders.</blockquote>"
        )
        kb_empty = InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Nunua Kifurushi" if sw else "🛒 Browse Shop", callback_data="m:shop")],
            [
                InlineKeyboardButton("📦 Oda Zangu" if sw else "📦 My Orders", callback_data="m:orders"),
                InlineKeyboardButton("⬅️ Menyu Kuu" if sw else "⬅️ Main Menu", callback_data="m:home"),
            ],
        ])
        return header + empty_b, kb_empty

    # Telegram 4096-char safety guard
    body_parts: list[str] = []
    total_len = len(header)
    hidden = 0
    for b in blocks:
        if total_len + len(b) + 2 > 3750:
            hidden += 1
            continue
        body_parts.append(b)
        total_len += len(b) + 2
    if hidden > 0:
        more_note = (
            f"\n\n<i>+ huduma nyingine {hidden} — angalia zote kwenye Oda Zangu.</i>"
            if sw
            else f"\n\n<i>+ {hidden} more active services — view all in My Orders.</i>"
        )
    else:
        more_note = ""

    if has_active_trial:
        action_rows.append([
            InlineKeyboardButton(
                "⬆️ Nunua Kifurushi Kamili" if sw else "⬆️ Upgrade to Full Plan",
                callback_data="m:shop",
            )
        ])

    action_rows.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="m:xusage_me"),
        InlineKeyboardButton("📦 Oda Zangu" if sw else "📦 My Orders", callback_data="m:orders"),
    ])
    action_rows.append([
        InlineKeyboardButton("🛒 Duka / Shop" if sw else "🛒 Browse Shop", callback_data="m:shop"),
        InlineKeyboardButton("⬅️ Menyu Kuu" if sw else "⬅️ Main Menu", callback_data="m:home"),
    ])
    return header + "\n\n".join(body_parts) + more_note, InlineKeyboardMarkup(action_rows)


async def _build_xui_live_status_text(db, xui_c, user_id: int, lang: str = "en") -> str:
    txt, _ = await _build_active_services_view(db, xui_c, user_id, lang)
    return txt


async def _list_xui_switch_targets(db: Database, order: dict[str, Any], cur_prod: dict[str, Any]) -> list[dict[str, Any]]:
    """Return eligible alternative XUI server/SNI products (same or lower price & quota — no free upgrades)."""
    from decimal import Decimal

    if not cur_prod or str(cur_prod.get("product_type") or "").upper() != "XUI":
        return []
    cur_ib = int(order.get("xui_inbound_id") or cur_prod.get("xui_inbound_id") or 0)
    cur_host = str(cur_prod.get("xui_host") or "").strip().lower()
    cur_sni = str(cur_prod.get("xui_sni") or "").strip().lower()
    cur_port = int(cur_prod.get("xui_port") or 443)
    try:
        cur_price = Decimal(str(cur_prod.get("price_usdt") or "0"))
    except Exception:
        cur_price = Decimal("0")
    cur_gb = float(cur_prod.get("xui_gb_limit") or 0)
    cur_days = int(cur_prod.get("validity_days") or 0)

    from app.country_lock import parse_country_lock, phone_matches_prefixes
    uid_sw = int(order.get("user_id") or 0)
    vphone_sw = await db.get_user_verified_phone(uid_sw) if uid_sw > 0 else ""
    cur_local = bool(cur_prod.get("local_price_only"))

    all_prods = await db.list_products(include_inactive=False)
    targets: list[dict[str, Any]] = []
    for p in all_prods:
        if int(p["id"]) == int(cur_prod["id"]):
            continue
        if str(p.get("product_type") or "").upper() != "XUI":
            continue
        if bool(p.get("local_price_only")) and not cur_local:
            continue
        t_rule = str(p.get("allowed_country_prefixes") or "").strip()
        if t_rule:
            t_mode, t_prefs = parse_country_lock(t_rule)
            if t_mode != "global" and t_prefs:
                if not vphone_sw or not phone_matches_prefixes(vphone_sw, t_rule):
                    continue
        t_ib = int(p.get("xui_inbound_id") or 0)
        t_host = str(p.get("xui_host") or "").strip().lower()
        t_sni = str(p.get("xui_sni") or "").strip().lower()
        t_port = int(p.get("xui_port") or 443)
        if t_ib <= 0 or not t_host:
            continue
        # Must differ in at least inbound, host, sni, or port
        if (t_ib, t_host, t_sni, t_port) == (cur_ib, cur_host, cur_sni, cur_port):
            continue
        try:
            t_price = Decimal(str(p.get("price_usdt") or "0"))
        except Exception:
            continue
        if cur_price > 0 and t_price > cur_price:
            continue
        t_gb = float(p.get("xui_gb_limit") or 0)
        if cur_gb > 0 and (t_gb <= 0 or t_gb > cur_gb):
            continue
        t_days = int(p.get("validity_days") or 0)
        if cur_days > 0 and (t_days <= 0 or t_days > cur_days):
            continue
        targets.append(p)
    return targets[:8]


async def _render_order_detail_view(
    db: Database, settings: Settings, order: dict[str, Any], lang: str
) -> tuple[str, InlineKeyboardMarkup]:
    prod = await db.get_product(int(order["product_id"])) if order.get("product_id") else None
    prod = prod or {}
    ptype = str(prod.get("product_type") or "ESIM").upper()
    v_days = int(prod.get("validity_days") or 0)
    is_paid_active = str(order.get("status") or "").upper() == "PAID" and not order.get("refunded_at")

    can_auto_renew = (
        is_paid_active
        and not order.get("is_gift")
        and v_days > 0
        and ptype != "MANUAL"
        and not prod.get("local_price_only")
    )
    uuids_list = [u.strip() for u in str(order.get("xui_client_uuid") or "").split(",") if u.strip()]
    can_switch_xui = (
        is_paid_active
        and ptype == "XUI"
        and len(uuids_list) == 1
        and bool(order.get("xui_config_uri"))
        and not order.get("qr_stock_id")
    )

    tx_line = f"\n🔑 <b>TX ID:</b> <code>{esc(order['tx_id'])}</code>" if order.get("tx_id") else ""
    ar_line = ""
    if can_auto_renew:
        ar_st = ("✅ IMEWASHWA (ON)" if lang == "sw" else "✅ ON") if int(order.get("auto_renew") or 0) == 1 else ("⭕ IMEZIMWA (OFF)" if lang == "sw" else "⭕ OFF")
        ar_line = f"\n🔁 <b>Auto-Renew (Wallet):</b> {ar_st}"

    text = (
        f"🧾 <b>Order #{esc(order['order_code'])}</b>\n\n"
        "<blockquote>"
        f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
        + (
            "🎟️ <b>Redeemed with a code</b>\n"
            if order["payment_method"] == "REDEEM"
            else (
                lambda _amt: f"💰 <b>Amount:</b> <code>{esc(_amt.rsplit(' ', 1)[0])}</code>"
                + (f" {esc(_amt.rsplit(' ', 1)[1])}" if " " in _amt else "")
                + "\n"
            )(order_amount_text(order))
        )
        + f"💳 <b>Method:</b> {esc(method_label(order['payment_method'], lang))}\n"
        f"📌 <b>Status:</b> {status_label(order['status'], lang)}\n"
        f"📅 <b>Created:</b> {_fmt_utc_full(order['created_at'])} UTC"
        f"{ar_line}"
        f"{tx_line}"
        "</blockquote>"
    )
    kb = order_detail_kb(
        order,
        lang,
        grace_minutes=settings.late_payment_grace_minutes,
        can_auto_renew=can_auto_renew,
        can_switch_xui=can_switch_xui,
    )
    return text, kb


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat or chat.type != "private":
        return
    db, settings, _ = _deps(context)
    if db.is_user_banned_fast(user.id):
        return
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]

    cd_map = context.application.bot_data.setdefault("_xui_usage_cd", {})
    cd_key = ("cmd_status", int(user.id))
    now_m = time.monotonic()
    if now_m - float(cd_map.get(cd_key, 0.0)) < 10.0:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text="⏳ Subiri sekunde 10 kabla ya kuangalia tena." if lang == "sw" else "⏳ Please wait 10 seconds before checking again.",
        )
        return
    cd_map[cd_key] = now_m
    if len(cd_map) > 500:
        for _k in [k for k, ts in cd_map.items() if now_m - ts > 60.0]:
            cd_map.pop(_k, None)

    xui_c = context.application.bot_data.get("xui")
    txt, kb = await _build_active_services_view(db, xui_c, user.id, lang)
    await send_with_retry(
        context.bot.send_message,
        chat_id=chat.id,
        text=txt,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def services_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await status_cmd(update, context)


async def trial_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat or chat.type != "private":
        return
    db, settings, _ = _deps(context)
    if db.is_user_banned_fast(user.id):
        return
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    xui_c = context.application.bot_data.get("xui")
    is_admin = settings.is_operator(user.id)
    if not is_admin and await _is_locked(db):
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text="🔒 Duka limefungwa kwa muda / The store is temporarily locked.",
            parse_mode=ParseMode.HTML,
        )
        return
    t_prods = await db.list_xui_trial_products()
    if bool(getattr(settings, "xui_trial_enabled", False)) and xui_c is not None and getattr(xui_c, "configured", False) and t_prods:
        claims = {int(c["product_id"]): c for c in await db.list_user_xui_trial_claims(user.id)}
        txt, kb = _render_trial_picker(lang, user.id, settings, t_prods, claims)
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=txt,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    existing = await db.get_xui_trial_claim(user.id, 0)
    p = _xui_trial_params(settings)
    if not existing and (
        not bool(getattr(settings, "xui_trial_enabled", False))
        or xui_c is None
        or not getattr(xui_c, "configured", False)
        or p["inbound_id"] <= 0
    ):
        msg_off = (
            "ℹ️ Free Trial haipatikani kwa sasa. Tumia duka kuona vifurushi vilivyopo."
            if lang == "sw"
            else "ℹ️ Free Trial is not available right now. Browse the shop to view available plans."
        )
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=msg_off,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t("btn_buy", lang), callback_data="m:shop")]]),
        )
        return
    txt, kb = _render_trial_card(lang, user.id, p, existing_claim=existing)
    await send_with_retry(
        context.bot.send_message,
        chat_id=chat.id,
        text=txt,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def customer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    db, settings, verifier = _deps(context)
    if query.message and query.message.chat.type != "private":
        await query.answer()
        return
    if _is_flooding(context):
        await query.answer("⏳ Slow down / Polepole kidogo.", show_alert=False)
        return

    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    is_admin = settings.is_operator(user.id)
    data = query.data or ""

    # ---- Store lock: blocks NEW purchases only (paid orders, QR resend and support keep working) ----
    if not is_admin and (data in ("m:shop", "m:trial", "m:trial:go") or data.startswith(("m:trial:p:", "m:trial:go:", "m:cat:", "m:catp:", "m:shopv:", "p:v:", "p:wl:", "p:qty:", "p:gft:", "o:new:", "o:wal:", "o:walc:", "o:bid:", "o:rnw:", "o:rnwpay:", "o:rnwpayc:"))) and await _is_locked(db):
        await query.answer(
            "🔒 Duka limefungwa kwa muda / The store is temporarily locked.", show_alert=True
        )
        return

    # ---- Main Menu ----
    if data == "m:cancel":
        await query.answer()
        clear_await(context)
        await _safe_edit(
            query,
            t("welcome", lang, store_name=esc(settings.store_name)),
            main_menu_kb(
                lang,
                is_admin=is_admin,
                is_vendor=bool(await db.get_vendor_by_user(user.id)),
                show_trial=await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id),
                cart_count=await _cart_count_safe(db, user.id),
                webapp_url=_miniapp_url(settings),
            ),
        )
        return

    if data == "m:claim_welcome":
        q = update.callback_query
        u = update.effective_user
        if not q or not u:
            return
        u_rec = await db.upsert_user(u.id, u.username, u.full_name)
        u_lang = u_rec["lang"]
        w_code = await db.get_user_welcome_gift_code(u.id)
        if not w_code:
            await q.answer(
                "Zawadi hii imeshakombolewa au muda wake wa saa 24 umekwisha."
                if u_lang == "sw"
                else "This welcome gift was already redeemed or expired after 24h.",
                show_alert=True,
            )
            try:
                await q.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
            return
        from app.channel_board import check_welcome_channel_gate
        ch_ok, join_url, ch_lbl = await check_welcome_channel_gate(context.bot, db, u.id)
        if not ch_ok:
            await q.answer(
                "📣 Jiunge na Channel yetu kwanza kisha bonyeza tena Komboa Sasa!"
                if u_lang == "sw"
                else "📣 Please join our Channel first, then tap Redeem Now again!",
                show_alert=True,
            )
            j_rows = []
            if join_url:
                j_rows.append([InlineKeyboardButton(text=("📣 Jiunge na Channel" if u_lang == "sw" else "📣 Join Channel"), url=join_url)])
            j_rows.append([InlineKeyboardButton(text=("✅ Nimejiunga — Komboa Sasa" if u_lang == "sw" else "✅ I Joined — Redeem Now"), callback_data="m:claim_welcome")])
            j_txt = (
                f"📣 <b>Hatua 1 Ndogo Tu!</b>\n\n<blockquote>Jiunge na Channel yetu ({esc(ch_lbl)}) "
                "kupata ofa na taarifa za stoo, kisha bonyeza <b>✅ Nimejiunga — Komboa Sasa</b> kupokea zawadi yako bure papo hapo!</blockquote>"
                if u_lang == "sw"
                else f"📣 <b>One Quick Step!</b>\n\n<blockquote>Join our official Channel ({esc(ch_lbl)}) "
                "for offers &amp; restock updates, then tap <b>✅ I Joined — Redeem Now</b> to claim your free gift instantly!</blockquote>"
            )
            await send_with_retry(
                context.bot.send_message, chat_id=u.id, text=j_txt, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(j_rows), link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return
        await q.answer("⏳ Inakomboa zawadi yako..." if u_lang == "sw" else "⏳ Redeeming your gift...")
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        await process_redeem(update, context, w_code, skip_delete=True)
        return

    if data == "m:trial":
        if db.is_user_banned_fast(user.id):
            await query.answer("⛔ Akaunti yako imezuiwa.", show_alert=True)
            return
        xui_c = context.application.bot_data.get("xui")
        t_prods = await db.list_xui_trial_products()
        if bool(getattr(settings, "xui_trial_enabled", False)) and xui_c is not None and getattr(xui_c, "configured", False) and t_prods:
            await query.answer()
            claims = {int(c["product_id"]): c for c in await db.list_user_xui_trial_claims(user.id)}
            txt, kb = _render_trial_picker(lang, user.id, settings, t_prods, claims)
            await _safe_edit(query, txt, kb)
            return
        existing = await db.get_xui_trial_claim(user.id, 0)
        p = _xui_trial_params(settings)
        if not existing and (
            not bool(getattr(settings, "xui_trial_enabled", False))
            or xui_c is None
            or not getattr(xui_c, "configured", False)
            or p["inbound_id"] <= 0
        ):
            await query.answer(
                "ℹ️ Free Trial haipatikani kwa sasa." if lang == "sw" else "ℹ️ Free Trial is currently disabled.",
                show_alert=True,
            )
            return
        await query.answer()
        txt, kb = _render_trial_card(lang, user.id, p, existing_claim=existing)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("m:trial:p:"):
        if db.is_user_banned_fast(user.id):
            await query.answer("⛔ Akaunti yako imezuiwa.", show_alert=True)
            return
        pid_tr = _arg_int(data, 3)
        if not pid_tr:
            await query.answer()
            return
        xui_c = context.application.bot_data.get("xui")
        product_tr = await db.get_product(pid_tr)
        existing_p = await db.get_xui_trial_claim(user.id, pid_tr)
        if not existing_p and (
            not bool(getattr(settings, "xui_trial_enabled", False))
            or xui_c is None
            or not getattr(xui_c, "configured", False)
            or not product_tr
            or not product_tr.get("is_active")
            or (product_tr.get("product_type") or "").upper() != "XUI"
            or not bool(product_tr.get("xui_trial_enabled"))
            or int(product_tr.get("xui_inbound_id") or 0) <= 0
        ):
            await query.answer(
                "ℹ️ Free Trial haipatikani kwa bidhaa hii." if lang == "sw" else "ℹ️ Free Trial is not available for this product.",
                show_alert=True,
            )
            return
        await query.answer()
        p = _xui_trial_params(settings, product=product_tr)
        now_ts = int(__import__("time").time())
        other_active = any(
            int(c["product_id"]) != pid_tr
            and c.get("status") == "CLAIMED"
            and int(c.get("revoked_at") or 0) == 0
            and (int(c.get("expiry_ts") or 0) == 0 or int(c.get("expiry_ts") or 0) > now_ts)
            for c in await db.list_user_xui_trial_claims(user.id)
        )
        txt, kb = _render_trial_card(lang, user.id, p, existing_claim=existing_p, product=product_tr, has_other_active=other_active)
        await _safe_edit(query, txt, kb)
        return

    if data == "m:trial:go" or data.startswith("m:trial:go:"):
        pid_go = _arg_int(data, 3) if data.startswith("m:trial:go:") else 0
        await _execute_xui_trial_claim(
            query,
            db,
            settings,
            context.application.bot_data.get("xui"),
            user,
            lang,
            product_id=int(pid_go or 0),
        )
        return

    if data == "m:redeem":
        await query.answer()
        if query.message:
            await prompt_redeem(context, query.message.chat_id, lang)
        return

    if data == "m:home":
        await query.answer()
        clear_await(context)
        for _st_k in ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state"):
            context.user_data.pop(_st_k, None)
        await _safe_edit(
            query,
            t("welcome", lang, store_name=esc(settings.store_name)),
            main_menu_kb(
                lang,
                is_admin=is_admin,
                is_vendor=bool(await db.get_vendor_by_user(user.id)),
                show_trial=await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id),
                cart_count=await _cart_count_safe(db, user.id),
                webapp_url=_miniapp_url(settings),
            ),
        )
        return

    # ---- Language Switch ----
    if data in ("m:lang", "m:lang:acc"):
        new_lang = "sw" if lang == "en" else "en"
        await db.set_user_lang(user.id, new_lang)
        await query.answer(t("lang_switched", new_lang))
        if data == "m:lang:acc":
            is_rsl = (await db.get_user_reseller_discount(user.id)) > 0
            await _safe_edit(
                query,
                await _account_text(db, user, new_lang),
                account_kb(new_lang, is_reseller=is_rsl),
            )
        else:
            await _safe_edit(
                query,
                t("welcome", new_lang, store_name=esc(settings.store_name)),
                main_menu_kb(
                    new_lang,
                    is_admin=is_admin,
                    is_vendor=bool(await db.get_vendor_by_user(user.id)),
                    show_trial=await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id),
                    cart_count=await _cart_count_safe(db, user.id),
                    webapp_url=_miniapp_url(settings),
                ),
            )
        if update.effective_chat:
            await send_with_retry(
                context.bot.send_message,
                chat_id=update.effective_chat.id,
                text=t("lang_switched", new_lang),
                parse_mode=ParseMode.HTML,
                reply_markup=reply_menu_kb(new_lang, is_admin=is_admin),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        return

    # ---- Quick Product Search & Vendor Public Shop ----
    if data == "m:search":
        if not is_admin and await _is_locked(db):
            await query.answer("🔒 Duka limefungwa kwa muda / The store is temporarily locked.", show_alert=True)
            return
        await query.answer()
        set_await(context, "shop_search")
        stxt = (
            "🔍 <b>Tafuta Bidhaa</b>\n\n<blockquote>Andika neno la kutafuta (mf. <code>Tanzania</code>, <code>30 Days</code>, <code>VPN</code>, au jina la duka):</blockquote>"
            if lang == "sw"
            else "🔍 <b>Search Products</b>\n\n<blockquote>Type a keyword to search (e.g. <code>Global</code>, <code>30 Days</code>, <code>VPN</code>, or a shop name):</blockquote>"
        )
        await _safe_edit(query, stxt, cancel_await_kb(lang))
        return

    if data.startswith("m:shopv:"):
        vid_s = _arg_int(data, 2)
        if not vid_s:
            await query.answer()
            return
        await query.answer()
        sh_txt, sh_kb = await render_vendor_shop_view(db, vid_s, lang)
        if not sh_txt:
            await _safe_edit(query, t("no_products", lang), back_home_kb(lang))
            return
        await _safe_edit(query, sh_txt, sh_kb)
        return

    # ---- Shop / Categories & Product List ----
    if data == "m:shop":
        await query.answer()
        cats = await db.list_categories(include_inactive=False)
        show_tr_shop = await _xui_trial_eligible(db, settings, context.application.bot_data.get("xui"), user.id)
        if len(cats) >= 2:
            c_kb = categories_kb(cats, lang)
            if show_tr_shop:
                c_kb = _prepend_trial_btn(c_kb, lang)
            await _safe_edit(query, t("shop_categories_title", lang), c_kb)
            return
        products = await db.list_products(include_inactive=False)
        if not products:
            await _safe_edit(query, t("no_products", lang), back_home_kb(lang))
            return
        cat_hdr = f"🌍 <b>{esc(cats[0][0])}</b>\n\n" if len(cats) == 1 and cats[0][0].lower() != "global" else ""
        p_kb = products_kb(products, lang, await db.get_featured_product_id())
        if show_tr_shop:
            p_kb = _prepend_trial_btn(p_kb, lang)
        await _safe_edit(query, cat_hdr + t("shop_title", lang), p_kb)
        return

    if data.startswith("m:catp:"):
        await query.answer()
        try:
            cpage = max(0, int(data.split(":")[2]))
        except (IndexError, ValueError):
            cpage = 0
        cats = await db.list_categories(include_inactive=False)
        if len(cats) >= 2:
            await _safe_edit(query, t("shop_categories_title", lang), categories_kb(cats, lang, page=cpage))
        else:
            products = await db.list_products(include_inactive=False)
            await _safe_edit(query, t("shop_title", lang) if products else t("no_products", lang), products_kb(products, lang, await db.get_featured_product_id()) if products else back_home_kb(lang))
        return

    if data.startswith("m:cat:"):
        await query.answer()
        from app.keyboards import category_key
        sel = data.split(":", 2)[2] if data.count(":") >= 2 else "all"
        cats = await db.list_categories(include_inactive=False)
        cat_name = None
        if sel != "all":
            by_hash = {category_key(c): c for c, _ in cats}
            if sel in by_hash:
                cat_name = by_hash[sel]
            else:
                try:
                    cat_name = cats[int(sel)][0]
                except (ValueError, IndexError):
                    cat_name = None
        products = await db.list_products(include_inactive=False, category=cat_name)
        if not products:
            await _safe_edit(query, t("no_products", lang), categories_kb(cats, lang) if len(cats) >= 2 else back_home_kb(lang))
            return
        title = f"🌍 <b>{esc(cat_name)}</b>\n\n" + t("shop_title", lang) if cat_name else t("shop_title", lang)
        await _safe_edit(query, title, products_kb(products, lang, await db.get_featured_product_id(), has_categories=(len(cats) >= 2)))
        return

    # ---- Product View ----
    if data.startswith("p:v:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        product = await db.get_product(product_id)
        if not product or not product["is_active"] or (product.get("approval_status") or "APPROVED") != "APPROVED":
            await query.answer(t("no_products", lang), show_alert=True)
            return
        if product.get("vendor_id") is not None:
            v_pub = await db.get_vendor(int(product["vendor_id"]))
            if not v_pub or v_pub["status"] != "ACTIVE":
                await query.answer(t("no_products", lang), show_alert=True)
                return
        if int(product["stock_count"]) <= 0:
            await query.answer()
            name = product["name_sw"] if lang == "sw" else product["name_en"]
            desc = product["desc_sw"] if lang == "sw" else product["desc_en"]
            is_local_o = bool(product.get("local_price_only"))
            price_str = f"<b>{esc(product['price_usdt'])} USDT</b>"
            if is_local_o or "SELCOM_LIPA" in settings.enabled_payment_methods() or "DALIPAY" in settings.enabled_payment_methods():
                fixed = await db.get_product_tzs_price(product_id)
                rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
                tzs_val = compute_tzs_amount(product["price_usdt"], rate, fixed)
                approx = "" if fixed else "~"
                price_str = (
                    f"<b>{approx}{fmt_tzs(tzs_val)} TZS</b>"
                    if is_local_o
                    else f"{price_str} / {approx}{fmt_tzs(tzs_val)} TZS"
                )
            joined = await db.is_on_waitlist(user.id, product_id)
            await _safe_edit(
                query,
                t("out_of_stock_detail", lang, name=esc(name), desc=esc(desc), price=price_str),
                out_of_stock_waitlist_kb(product_id, lang, already_joined=joined),
            )
            return

        await query.answer()
        name = product["name_sw"] if lang == "sw" else product["name_en"]
        desc = product["desc_sw"] if lang == "sw" else product["desc_en"]
        context.user_data["order_qty"] = {product_id: 1}
        is_g = bool((context.user_data.get("gift_mode") or {}).get(product_id, False))
        vip_pct = await db.get_user_reseller_discount(user.id)
        text, kb = await render_product_view(
            db, settings, product, lang, coupon_code=context.user_data.get("active_coupon"),
            qty=1, reseller_pct=vip_pct, user_id=user.id, is_gift=is_g,
        )
        await _safe_edit(query, text, kb)
        return

    # ---- Stock Waitlist Join (F2) ----
    if data.startswith("p:wl:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        product = await db.get_product(product_id)
        if not product or not product["is_active"] or (product.get("approval_status") or "APPROVED") != "APPROVED":
            await query.answer(t("no_products", lang), show_alert=True)
            return
        if product.get("vendor_id") is not None:
            v_pub = await db.get_vendor(int(product["vendor_id"]))
            if not v_pub or v_pub["status"] != "ACTIVE":
                await query.answer(t("no_products", lang), show_alert=True)
                return
        name = product["name_sw"] if lang == "sw" else product["name_en"]
        added = await db.add_to_waitlist(user.id, product_id)
        await query.answer("🔔" if added else "ℹ️")
        await _safe_edit(
            query,
            t("waitlist_joined" if added else "waitlist_already", lang, name=esc(name)),
            out_of_stock_waitlist_kb(product_id, lang, already_joined=True),
        )
        return

    # ---- Gift Mode Toggle (Buy as Gift Redeem Code) ----
    if data.startswith("p:gft:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        product = await db.get_product(product_id)
        if not product or not product["is_active"] or int(product["stock_count"]) <= 0 or (product.get("product_type") or "ESIM").upper() in ("MANUAL", "XUI"):
            await query.answer(t("out_of_stock_alert", lang), show_alert=True)
            return
        gm = context.user_data.setdefault("gift_mode", {})
        now_g = not bool(gm.get(product_id, False))
        gm[product_id] = now_g
        qty = max(1, min(int((context.user_data.get("order_qty") or {}).get(product_id, 1)), int(product["stock_count"]), 10))
        vip_pct = await db.get_user_reseller_discount(user.id)
        await query.answer("🎁 Gift Mode ON" if now_g else "Gift Mode OFF")
        text, kb = await render_product_view(
            db, settings, product, lang, coupon_code=context.user_data.get("active_coupon"),
            qty=qty, reseller_pct=vip_pct, user_id=user.id, is_gift=now_g,
        )
        await _safe_edit(query, text, kb)
        return

    # ---- Quantity Selection (2.6) ----
    if data.startswith("p:qty:"):
        product_id = _arg_int(data, 2)
        qty = _arg_int(data, 3)
        if product_id is None or qty is None:
            await query.answer()
            return
        product = await db.get_product(product_id)
        if not product or not product["is_active"] or int(product["stock_count"]) <= 0:
            await query.answer(t("out_of_stock_alert", lang), show_alert=True)
            return
        qty = max(1, min(qty, int(product["stock_count"]), 10))
        context.user_data["order_qty"] = {product_id: qty}
        vip_pct = await db.get_user_reseller_discount(user.id)
        await query.answer(f"📦 {qty}x")
        is_gq = bool((context.user_data.get("gift_mode") or {}).get(product_id, False))
        text, kb = await render_product_view(
            db, settings, product, lang, coupon_code=context.user_data.get("active_coupon"),
            qty=qty, reseller_pct=vip_pct, user_id=user.id, is_gift=is_gq,
        )
        await _safe_edit(query, text, kb)
        return

    # ---- Wallet Checkout Step 1: Confirm Screen (L12 prevents accidental 1-tap spend) ----
    if data.startswith("o:wal:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        product = await db.get_product(product_id)
        if product and product.get("local_price_only"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        if product and product["is_active"] and int(product["stock_count"]) > 0:
            chat_id_w = query.message.chat_id if query.message else user.id
            if not await ensure_product_country_access(
                context, user, chat_id_w, product_id, lang, pending_action="wallet", query=query
            ):
                return
        if not product or not product["is_active"] or int(product["stock_count"]) <= 0:
            await query.answer(t("out_of_stock_alert", lang), show_alert=True)
            return
        from decimal import Decimal, ROUND_HALF_UP
        qty = max(1, min(int((context.user_data.get("order_qty") or {}).get(product_id, 1)), int(product["stock_count"]), 10))
        is_v_w = product.get("vendor_id") is not None
        vip_pct = 0 if is_v_w else await db.get_user_reseller_discount(user.id)
        from app.pricing import resolve_qty_pricing
        fl_w = 0 if is_v_w else await db.get_active_flash_pct(int(product["id"]), product.get("category"))
        b_w = [] if is_v_w else await db.get_bundle_tiers()
        pr_w = resolve_qty_pricing(product["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=b_w, flash_pct=fl_w)
        total_p = pr_w.subtotal_usdt
        cp_code = context.user_data.get("active_coupon")
        applied_cp: str | None = None
        if cp_code:
            cp_info, cp_st = await db.validate_coupon(
                cp_code, total_p, user_id=user.id, product_vendor_id=product.get("vendor_id")
            )
            if cp_st == "ok" and cp_info:
                total_p = Decimal(cp_info["final_price_usdt"])
                applied_cp = cp_info["code"]
            elif is_v_w:
                applied_cp = None
            else:
                context.user_data.pop("active_coupon", None)
                await query.answer(t("coupon_invalid", lang), show_alert=True)
                return
        bal = await db.get_wallet_balance_usdt(user.id)
        if bal < total_p:
            short = (total_p - bal).quantize(Decimal("0.01"))
            await query.answer(
                t("wallet_insufficient", lang, bal=f"{bal:.2f}", short=f"{short:.2f}", need=f"{total_p:.2f}"),
                show_alert=True,
            )
            return
        is_gw = bool((context.user_data.get("gift_mode") or {}).get(product_id, False)) and (product.get("product_type") or "ESIM").upper() not in ("MANUAL", "XUI")
        context.user_data["wal_confirm"] = {
            "product_id": product_id,
            "qty": qty,
            "coupon_code": applied_cp,
            "expected_units": int((total_p * 10000).to_integral_value(ROUND_HALF_UP)),
            "is_gift": is_gw,
            "ts": time.time(),
        }
        await query.answer()
        pname = product["name_sw"] if lang == "sw" else product["name_en"]
        qty_txt = f" (x{qty})" if qty > 1 else ""
        confirm_text = (
            f"👛 <b>Thibitisha Malipo ya Wallet</b>\n\n"
            f"<blockquote>📦 <b>Bidhaa:</b> {esc(pname)}{qty_txt}\n"
            f"💵 <b>Kiasi:</b> <b>{total_p:.2f} USDT</b>\n"
            f"💰 <b>Salio Lako:</b> {bal:.2f} USDT</blockquote>\n"
            "Bonyeza <b>Thibitisha</b> kukata salio na kupokea bidhaa papo hapo:"
            if lang == "sw"
            else f"👛 <b>Confirm Wallet Payment</b>\n\n"
            f"<blockquote>📦 <b>Item:</b> {esc(pname)}{qty_txt}\n"
            f"💵 <b>Total:</b> <b>{total_p:.2f} USDT</b>\n"
            f"💰 <b>Your Balance:</b> {bal:.2f} USDT</blockquote>\n"
            "Tap <b>Confirm</b> to deduct from your wallet and receive instant delivery:"
        )
        confirm_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text=("✅ Thibitisha Malipo" if lang == "sw" else "✅ Confirm Payment"), callback_data=f"o:walc:{product_id}")],
            [InlineKeyboardButton(text=("⬅️ Rudi Nyuma" if lang == "sw" else "⬅️ Back"), callback_data=f"p:v:{product_id}")],
        ])
        await _safe_edit(query, confirm_text, confirm_kb)
        return

    # ---- Wallet Checkout Step 2: Atomic Execute ----
    if data.startswith("o:walc:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        chat_id = query.message.chat_id if query.message else user.id
        if not await ensure_product_country_access(
            context, user, chat_id, product_id, lang, pending_action="wallet", query=query
        ):
            return
        snap = context.user_data.pop("wal_confirm", None)
        if (
            not isinstance(snap, dict)
            or int(snap.get("product_id") or 0) != product_id
            or (time.time() - float(snap.get("ts") or 0)) > 180
        ):
            await query.answer(
                "⚠️ Thibitisho limeisha muda au tayari limetumika. Tafadhali bonyeza Lipa kwa Wallet tena."
                if lang == "sw"
                else "⚠️ Confirmation expired or already processed. Please tap Pay with Wallet again.",
                show_alert=True,
            )
            return
        qty = int(snap.get("qty") or 1)
        coupon_code = snap.get("coupon_code")
        expected_units = int(snap["expected_units"]) if snap.get("expected_units") is not None else None
        is_gift_w = bool(snap.get("is_gift", False))
        res = await db.purchase_with_wallet_atomic(
            user_id=user.id,
            chat_id=chat_id,
            product_id=product_id,
            lang=lang,
            coupon_code=coupon_code,
            quantity=qty,
            expected_units=expected_units,
            is_gift=is_gift_w,
        )
        if not res.get("ok"):
            err = res.get("error")
            if err == "insufficient_balance":
                await query.answer(
                    t(
                        "wallet_insufficient",
                        lang,
                        bal=f"{res['balance_usdt']:.2f}",
                        short=f"{res['short_usdt']:.2f}",
                        need=f"{res['needed_usdt']:.2f}",
                    ),
                    show_alert=True,
                )
            elif err == "coupon_exhausted":
                context.user_data.pop("active_coupon", None)
                await query.answer(t("coupon_exhausted", lang), show_alert=True)
            elif err == "coupon_invalid":
                context.user_data.pop("active_coupon", None)
                await query.answer(t("coupon_invalid", lang), show_alert=True)
            elif err == "local_price_only":
                await query.answer(t("method_unavailable", lang), show_alert=True)
            elif err == "price_changed":
                msg_pc = (
                    f"⚠️ Bei imebadilika kuwa {res['needed_usdt']:.2f} USDT. Tafadhali hakiki tena kabla ya kulipa."
                    if lang == "sw"
                    else f"⚠️ Price changed to {res['needed_usdt']:.2f} USDT. Please review before paying."
                )
                await query.answer(msg_pc, show_alert=True)
            else:
                await query.answer(t("out_of_stock_alert", lang), show_alert=True)
            return

        context.user_data.pop("active_coupon", None)
        context.user_data.pop("order_qty", None)
        context.user_data.pop("gift_mode", None)
        order = res["order"]
        await query.answer("✅")
        await _safe_edit(
            query,
            t(
                "wallet_paid_ok",
                lang,
                order_code=esc(order["order_code"]),
                balance=f"{res['new_balance_usdt']:.2f}",
            ),
            back_home_kb(lang),
        )
        if query.message:
            untrack_ui_msg(context, chat_id, query.message.message_id)
        if order.get("fulfillment_mode") == "MANUAL":
            await verifier._notify_buyer_manual_pending(context.bot, order, lang)
        else:
            await verifier.deliver_and_mark(context.bot, order, res.get("qr_items") or res.get("qr_item") or [])
        await verifier._reward_referrer(context.bot, order)
        await verifier._credit_vendor(context.bot, order)
        from app.verifier import notify_admins_sale
        _w_items = res.get("qr_items") or ([res["qr_item"]] if res.get("qr_item") else [])
        await notify_admins_sale(
            bot=context.bot,
            settings=settings,
            db=db,
            order=order,
            remaining_stock=res["remaining_stock"],
            out_of_stock=False,
            qr_item=_w_items[0] if _w_items else None,
        )
        from app.channel_board import maybe_notify_channel_on_sale
        await maybe_notify_channel_on_sale(context.bot, db, settings, order, res["remaining_stock"])
        return

    # ---- Create Order ----
    if data.startswith("o:new:"):
        parts = data.split(":")
        product_id = _arg_int(data, 2)
        method = parts[3] if len(parts) > 3 else ""
        if product_id is None or method not in settings.enabled_payment_methods():
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        p_loc_chk = await db.get_product(product_id)
        if p_loc_chk and p_loc_chk.get("local_price_only") and method not in (SELCOM, "DALIPAY"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        chat_id = query.message.chat_id if query.message else user.id

        # C1 hardened: BINANCE_PAY creates order directly; verified via Note (order_code) or pasted Order/Tx ID.
        if not await ensure_product_country_access(
            context, user, chat_id, product_id, lang, pending_action="order", method=method, query=query
        ):
            return
        await create_and_show_order(context, user, chat_id, product_id, method, lang, query=query)
        return

    # ---- Legacy Binance ID button fallback (old messages created before C1 upgrade) ----
    if data.startswith("o:bid:"):
        product_id = _arg_int(data, 2)
        p_bid_chk = await db.get_product(product_id) if product_id is not None else None
        if p_bid_chk and p_bid_chk.get("local_price_only"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        if product_id is not None and "BINANCE_PAY" in settings.enabled_payment_methods():
            chat_id_b = query.message.chat_id if query.message else user.id
            if not await ensure_product_country_access(
                context, user, chat_id_b, product_id, lang, pending_action="order", method="BINANCE_PAY", query=query
            ):
                return
        if product_id is None or "BINANCE_PAY" not in settings.enabled_payment_methods():
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        chat_id = query.message.chat_id if query.message else user.id
        await create_and_show_order(context, user, chat_id, product_id, "BINANCE_PAY", lang, query=query)
        return

    # ---- Submit BEP20 TxID / Binance Pay Order ID (the next text message answers it) ----
    if data.startswith(("o:sub:", "o:poid:")):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        exp_grace_ok = (
            order["status"] == "EXPIRED"
            and settings.late_payment_grace_minutes > 0
            and int(order.get("expires_at") or 0) > int(time.time()) - settings.late_payment_grace_minutes * 60
        )
        if (order["status"] != "PENDING" and not exp_grace_ok) or order.get("tx_uid"):
            await query.answer(t("txid_closed", lang), show_alert=True)
            return
        is_txid = data.startswith("o:sub:")
        if (is_txid and order["payment_method"] != "BEP20") or (not is_txid and order["payment_method"] != "BINANCE_PAY"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        await query.answer()
        set_await(context, "txid" if is_txid else "pay_order_id", order_id=order_id)
        if query.message:
            await send_with_retry(
                context.bot.send_message,
                chat_id=query.message.chat_id,
                text=t("ask_txid" if is_txid else "ask_pay_order_id", lang),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(lang),
            )
        return

    # ---- Selcom: "Send Selcom SMS" (the next PHOTO answers it) ----
    # ---- Dalipay AutoPay: Select Network -> Phone -> USSD Push ----
    if data.startswith("o:dpnet:"):
        from app.button_style import make_button as _dp_make_btn
        from app.dalipay import normalize_provider, normalize_tz_phone, provider_display_name
        parts_dp = data.split(":")
        order_id = _arg_int(data, 2)
        prov = normalize_provider(parts_dp[3] if len(parts_dp) > 3 else "")
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["payment_method"] != "DALIPAY" or not prov:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if order["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        await query.answer()
        set_await(context, "dalipay_phone", order_id=order_id, provider=prov)
        sw_d = lang == "sw"
        amt_s = fmt_tzs(order.get("expected_amount_tzs"))
        prov_lbl = provider_display_name(prov)
        rows_dp = []
        rows_dp.append([InlineKeyboardButton(text=("⬅️ Badili Mtandao" if sw_d else "⬅️ Change Network"), callback_data=f"o:dpretry:{order_id}")])
        rows_dp.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")])
        ask_txt = (
            f"📱 <b>Hatua 2/2 — Weka Namba ya {esc(prov_lbl)}</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Oda:</b> #{esc(order['order_code'])}\n"
            f"💰 <b>Kiasi:</b> <code>{amt_s}</code> <b>TZS</b>\n"
            f"📡 <b>Mtandao:</b> {esc(prov_lbl)}"
            "</blockquote>\n\n"
            "✍️ Andika namba yako ya simu hapa chini (mfano <code>0712345678</code>) ili upokee menyu ya <b>PIN</b> moja kwa moja kwenye simu yako:"
            if sw_d
            else f"📱 <b>Step 2/2 — Enter Your {esc(prov_lbl)} Number</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Order:</b> #{esc(order['order_code'])}\n"
            f"💰 <b>Amount:</b> <code>{amt_s}</code> <b>TZS</b>\n"
            f"📡 <b>Network:</b> {esc(prov_lbl)}"
            "</blockquote>\n\n"
            "✍️ Type your Tanzanian phone number below (e.g. <code>0712345678</code>) to receive the <b>USSD PIN prompt</b>:"
        )
        await _safe_edit(query, ask_txt, InlineKeyboardMarkup(rows_dp))
        return

    if data.startswith("o:dppush:"):
        from app.dalipay import normalize_provider, normalize_tz_phone
        parts_dp = data.split(":")
        order_id = _arg_int(data, 2)
        prov = normalize_provider(parts_dp[3] if len(parts_dp) > 3 else "")
        rec_u = await db.get_user(user.id)
        saved_phone = (
            normalize_tz_phone(context.user_data.get("last_dalipay_phone"))
            or normalize_tz_phone(rec_u.get("verified_phone") if rec_u else None)
        )
        if not order_id or not prov or not saved_phone:
            await query.answer("⚠️ Andika namba yako ya simu kwenye chat.", show_alert=True)
            return
        await trigger_dalipay_order_push(context, user, order_id, prov, saved_phone, lang, query=query)
        return

    if data.startswith("o:dpretry:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["payment_method"] != "DALIPAY":
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if order["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        clear_await(context)
        await query.answer()
        await _safe_edit(
            query,
            _payment_text(order, "DALIPAY", settings, lang),
            order_payment_kb(order["id"], lang, method="DALIPAY", dalipay_pushed=False),
        )
        return

    if data.startswith("o:net:"):
        parts = data.split(":")
        order_id = _arg_int(data, 2)
        net = parts[3] if len(parts) > 3 else ""
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["payment_method"] != SELCOM:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if order["status"] != "PENDING":
            await query.answer(t("proof_closed", lang), show_alert=True)
            return
        await query.answer()
        has_qr = bool(await db.get_setting("selcom_qr_file_id"))
        await _safe_edit(
            query,
            _payment_text(order, SELCOM, settings, lang, selected_net=net),
            order_payment_kb(order["id"], lang, method=SELCOM, has_selcom_qr=has_qr, selected_net=net),
        )
        return

    if data.startswith("o:prf:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["payment_method"] != SELCOM:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        grace_ok = (
            order["status"] == "EXPIRED"
            and settings.late_payment_grace_minutes > 0
            and int(time.time()) <= int(order["expires_at"]) + settings.late_payment_grace_minutes * 60
        )
        if order["status"] != "PENDING" and not grace_ok:
            await query.answer(t("proof_closed", lang), show_alert=True)
            return
        if await db.count_user_awaiting(user.id) >= settings.max_awaiting_approval:
            await query.answer(t("proof_limit", lang, max=settings.max_awaiting_approval), show_alert=True)
            return
        await query.answer()
        context.user_data.pop("admin_state", None)  # an admin testing as a customer: the next photo is a receipt
        set_await(context, "payment_proof", order_id=order_id)
        if query.message:
            await send_with_retry(
                context.bot.send_message,
                chat_id=query.message.chat_id,
                text=t(
                    "ask_payment_proof",
                    lang,
                    order_code=esc(order["order_code"]),
                    amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(lang),
            )
        return

    # ---- Show Payment QR ----
    if data.startswith("o:qr:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        await query.answer()

        method = order["payment_method"]
        if method == SELCOM:
            qr_file_id = await db.get_setting("selcom_qr_file_id", "")
            if not qr_file_id:
                await context.bot.send_message(chat_id=order["chat_id"], text=t("selcom_qr_missing", lang))
                return
            await context.bot.send_photo(
                chat_id=order["chat_id"],
                photo=qr_file_id,
                caption=t(
                    "selcom_qr_caption",
                    lang,
                    amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
                    lipa_number=esc(settings.selcom_lipa_number),
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        if method == "BINANCE_PAY":
            target = settings.binance_pay_id
        elif method == "BEP20":
            target = settings.usdt_bep20_address
        else:
            await context.bot.send_message(chat_id=order["chat_id"], text=t("generic_error", lang))
            return

        png_bytes = await asyncio.to_thread(generate_qr_png, target)
        bio = io.BytesIO(png_bytes)
        bio.name = f"pay_{order['order_code']}.png"
        await context.bot.send_photo(
            chat_id=order["chat_id"],
            photo=bio,
            caption=t(
                "pay_qr_caption",
                lang,
                method=esc(method_label(method, lang)),
                amount=esc(order["expected_amount"]),
                target=esc(target),
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    # ---- Manual Verify Payment Button ----
    if data.startswith("o:chk:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if order["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        if order["payment_method"] == "DALIPAY":
            from app.guards import on_cooldown as _dp_on_cooldown
            dp = context.application.bot_data.get("dalipay")
            dp_uid = str(order.get("dalipay_uuid") or "").strip()
            sw_c = lang == "sw"
            if not dp_uid:
                await query.answer(
                    "⚠️ Chagua mtandao na uweke namba yako ya simu kwanza." if sw_c else "⚠️ Select a network and enter your phone first.",
                    show_alert=True,
                )
                return
            if _dp_on_cooldown(context, "dalipay_chk", 6):
                await query.answer(t("verify_cooldown", lang), show_alert=True)
                return
            await query.answer(t("verify_checking", lang))
            if dp is not None and getattr(dp, "is_configured", False):
                st_res = await dp.acheck_collection_status(dp_uid)
                if st_res.get("ok") and st_res.get("status") in ("success", "failed"):
                    await verifier.handle_dalipay_event(context.bot, st_res)
            updated = await db.get_order(order_id) or order
            if updated["status"] in ("PAID", "PAID_NO_STOCK"):
                await _safe_edit(
                    query,
                    f"✅ <b>#{esc(order['order_code'])}</b> — {status_label('PAID', lang)}",
                    back_home_kb(lang),
                )
                return
            if updated.get("dalipay_status") == "failed":
                await _safe_edit(
                    query,
                    _payment_text(updated, "DALIPAY", settings, lang),
                    order_payment_kb(order_id, lang, method="DALIPAY", dalipay_pushed=False),
                )
                return
            await send_with_retry(
                context.bot.send_message,
                chat_id=order["chat_id"],
                text=(
                    f"⏳ Malipo ya <b>#{esc(order['order_code'])}</b> bado yanasubiri uthibitisho wa PIN kwenye simu yako. "
                    "Ukishaweka PIN, bidhaa itatumwa kiotomatiki."
                    if sw_c
                    else f"⏳ Payment for <b>#{esc(order['order_code'])}</b> is still processing. "
                    "Once you confirm the PIN on your phone, delivery is automatic."
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        if order["payment_method"] == SELCOM:
            await query.answer(t("selcom_verify_manual", lang), show_alert=True)
            return
        if order["payment_method"] == "BEP20" and not order.get("submitted_tx_id"):
            await query.answer(t("verify_need_txid", lang), show_alert=True)
            return

        now = time.time()
        last_chk = float(context.user_data.get("last_verify_ts", 0))
        if now - last_chk < VERIFY_COOLDOWN_SECONDS:
            await query.answer(t("verify_cooldown", lang), show_alert=True)
            return
        context.user_data["last_verify_ts"] = now

        await query.answer(t("verify_checking", lang))
        # Runs a scan, or WAITS for the scan that is already running. Either way the answer below is
        # based on the order's state in the DB AFTER that, never on a guess.
        result = await verifier.refresh_for_customer(context.bot)
        updated = await db.get_order(order_id) or order

        if updated["status"] in ("PAID", "PAID_NO_STOCK"):
            await _safe_edit(
                query,
                f"✅ <b>#{esc(order['order_code'])}</b> — {status_label('PAID', lang)}",
                back_home_kb(lang),
            )
            return
        if updated["status"] != "PENDING":
            await _safe_edit(
                query,
                f"🧾 <b>#{esc(order['order_code'])}</b> — {status_label(updated['status'], lang)}",
                back_home_kb(lang),
            )
            return

        if result.get("api_error"):
            text = t("verify_api_error", lang)
        else:
            text = t(
                "verify_not_found",
                lang,
                order_code=esc(order["order_code"]),
                amount=esc(order["expected_amount"]),
            )
        await context.bot.send_message(
            chat_id=order["chat_id"],
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    # ---- Quick-Switch Payment Method for Unpaid Order ----
    if data.startswith("o:swpay:"):
        oid_sw = _arg_int(data, 2)
        if oid_sw is None:
            await query.answer()
            return
        ord_sw = await db.get_order(oid_sw)
        if not ord_sw or int(ord_sw["user_id"]) != user.id or ord_sw["status"] != "PENDING":
            await query.answer("Oda haipatikani au imeshafungwa." if lang == "sw" else "Order unavailable or closed.", show_alert=True)
            return
        if ord_sw.get("submitted_tx_id"):
            await query.answer(t("cancel_blocked", lang), show_alert=True)
            return
        if (
            ord_sw.get("payment_method") == "DALIPAY"
            and str(ord_sw.get("dalipay_uuid") or "").strip()
            and str(ord_sw.get("dalipay_status") or "").strip().lower() == "processing"
        ):
            await query.answer(
                "⏳ Ombi la PIN la Dalipay bado linachakatwa — subiri likamilike au lishindwe."
                if lang == "sw"
                else "⏳ Dalipay USSD Push is still processing — wait for it to finish or fail.",
                show_alert=True,
            )
            return
        prod_sw = await db.get_product(int(ord_sw["product_id"]))
        if not prod_sw or not prod_sw.get("is_active") or int(prod_sw.get("stock_count") or 0) <= 0:
            await query.answer(t("out_of_stock_alert", lang), show_alert=True)
            return
        methods_sw = [m for m in settings.enabled_payment_methods() if m != ord_sw.get("payment_method")]
        if prod_sw.get("local_price_only"):
            methods_sw = [m for m in methods_sw if m in ("DALIPAY", "SELCOM_LIPA")]
        sw_rows: list[list[InlineKeyboardButton]] = []
        if not prod_sw.get("local_price_only"):
            w_bal = await db.get_wallet_balance_usdt(user.id)
            if w_bal > 0:
                sw_rows.append([InlineKeyboardButton(
                    text=(f"👛 Lipa kwa Wallet (${w_bal:.2f})" if lang == "sw" else f"👛 Pay via Wallet (${w_bal:.2f})"),
                    callback_data=f"o:swpaygo:{oid_sw}:WALLET",
                )])
        icons_sw = {"BINANCE_PAY": "💛", "BEP20": "🟡", "SELCOM_LIPA": "🇹🇿", "DALIPAY": "🇹🇿"}
        for m_s in methods_sw:
            sw_rows.append([InlineKeyboardButton(
                text=f"{icons_sw.get(m_s, '💳')} {method_label(m_s, lang)}",
                callback_data=f"o:swpaygo:{oid_sw}:{m_s}",
            )])
        sw_rows.append([InlineKeyboardButton(text=("⬅️ Rudi kwenye Oda" if lang == "sw" else "⬅️ Back to Order"), callback_data=f"o:v:{oid_sw}")])
        await query.answer()
        await _safe_edit(
            query,
            (
                f"🔄 <b>Badili Njia ya Malipo — Oda #{esc(ord_sw['order_code'])}</b>\n\n"
                "<blockquote>Oda ya sasa itafutwa kiotomatiki na mpya itafunguliwa papo hapo kwa bidhaa ileile.</blockquote>"
                if lang == "sw"
                else f"🔄 <b>Switch Payment Method — Order #{esc(ord_sw['order_code'])}</b>\n\n"
                "<blockquote>This unpaid order will be cancelled automatically and replaced with the same item.</blockquote>"
            ),
            InlineKeyboardMarkup(sw_rows),
        )
        return

    if data.startswith("o:swpaygo:"):
        parts_sp = data.split(":")
        oid_sp = _arg_int(data, 2)
        target_m = parts_sp[3].upper() if len(parts_sp) > 3 else ""
        if oid_sp is None or target_m not in ("WALLET", "DALIPAY", "SELCOM_LIPA", "BINANCE_PAY", "BEP20"):
            await query.answer()
            return
        ord_sp = await db.get_order(oid_sp)
        if not ord_sp or int(ord_sp["user_id"]) != user.id or ord_sp["status"] != "PENDING":
            await query.answer("Oda haipatikani au imeshafungwa." if lang == "sw" else "Order unavailable or closed.", show_alert=True)
            return
        if ord_sp.get("submitted_tx_id"):
            await query.answer(t("cancel_blocked", lang), show_alert=True)
            return
        if (
            ord_sp.get("payment_method") == "DALIPAY"
            and str(ord_sp.get("dalipay_uuid") or "").strip()
            and str(ord_sp.get("dalipay_status") or "").strip().lower() in ("processing", "pending", "initiated", "queued")
        ):
            await query.answer("⏳ Subiri Dalipay ikamilike kwanza." if lang == "sw" else "⏳ Wait for Dalipay push to finish.", show_alert=True)
            return
        if not is_admin and await _is_locked(db):
            await query.answer(LOCKED_TEXT.get(lang, LOCKED_TEXT["en"]), show_alert=True)
            return
        pid_sp = int(ord_sp["product_id"])
        qty_sp = max(1, int(ord_sp.get("quantity") or 1))
        prod_sp = await db.get_product(pid_sp)
        if not prod_sp or not prod_sp.get("is_active") or prod_sp.get("is_deleted"):
            await query.answer("Bidhaa haipatikani kwa sasa." if lang == "sw" else "Product is currently unavailable.", show_alert=True)
            return
        if target_m == "WALLET" and bool(prod_sp.get("local_price_only")):
            await query.answer("Bidhaa hii inalipiwa kwa TZS pekee." if lang == "sw" else "This product can only be paid in TZS.", show_alert=True)
            return
        if target_m != "WALLET" and target_m not in getattr(settings, "payment_methods", ()):
            await query.answer("Njia hii ya malipo haipatikani kwa sasa." if lang == "sw" else "This payment method is currently unavailable.", show_alert=True)
            return
        cancelled_sp = await db.cancel_order(oid_sp, user.id)
        if not cancelled_sp:
            await query.answer("Haiwezekani kubadili oda hii." if lang == "sw" else "Could not switch this order.", show_alert=True)
            return
        context.user_data.setdefault("order_qty", {})[pid_sp] = qty_sp
        await query.answer("🔄 Inabadili njia ya malipo...")
        if target_m == "WALLET":
            if update.effective_chat:
                vip_w = await db.get_user_reseller_discount(user.id)
                w_txt, w_kb = await render_product_view(
                    db, settings, prod_sp, lang, coupon_code=ord_sp.get("coupon_code"),
                    qty=qty_sp, reseller_pct=vip_w, user_id=user.id,
                )
                await _safe_edit(query, w_txt, w_kb)
            return
        if update.effective_chat:
            await create_and_show_order(
                context, user, update.effective_chat.id, pid_sp, target_m, lang,
                coupon_code=ord_sp.get("coupon_code"), qty=qty_sp,
            )
        return

    # ---- Cancel Order ----
    if data.startswith("o:can:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if order["status"] == "PENDING" and order.get("submitted_tx_id"):
            await query.answer(t("cancel_blocked", lang), show_alert=True)
            return
        if (
            order["status"] == "PENDING"
            and order.get("payment_method") == "DALIPAY"
            and str(order.get("dalipay_uuid") or "").strip()
            and str(order.get("dalipay_status") or "").strip().lower() == "processing"
        ):
            await query.answer(
                "⏳ Ombi la PIN la Dalipay bado linachakatwa — subiri likamilike au lishindwe."
                if lang == "sw" else "⏳ Dalipay USSD Push is still processing — wait for it to finish or fail.",
                show_alert=True,
            )
            return
        cancelled = await db.cancel_order(order_id, user.id)
        await query.answer()
        if cancelled:
            await _safe_edit(
                query,
                t("order_cancelled", lang, order_code=esc(order["order_code"])),
                back_home_kb(lang),
            )
        else:
            await _safe_edit(
                query,
                t("verify_already_done", lang),
                back_home_kb(lang),
            )
        return

    # ---- Hide / Clear Unsuccessful Orders (Soft-hide preserves DB audit & anti-replay) ----
    if data.startswith("o:hide:"):
        oid_h = _arg_int(data, 2)
        if oid_h is None:
            await query.answer()
            return
        ok_h = await db.hide_user_order(oid_h, user.id) if hasattr(db, "hide_user_order") else False
        if not ok_h:
            await query.answer(
                "Oda hii haiwezi kuondolewa (huenda imelipwa au tayari imeondolewa)."
                if lang == "sw"
                else "This order cannot be removed (it may be paid or already hidden).",
                show_alert=True,
            )
            return
        await query.answer("🗑️ Imeondolewa kwenye orodha." if lang == "sw" else "🗑️ Removed from your list.")
        orders_h = await db.get_user_orders(user.id, limit=12)
        if not orders_h:
            await _safe_edit(query, t("orders_empty", lang), back_home_kb(lang))
            return
        from app.ui_kit import format_orders_header
        await _safe_edit(query, format_orders_header(t("orders_title", lang), orders_h, lang), orders_list_kb(orders_h, lang))
        return

    if data == "o:clrexp":
        cnt_d = await db.count_user_unsuccessful_orders(user.id) if hasattr(db, "count_user_unsuccessful_orders") else 0
        if cnt_d <= 0:
            await query.answer("Hakuna oda zilizokwisha za kuondoa." if lang == "sw" else "No expired/cancelled orders to clear.", show_alert=True)
            return
        await query.answer()
        sw_c = lang == "sw"
        kb_c = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                text=(f"🧹 Ndiyo, Ondoa Zote ({cnt_d})" if sw_c else f"🧹 Yes, Clear All ({cnt_d})"),
                callback_data="o:clrexp:go",
            )],
            [InlineKeyboardButton(text=("⬅️ Ghairi" if sw_c else "⬅️ Cancel"), callback_data="m:orders")],
        ])
        await _safe_edit(
            query,
            (
                f"🧹 <b>Ondoa Oda Zisizokamilika ({cnt_d})?</b>\n\n"
                "<blockquote>Oda zote za <b>EXPIRED / CANCELLED / REJECTED</b> ambazo hazijalipiwa zitaondolewa kwenye orodha yako.\n"
                "<i>Oda zilizolipwa (PAID) hazitaguswa.</i></blockquote>"
                if sw_c
                else f"🧹 <b>Clear Unsuccessful Orders ({cnt_d})?</b>\n\n"
                "<blockquote>All unpaid <b>EXPIRED / CANCELLED / REJECTED</b> orders will be removed from your list.\n"
                "<i>Paid orders are never affected.</i></blockquote>"
            ),
            kb_c,
        )
        return

    if data == "o:clrexp:go":
        removed = await db.clear_user_unsuccessful_orders(user.id) if hasattr(db, "clear_user_unsuccessful_orders") else 0
        await query.answer(
            f"🧹 Oda {removed} zimeondolewa!" if lang == "sw" else f"🧹 Cleared {removed} orders!"
        )
        orders_c = await db.get_user_orders(user.id, limit=12)
        if not orders_c:
            await _safe_edit(query, t("orders_empty", lang), back_home_kb(lang))
            return
        from app.ui_kit import format_orders_header
        await _safe_edit(query, format_orders_header(t("orders_title", lang), orders_c, lang), orders_list_kb(orders_c, lang))
        return

    # ---- My Orders ----
    if data == "m:orders":
        await query.answer()
        orders = await db.get_user_orders(user.id, limit=12)
        if not orders:
            await _safe_edit(query, t("orders_empty", lang), back_home_kb(lang))
            return
        from app.ui_kit import format_orders_header
        await _safe_edit(query, format_orders_header(t("orders_title", lang), orders, lang), orders_list_kb(orders, lang))
        return

    # ---- View Single Order ----
    if data.startswith("o:v:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        await query.answer()
        text, kb_v = await _render_order_detail_view(db, settings, order, lang)
        await _safe_edit(query, text, kb_v)
        return

    # ---- Phase 2: Opt-In Wallet Auto-Renew Toggle (All Eligible Services) ----
    if data.startswith("o:ar:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        res_ar = await db.toggle_order_auto_renew(order_id, user.id)
        if not res_ar.get("ok"):
            err_ar = res_ar.get("error")
            msg_ar = (
                "⛔ Huduma hii haiwezi kuwashwa Auto-Renew."
                if lang == "sw"
                else "⛔ This service is not eligible for Wallet Auto-Renew."
            )
            if err_ar == "not_found":
                msg_ar = t("order_not_found", lang)
            await query.answer(msg_ar, show_alert=True)
            return
        turned_on = bool(res_ar["auto_renew"])
        await query.answer(
            ("✅ Auto-Renew imewashwa (itakata Wallet kabla haijaisha)." if turned_on else "⭕ Auto-Renew imezimwa.")
            if lang == "sw"
            else ("✅ Auto-Renew enabled (will renew via Wallet before expiry)." if turned_on else "⭕ Auto-Renew disabled."),
            show_alert=True,
        )
        fresh_o = await db.get_order(order_id)
        if fresh_o:
            text, kb_v = await _render_order_detail_view(db, settings, fresh_o, lang)
            await _safe_edit(query, text, kb_v)
        return

    # ---- Phase 3: One-Tap 3x-ui Server / SNI Switcher ----
    if data.startswith("o:sw:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["status"] != "PAID" or order.get("refunded_at"):
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        sw_cd_last = int(order.get("xui_last_switched_at") or 0)
        now_sw = int(time.time())
        if sw_cd_last > 0 and (now_sw - sw_cd_last) < 86400:
            hrs_left = max(1, int((86400 - (now_sw - sw_cd_last) + 3599) // 3600))
            await query.answer(
                f"⏳ Unaweza kubadili server mara 1 kwa saa 24. Jaribu tena baada ya saa {hrs_left}."
                if lang == "sw"
                else f"⏳ You can switch servers once every 24h. Try again in {hrs_left}h.",
                show_alert=True,
            )
            return
        cur_prod = await db.get_product(int(order["product_id"])) or {}
        targets = await _list_xui_switch_targets(db, order, cur_prod)
        if not targets:
            await query.answer(
                "ℹ️ Hakuna server/SNI mbadala zinazopatikana kwa kifurushi hiki kwa sasa."
                if lang == "sw"
                else "ℹ️ No alternative servers/SNIs are currently available for this plan.",
                show_alert=True,
            )
            return
        await query.answer()
        sw_l = lang == "sw"
        rows_sw: list[list[InlineKeyboardButton]] = []
        for tp_item in targets:
            tname = tp_item["name_sw"] if sw_l else tp_item["name_en"]
            tsni = str(tp_item.get("xui_sni") or tp_item.get("xui_host") or "")[:24]
            lbl = f"🔀 {tname}" + (f" ({tsni})" if tsni else "")
            rows_sw.append([InlineKeyboardButton(lbl[:60], callback_data=f"o:swgo:{order_id}:{tp_item['id']}")])
        rows_sw.append([InlineKeyboardButton("⬅️ Rudi Kwenye Oda" if sw_l else "⬅️ Back to Order", callback_data=f"o:v:{order_id}")])
        sw_txt = (
            f"🔀 <b>Badili Server / SNI — Oda #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>Chagua server/SNI mpya hapa chini.\n"
            "• Salio lako la GB na muda uliobaki <b>vitahamishwa vyote</b>.\n"
            "• Link ya zamani itafutwa na utapewa link mpya papo hapo.\n"
            "• Kikomo: mara 1 kwa masaa 24.</blockquote>"
            if sw_l
            else f"🔀 <b>Switch Server / SNI — Order #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>Choose an alternative server/SNI below.\n"
            "• Your remaining GB and expiry time will be <b>carried over</b>.\n"
            "• Your old config will be replaced immediately with a new link.\n"
            "• Limit: once every 24 hours.</blockquote>"
        )
        await _safe_edit(query, sw_txt, InlineKeyboardMarkup(rows_sw))
        return

    if data.startswith("o:swgo:"):
        order_id = _arg_int(data, 2)
        target_pid = _arg_int(data, 3)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["status"] != "PAID" or order.get("refunded_at"):
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        xui_c_sw = context.application.bot_data.get("xui")
        if not xui_c_sw or not getattr(xui_c_sw, "configured", False):
            await query.answer("⚠️ 3x-ui panel haipo hewani sasa." if lang == "sw" else "⚠️ 3x-ui panel unavailable.", show_alert=True)
            return
        now_sw = int(time.time())
        sw_cd_last = int(order.get("xui_last_switched_at") or 0)
        if sw_cd_last > 0 and (now_sw - sw_cd_last) < 86400:
            await query.answer("⏳ Subiri masaa 24 kabla ya kubadili tena." if lang == "sw" else "⏳ Please wait 24h between server switches.", show_alert=True)
            return

        cur_prod = await db.get_product(int(order["product_id"])) or {}
        targets = await _list_xui_switch_targets(db, order, cur_prod)
        tgt_prod = next((p for p in targets if int(p["id"]) == int(target_pid or 0)), None)
        if not tgt_prod:
            await query.answer("⛔ Server hii haikubaliki kwa kifurushi chako." if lang == "sw" else "⛔ Target server is not eligible for your plan.", show_alert=True)
            return

        old_emails = [e.strip() for e in str(order.get("xui_client_email") or "").split(",") if e.strip()]
        old_uuids = [u.strip() for u in str(order.get("xui_client_uuid") or "").split(",") if u.strip()]
        if len(old_emails) != 1 or len(old_uuids) != 1:
            await query.answer("⛔ Oda hii haiwezi kuhamishwa kiotomatiki." if lang == "sw" else "⛔ This order cannot be auto-switched.", show_alert=True)
            return
        old_email, old_uuid = old_emails[0], old_uuids[0]
        old_ib = int(order.get("xui_inbound_id") or cur_prod.get("xui_inbound_id") or 0)

        try:
            st_live = await asyncio.to_thread(xui_c_sw.get_client_usage, old_email)
        except Exception:
            st_live = None
        if not st_live or not st_live.get("enable", True):
            await query.answer("⛔ Kifurushi chako hakiko hai kwenye panel." if lang == "sw" else "⛔ Your active VPN client could not be verified on the panel.", show_alert=True)
            return
        exp_ts_sw = st_live.get("expiry_ts")
        if exp_ts_sw and int(exp_ts_sw) <= now_sw + 300:
            await query.answer("⛔ Muda wa kifurushi umekwisha — tafadhali Renew kwanza." if lang == "sw" else "⛔ Plan expired — please renew first.", show_alert=True)
            return
        tot_b_sw = int(st_live.get("total_bytes") or 0)
        rem_b_sw = st_live.get("rem_bytes")
        if tot_b_sw > 0 and (rem_b_sw is None or int(rem_b_sw) < 50 * 1024 * 1024):
            await query.answer("⛔ Data imebaki chini ya 50 MB — tafadhali Renew kwanza." if lang == "sw" else "⛔ Less than 50 MB left — please renew first.", show_alert=True)
            return

        await query.answer("🔀")
        rem_gb = round(float(rem_b_sw) / float(1024 ** 3), 3) if (tot_b_sw > 0 and rem_b_sw is not None) else 0.0
        rem_hours = max(1.0, round(float(int(exp_ts_sw) - now_sw) / 3600.0, 2)) if exp_ts_sw else 0.0
        tgt_ib = int(tgt_prod["xui_inbound_id"])
        tgt_proto = str(tgt_prod.get("xui_protocol") or "vless")
        tgt_host = str(tgt_prod.get("xui_host") or "")
        tgt_sni = str(tgt_prod.get("xui_sni") or "")
        tgt_port = int(tgt_prod.get("xui_port") or 443)
        tgt_name = str(tgt_prod.get("name_sw") if lang == "sw" else tgt_prod.get("name_en") or "VPN")
        new_email = f"Global_eSIM_{order['order_code']}_S{now_sw % 10000}"

        # Provision new client FIRST (zero-loss guarantee if panel fails)
        try:
            prov_sw = await asyncio.to_thread(
                xui_c_sw.add_client,
                inbound_id=tgt_ib,
                email_tag=new_email,
                exact_email=new_email,
                total_gb=rem_gb,
                validity_hours=rem_hours,
                protocol=tgt_proto,
                host=tgt_host,
                sni=tgt_sni,
                port=tgt_port,
                remark=f"{tgt_name[:24]} #{order['order_code']}",
                tg_id=int(user.id),
            )
        except Exception as exc:
            logger.exception("Server switch add_client failed order %s: %s", order["order_code"], exc)
            await _safe_edit(
                query,
                "❌ <b>Imeshindikana kuhamisha server sasa hivi.</b> Link yako ya zamani bado inafanya kazi."
                if lang == "sw"
                else "❌ <b>Server switch failed right now.</b> Your existing config was NOT touched and still works.",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Rudi" if lang == "sw" else "⬅️ Back", callback_data=f"o:v:{order_id}")]]),
            )
            return

        new_uri = str(prov_sw["uri"])
        new_uuid = str(prov_sw["client_id"])
        final_em = str(prov_sw.get("email") or new_email)

        await db.record_xui_server_switch(
            order_id=order_id,
            new_email=final_em,
            new_uuid=new_uuid,
            new_inbound_id=tgt_ib,
            new_uri=new_uri,
            new_product_id=int(tgt_prod["id"]),
            new_product_name=tgt_name,
        )

        # Delete old client best-effort after new config is safely persisted
        try:
            await asyncio.to_thread(xui_c_sw.delete_client, old_email, inbound_id=old_ib, client_uuid=old_uuid)
        except Exception as exc_del:
            logger.warning("Server switch old client delete warning (%s): %s", old_email, exc_del)

        from app.product_types import fmt_gb_bytes
        gb_show = fmt_gb_bytes(rem_b_sw) if tot_b_sw > 0 else ("Bila kikomo" if lang == "sw" else "Unlimited")
        left_show = _fmt_time_left_short(exp_ts_sw, now_sw, lang)
        done_sw_txt = (
            f"🔀✅ <b>Server Imebadilishwa — Oda #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>"
            f"🖥️ <b>Server Mpya:</b> {esc(tgt_name)}\n"
            f"📊 <b>Data Iliyohamishwa:</b> <b>{esc(gb_show)}</b>\n"
            f"⏳ <b>Muda Uliobaki:</b> <b>{esc(left_show)}</b>\n"
            f"🏷️ <b>ID Mpya:</b> <code>{esc(final_em)}</code>"
            "</blockquote>\n\n"
            f"🔗 <b>Link Mpya (Copy &amp; Import):</b>\n<code>{esc(new_uri)}</code>"
            if lang == "sw"
            else f"🔀✅ <b>Server Switched — Order #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>"
            f"🖥️ <b>New Server:</b> {esc(tgt_name)}\n"
            f"📊 <b>Carried Over Data:</b> <b>{esc(gb_show)}</b>\n"
            f"⏳ <b>Remaining Time:</b> <b>{esc(left_show)}</b>\n"
            f"🏷️ <b>New ID:</b> <code>{esc(final_em)}</code>"
            "</blockquote>\n\n"
            f"🔗 <b>New Config (Copy &amp; Import):</b>\n<code>{esc(new_uri)}</code>"
        )
        done_sw_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📡 Huduma Zangu Hai" if lang == "sw" else "📡 Active Services", callback_data="m:services")],
            [InlineKeyboardButton("📄 Maelezo ya Oda" if lang == "sw" else "📄 Order Details", callback_data=f"o:v:{order_id}")],
        ])
        await _safe_edit(query, done_sw_txt, done_sw_kb)
        return

    # ---- F4: Customer Refund PAID_NO_STOCK Order to Wallet (2-Step Confirm) ----
    if data.startswith("o:rfw:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["status"] != "PAID_NO_STOCK" or order.get("refunded_at") or order["payment_method"] == "REDEEM":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        await query.answer()
        txt = (
            f"💸 <b>Rudisha Malipo Kwenye Wallet — Oda #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>Ukithibitisha, oda hii itaghairiwa na thamani yake kamili itawekwa kwenye "
            "<b>Wallet yako ya Bot</b> ili ununue kifurushi kingine chochote papo hapo.</blockquote>"
            if lang == "sw"
            else f"💸 <b>Refund to Bot Wallet — Order #{esc(order['order_code'])}</b>\n\n"
            "<blockquote>If you confirm, this order will be cancelled and its full value will be credited to your "
            "<b>Bot Wallet</b> so you can instantly buy any available plan.</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text=("✅ Thibitisha Rudisha Kwenye Wallet" if lang == "sw" else "✅ Confirm Refund to Wallet"), callback_data=f"o:rfwc:{order_id}")],
            [InlineKeyboardButton(text=("⬅️ Rudi Nyuma" if lang == "sw" else "⬅️ Back"), callback_data=f"o:v:{order_id}")],
        ])
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("o:rfwc:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order["status"] != "PAID_NO_STOCK" or order.get("refunded_at") or order["payment_method"] == "REDEEM":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        rres = await db.refund_paid_no_stock_to_wallet_atomic(order_id, default_tzs_rate=settings.usdt_to_tzs_rate)
        if not rres:
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        await query.answer("✅")
        done_txt = (
            f"✅ <b>Imefanikiwa!</b>\n\n"
            f"<blockquote><b>+{rres['refund_usdt']:.2f} USDT</b> imewekwa kwenye Wallet yako kutokana na Oda "
            f"<code>#{esc(order['order_code'])}</code>.\n"
            f"💰 <b>Salio Jipya la Wallet:</b> <b>{rres['new_balance_usdt']:.2f} USDT</b></blockquote>"
            if lang == "sw"
            else f"✅ <b>Refund Complete!</b>\n\n"
            f"<blockquote><b>+{rres['refund_usdt']:.2f} USDT</b> has been added to your Wallet for Order "
            f"<code>#{esc(order['order_code'])}</code>.\n"
            f"💰 <b>New Wallet Balance:</b> <b>{rres['new_balance_usdt']:.2f} USDT</b></blockquote>"
        )
        await _safe_edit(query, done_txt, wallet_kb(lang))
        await verifier.alert_admins(
            context.bot,
            f"💸 <b>Customer Self-Refunded PAID_NO_STOCK to Wallet</b>\n"
            f"Order: <code>#{esc(order['order_code'])}</code> | User: <code>{user.id}</code>\n"
            f"Credited: <b>+{rres['refund_usdt']:.2f} USDT</b> (New wallet: <b>{rres['new_balance_usdt']:.2f} USDT</b>)",
        )
        return

    # ---- Resend Purchased QR ----
    # ---- 3x-ui 1-Click Renewal of Same File / UUID (Wallet, Selcom, Binance, BEP20) ----
    if data.startswith("o:rnw:"):
        parent_oid = _arg_int(data, 2)
        parent = await db.get_order(parent_oid) if parent_oid else None
        if not parent or parent["user_id"] != user.id or parent["status"] != "PAID" or parent.get("refunded_at") or not parent.get("xui_client_uuid"):
            await query.answer("⚠️ Oda hii haiwezi kurenewiwa / Order not eligible for renewal.", show_alert=True)
            return
        prod = await db.get_product(int(parent["product_id"]))
        if not prod or not prod["is_active"]:
            await query.answer("⚠️ Kifurushi hiki hakipatikani kwa sasa.", show_alert=True)
            return
        chat_id_rnw = query.message.chat_id if query.message else int(parent["chat_id"])
        if not await ensure_product_country_access(
            context, user, chat_id_rnw, int(prod["id"]), lang, pending_action="order", query=query
        ):
            return
        await query.answer()
        sw_r = lang == "sw"
        from decimal import Decimal as _Dec
        from app.button_style import InlineKeyboardButton as _RB, InlineKeyboardMarkup as _RM, make_button as _rmb
        from app.selcom import SELCOM as _R_SEL, compute_tzs_amount as _r_tzs, fmt_tzs as _r_fmt_tzs

        methods = settings.enabled_payment_methods()
        has_dp = "DALIPAY" in methods
        has_sel = (_R_SEL in methods) or has_dp
        is_loc_r = bool(prod.get("local_price_only"))
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if (has_sel or is_loc_r) else settings.usdt_to_tzs_rate
        fixed_tzs = await db.get_product_tzs_price(int(prod["id"])) if (has_sel or is_loc_r) else None
        tzs_val = _r_tzs(prod["price_usdt"], rate, fixed_tzs) if (has_sel or is_loc_r) else 0
        wal_bal = await db.get_wallet_balance_usdt(user.id)
        gb_lim = float(prod.get("xui_gb_limit") or 0)
        v_days = int(prod.get("validity_days") or 0)
        gb_lbl = f"{gb_lim:g} GB" if gb_lim > 0 else ("Bila kikomo" if sw_r else "Unlimited")
        d_lbl = f"{v_days} siku" if (sw_r and v_days > 0) else (f"{v_days} days" if v_days > 0 else ("Bila kikomo" if sw_r else "Unlimited"))

        price_line = (
            f"<b>{_r_fmt_tzs(tzs_val)} TZS</b>"
            if is_loc_r
            else f"<b>${esc(prod['price_usdt'])} USDT</b>" + (f" / <b>{_r_fmt_tzs(tzs_val)} TZS</b>" if has_sel else "")
        )
        rows_r: list[list[Any]] = []
        if not is_loc_r and wal_bal >= _Dec(str(prod["price_usdt"])):
            rows_r.append([_rmb(f"👛 Renew Kwa Wallet (${prod['price_usdt']} · Salio: ${wal_bal:.2f})" if sw_r else f"👛 Renew with Wallet (${prod['price_usdt']} · Bal: ${wal_bal:.2f})", f"o:rnwpay:{parent_oid}:WALLET", "success")])
        if has_dp:
            rows_r.append([_rmb(f"🇹🇿 Lipa kwa Simu — AutoPay ({_r_fmt_tzs(tzs_val)} TZS)" if sw_r else f"🇹🇿 Mobile Money AutoPay ({_r_fmt_tzs(tzs_val)} TZS)", f"o:rnwpay:{parent_oid}:DALIPAY", "primary")])
        elif _R_SEL in methods:
            rows_r.append([_rmb(f"🇹🇿 Lipa Namba ({_r_fmt_tzs(tzs_val)} TZS)" if sw_r else f"🇹🇿 Lipa Namba TZ ({_r_fmt_tzs(tzs_val)} TZS)", f"o:rnwpay:{parent_oid}:SELCOM_LIPA", "primary")])
        if not is_loc_r and "BINANCE_PAY" in methods:
            rows_r.append([_RB(text=f"🟡 Binance Pay (${prod['price_usdt']} USDT)", callback_data=f"o:rnwpay:{parent_oid}:BINANCE_PAY")])
        if not is_loc_r and "BEP20" in methods:
            rows_r.append([_RB(text=f"⛓️ USDT BEP20 (${prod['price_usdt']} USDT)", callback_data=f"o:rnwpay:{parent_oid}:BEP20")])
        rows_r.append([_RB(text=("⬅️ Rudi Kwenye Oda" if sw_r else "⬅️ Back to Order"), callback_data=f"o:v:{parent_oid}")])

        r_txt = (
            f"🔄 <b>Ongeza Muda / Renew Faili Lako — #{esc(parent['order_code'])}</b>\n\n"
            "<blockquote>"
            f"📦 <b>Kifurushi:</b> {esc(prod['name_sw'] if sw_r else prod['name_en'])}\n"
            f"🏷️ <b>Akaunti/ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
            f"📊 <b>Data Mpya:</b> <b>{esc(gb_lbl)}</b> | ⏳ <b>Muda:</b> <b>+{esc(d_lbl)}</b>\n"
            f"💵 <b>Bei:</b> {price_line}\n\n"
            "⚡ <i>Huhitaji kudownload faili jipya — faili lako lilelile la zamani litawaka tena sekunde chache baada ya malipo!</i>"
            "</blockquote>"
            if sw_r
            else f"🔄 <b>Renew Existing VPN File — #{esc(parent['order_code'])}</b>\n\n"
            "<blockquote>"
            f"📦 <b>Plan:</b> {esc(prod['name_en'])}\n"
            f"🏷️ <b>Client ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
            f"📊 <b>Quota:</b> <b>{esc(gb_lbl)}</b> | ⏳ <b>Extend:</b> <b>+{esc(d_lbl)}</b>\n"
            f"💵 <b>Price:</b> {price_line}\n\n"
            "⚡ <i>No new file needed — your existing VPN file reactivates automatically right after payment!</i>"
            "</blockquote>"
        )
        await _safe_edit(query, r_txt, _RM(rows_r))
        return

    if data.startswith("o:rnwpay:"):
        parts_rp = data.split(":")
        parent_oid = int(parts_rp[2]) if len(parts_rp) > 2 and parts_rp[2].isdigit() else 0
        pay_m = parts_rp[3] if len(parts_rp) > 3 else ""
        parent = await db.get_order(parent_oid) if parent_oid else None
        if not parent or parent["user_id"] != user.id or parent["status"] != "PAID" or parent.get("refunded_at") or not parent.get("xui_client_uuid"):
            await query.answer("⚠️ Oda haiwezi kurenewiwa.", show_alert=True)
            return
        pid_r = int(parent["product_id"])
        prod_r = await db.get_product(pid_r)
        if not prod_r or not prod_r["is_active"]:
            await query.answer("⚠️ Kifurushi hiki hakipatikani kwa sasa.", show_alert=True)
            return
        if prod_r.get("local_price_only") and pay_m not in (SELCOM, "DALIPAY"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        tgt_chat = query.message.chat_id if query.message else int(parent["chat_id"])
        if not await ensure_product_country_access(
            context, user, tgt_chat, pid_r, lang, pending_action=("wallet" if pay_m == "WALLET" else "order"), method=pay_m, query=query
        ):
            return
        if pay_m == "WALLET":
            from decimal import Decimal as _RDec, ROUND_HALF_UP as _RRHU
            from app.pricing import resolve_qty_pricing as _rqp
            is_vr = prod_r.get("vendor_id") is not None
            vip_r = 0 if is_vr else await db.get_user_reseller_discount(user.id)
            fl_r = 0 if is_vr else await db.get_active_flash_pct(pid_r, prod_r.get("category"))
            pr_rnw = _rqp(prod_r["price_usdt"], 1, vip_pct=vip_r, bundle_tiers=[], flash_pct=fl_r)
            need_r = pr_rnw.subtotal_usdt
            bal_r = await db.get_wallet_balance_usdt(user.id)
            if bal_r < need_r:
                short_r = (need_r - bal_r).quantize(_RDec("0.01"))
                await query.answer(
                    t("wallet_insufficient", lang, bal=f"{bal_r:.2f}", short=f"{short_r:.2f}", need=f"{need_r:.2f}"),
                    show_alert=True,
                )
                return
            context.user_data["rnw_wal_confirm"] = {
                "parent_oid": parent_oid,
                "product_id": pid_r,
                "expected_units": int((need_r * 10000).to_integral_value(_RRHU)),
                "ts": time.time(),
            }
            await query.answer()
            pname_r = prod_r["name_sw"] if lang == "sw" else prod_r["name_en"]
            c_txt_r = (
                f"🔄👛 <b>Thibitisha Renewal kwa Wallet</b>\n\n"
                f"<blockquote>📦 <b>Kifurushi:</b> {esc(pname_r)}\n"
                f"🏷️ <b>Akaunti/ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
                f"💵 <b>Kiasi:</b> <b>{need_r:.2f} USDT</b>\n"
                f"💰 <b>Salio Lako:</b> {bal_r:.2f} USDT</blockquote>\n"
                "Bonyeza <b>Thibitisha Renewal</b> kukata salio na kuhuisha papo hapo:"
                if lang == "sw"
                else f"🔄👛 <b>Confirm Wallet Renewal</b>\n\n"
                f"<blockquote>📦 <b>Plan:</b> {esc(pname_r)}\n"
                f"🏷️ <b>Client ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
                f"💵 <b>Total:</b> <b>{need_r:.2f} USDT</b>\n"
                f"💰 <b>Your Balance:</b> {bal_r:.2f} USDT</blockquote>\n"
                "Tap <b>Confirm Renewal</b> to deduct from your wallet and renew instantly:"
            )
            c_kb_r = InlineKeyboardMarkup([
                [InlineKeyboardButton(text=("✅ Thibitisha Renewal" if lang == "sw" else "✅ Confirm Renewal"), callback_data=f"o:rnwpayc:{parent_oid}:WALLET")],
                [InlineKeyboardButton(text=("⬅️ Rudi Nyuma" if lang == "sw" else "⬅️ Back"), callback_data=f"o:rnw:{parent_oid}")],
            ])
            await _safe_edit(query, c_txt_r, c_kb_r)
            return

        if pay_m not in settings.enabled_payment_methods():
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        try:
            exp_min = settings.selcom_order_expire_minutes if pay_m in (SELCOM, "DALIPAY") else settings.order_expire_minutes
            ord_r = await db.create_order(
                user.id, tgt_chat, pid_r, pay_m, exp_min,
                lang=lang,
                grace_minutes=settings.late_payment_grace_minutes,
                max_unpaid=settings.max_unpaid_orders,
                unpaid_window_minutes=settings.unpaid_window_minutes,
                default_tzs_rate=settings.usdt_to_tzs_rate,
                max_awaiting=settings.max_awaiting_approval,
                renew_target_order_id=parent_oid,
            )
        except ManualApprovalLimit:
            await query.answer(t("selcom_limit", lang), show_alert=True)
            return
        except OrderLimitReached:
            await query.answer(t("order_limit", lang), show_alert=True)
            return
        if not ord_r:
            await query.answer("⚠️ Imeshindwa kuunda oda ya renewal.", show_alert=True)
            return
        await query.answer("✅ Oda ya Renewal imeundwa!")
        for old_r in ord_r.pop("superseded", []):
            mid_o = old_r.get("payment_message_id")
            if mid_o and (not query.message or query.message.message_id != mid_o):
                try:
                    await context.bot.edit_message_text(
                        chat_id=old_r["chat_id"],
                        message_id=int(mid_o),
                        text=t("order_superseded_closed", lang, order_code=esc(old_r["order_code"])),
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass
        has_qr_r = pay_m == SELCOM and bool(await db.get_setting("selcom_qr_file_id", ""))
        txt_p = _payment_text(ord_r, pay_m, settings, lang)
        kb_p = order_payment_kb(ord_r["id"], lang, pay_m, has_selcom_qr=has_qr_r)
        await _safe_edit(query, f"🔄 <i>Renewal: <code>{esc(parent.get('xui_client_email') or '')}</code></i>\n\n" + txt_p, kb_p)
        if query.message:
            await db.set_order_payment_message_id(ord_r["id"], query.message.message_id)
            untrack_ui_msg(context, tgt_chat, query.message.message_id)
        return

    if data.startswith("o:rnwpayc:"):
        parts_rc = data.split(":")
        parent_oid = int(parts_rc[2]) if len(parts_rc) > 2 and parts_rc[2].isdigit() else 0
        snap_rc = context.user_data.pop("rnw_wal_confirm", None)
        if (
            not isinstance(snap_rc, dict)
            or int(snap_rc.get("parent_oid") or 0) != parent_oid
            or (time.time() - float(snap_rc.get("ts") or 0)) > 180
        ):
            await query.answer(
                "⚠️ Thibitisho limeisha muda au tayari limetumika. Tafadhali bonyeza Renew tena."
                if lang == "sw"
                else "⚠️ Confirmation expired or already processed. Please tap Renew again.",
                show_alert=True,
            )
            return
        parent = await db.get_order(parent_oid) if parent_oid else None
        if not parent or parent["user_id"] != user.id or parent["status"] != "PAID" or parent.get("refunded_at") or not parent.get("xui_client_uuid"):
            await query.answer("⚠️ Oda haiwezi kurenewiwa.", show_alert=True)
            return
        pid_r = int(parent["product_id"])
        prod_r = await db.get_product(pid_r)
        if not prod_r or not prod_r["is_active"] or prod_r.get("local_price_only"):
            await query.answer("⚠️ Kifurushi hiki hakipatikani kwa sasa.", show_alert=True)
            return
        tgt_chat = query.message.chat_id if query.message else int(parent["chat_id"])
        if not await ensure_product_country_access(
            context, user, tgt_chat, pid_r, lang, pending_action="wallet", method="WALLET", query=query
        ):
            return
        exp_u_r = int(snap_rc["expected_units"]) if snap_rc.get("expected_units") is not None else None
        res_w = await db.purchase_with_wallet_atomic(
            user.id, tgt_chat, pid_r, lang=lang, expected_units=exp_u_r, renew_target_order_id=parent_oid
        )
        if not res_w.get("ok"):
            err = res_w.get("error") or "failed"
            await query.answer(f"⚠️ Wallet renewal failed ({err}).", show_alert=True)
            return
        await query.answer("🔄 Inahuisha kifurushi chako...")
        ord_r = res_w["order"]
        if query.message:
            untrack_ui_msg(context, tgt_chat, query.message.message_id)
        _ver_r = context.application.bot_data["verifier"]
        ok_r = await _ver_r.deliver_and_mark(context.bot, ord_r, [])
        await _ver_r._reward_referrer(context.bot, ord_r)
        await _ver_r.alert_admins(
            context.bot,
            f"🔄👛 <b>New Wallet 3x-ui Renewal</b>\n"
            f"Order: <code>#{esc(ord_r['order_code'])}</code> (Parent #{esc(parent['order_code'])})\n"
            f"Plan: <b>{esc(ord_r['product_name_snapshot'])}</b> · <b>{esc(ord_r['expected_amount'])} USDT</b>\n"
            f"Buyer: <code>{user.id}</code> | Status: {'✅ Renewed' if ok_r else '⏳ Retrying'}",
        )
        await _safe_edit(
            query,
            f"✅ <b>Malipo ya Wallet Yamepokelewa — #{esc(ord_r['order_code'])}</b>\n"
            + ("🚀 Faili lako limehuishwa (Renewed)!" if ok_r else "⏳ Inakamilisha kuhuisha kwenye seva..."),
            order_detail_kb(ord_r, lang, grace_minutes=settings.late_payment_grace_minutes),
        )
        return

    if data.startswith("o:xui:"):
        order_id = _arg_int(data, 2)
        order = await db.get_order(order_id) if order_id else None
        if not order or order["user_id"] != user.id or order.get("refunded_at") or not order.get("xui_client_email"):
            await query.answer(t("qr_unavailable", lang), show_alert=True)
            return
        xui_c = context.application.bot_data.get("xui")
        if xui_c is None or not getattr(xui_c, "configured", False):
            await query.answer("⚠️ 3x-ui panel haijaunganishwa.", show_alert=True)
            return
        cd_map = context.application.bot_data.setdefault("_xui_usage_cd", {})
        cd_key = (int(user.id), int(order["id"]))
        now_m = time.monotonic()
        if now_m - float(cd_map.get(cd_key, 0.0)) < 10.0:
            await query.answer("⏳ Subiri sekunde 10 kabla ya kuangalia tena.", show_alert=True)
            return
        cd_map[cd_key] = now_m
        from app.domain.ttl_cache import prune_expired_stamps
        prune_expired_stamps(cd_map, now_m, max_age_s=60.0, max_entries=500)
        await query.answer("📊 ...")
        from app.product_types import fmt_gb_bytes
        emails = [e.strip() for e in str(order["xui_client_email"]).split(",") if e.strip()]
        blocks: list[str] = []
        for em in emails[:5]:
            try:
                st_u = await asyncio.to_thread(xui_c.get_client_usage, em)
            except Exception:
                st_u = None
            if not st_u:
                blocks.append(f"• <code>{esc(em)}</code>: <i>Taarifa hazikupatikana / Not found</i>")
                continue
            used_s = fmt_gb_bytes(st_u["used_bytes"])
            if st_u["total_bytes"] > 0:
                q_line = f"Zimetumika: <b>{used_s}</b> / {fmt_gb_bytes(st_u['total_bytes'])} · Imebaki: <b>{fmt_gb_bytes(st_u['rem_bytes'])}</b>"
            else:
                q_line = f"Zimetumika: <b>{used_s}</b> · Kikomo: <b>Unlimited</b>"
            exp_s = _fmt_utc_full(st_u["expiry_ts"]) if st_u.get("expiry_ts") else "-"
            blocks.append(
                f"• <code>{esc(em)}</code> ({'🟢 Active' if st_u['enable'] else '🔴 Disabled'})\n"
                f"  {q_line}\n"
                f"  ⏳ Exp: {esc(exp_s)} UTC"
            )
        await context.bot.send_message(
            chat_id=order["chat_id"],
            text=f"📊 <b>Matumizi ya Data — Oda #{esc(order['order_code'])}</b>\n\n<blockquote>" + "\n\n".join(blocks) + "</blockquote>",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    if data in ("m:services", "m:xusage_me"):
        if db.is_user_banned_fast(user.id):
            await query.answer("⛔ Akaunti yako imezuiwa.", show_alert=True)
            return
        cd_map = context.application.bot_data.setdefault("_xui_usage_cd", {})
        is_refresh = data == "m:xusage_me"
        cd_key = ("xusage_me" if is_refresh else "m_services", int(user.id))
        wait_s = 10.0 if is_refresh else 3.0
        now_m = time.monotonic()
        if now_m - float(cd_map.get(cd_key, 0.0)) < wait_s:
            await query.answer(
                f"⏳ Subiri sekunde {int(wait_s)} kabla ya kuangalia tena." if lang == "sw" else f"⏳ Please wait {int(wait_s)} seconds before refreshing again.",
                show_alert=True,
            )
            return
        cd_map[cd_key] = now_m
        from app.domain.ttl_cache import prune_expired_stamps
        prune_expired_stamps(cd_map, now_m, max_age_s=60.0, max_entries=500)
        await query.answer("🔄" if is_refresh else "📡")
        xui_c_r = context.application.bot_data.get("xui")
        txt_r, kb_r = await _build_active_services_view(db, xui_c_r, user.id, lang)
        await _safe_edit(query, txt_r, kb_r)
        return

    if data.startswith("o:res:"):
        order_id = _arg_int(data, 2)
        if order_id is None:
            await query.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != user.id or order["status"] != "PAID" or order.get("refunded_at"):
            await query.answer(t("qr_unavailable", lang), show_alert=True)
            return
        if order.get("xui_config_uri") and not order.get("qr_stock_id"):
            ok_rx, rx_cnt = await db.increment_order_resend(order["id"], user.id, max_resends=5)
            if not ok_rx:
                await query.answer("⚠️ Resend limit reached (5/5).", show_alert=True)
                return
            await query.answer(f"🔗 ({rx_cnt}/5)")
            uris = [u.strip() for u in str(order["xui_config_uri"]).splitlines() if u.strip()]
            xui_c2 = context.application.bot_data.get("xui")
            if xui_c2 is not None and getattr(xui_c2, "configured", False) and order.get("xui_client_uuid"):
                try:
                    prod_rx = await db.get_product(int(order["product_id"])) or {}
                    rx_ib = int(order.get("xui_inbound_id") or prod_rx.get("xui_inbound_id") or settings.xui_inbound_id or 0)
                    rx_host = str(prod_rx.get("xui_host") or settings.xui_host or "").strip()
                    rx_sni = str(prod_rx.get("xui_sni") or "").strip()
                    rx_pr = str(prod_rx.get("xui_protocol") or settings.xui_protocol or "vmess")
                    if rx_ib > 0 and rx_host:
                        u_list = [x.strip() for x in str(order["xui_client_uuid"]).split(",") if x.strip()]
                        e_list = [x.strip() for x in str(order.get("xui_client_email") or "").split(",") if x.strip()]
                        rebuilt = []
                        for idx_u, cid_u in enumerate(u_list):
                            em_u = e_list[idx_u] if idx_u < len(e_list) else f"Global_eSIM_{order['order_code']}"
                            rebuilt.append(
                                await asyncio.to_thread(
                                    xui_c2.rebuild_client_uri,
                                    inbound_id=rx_ib,
                                    client_id=cid_u,
                                    email=em_u,
                                    host=rx_host,
                                    port=int(prod_rx.get("xui_port") or settings.xui_port or 443),
                                    protocol=rx_pr,
                                    sni=rx_sni,
                                    remark=f"{order['product_name_snapshot'][:28]} #{order['order_code']}",
                                )
                            )
                        if rebuilt:
                            uris = rebuilt
                except Exception:  # noqa: BLE001
                    pass
            blocks = "\n".join(f"<code>{esc(u)}</code>" for u in uris)
            await context.bot.send_message(
                chat_id=order["chat_id"],
                text=f"🔗 <b>VPN Config — #{esc(order['order_code'])}</b>\n\n{blocks}",
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return
        if not order.get("qr_stock_id"):
            await query.answer(t("qr_unavailable", lang), show_alert=True)
            return
        if int(order.get("is_gift") or 0) == 1 and hasattr(db, "get_gift_order_items"):
            if on_cooldown(context, f"gift_res_{order_id}", 5):
                await query.answer("⏳ Subiri sekunde chache..." if lang == "sw" else "⏳ Please wait a few seconds...", show_alert=False)
                return
            g_items = await db.get_gift_order_items(order["id"])
            if not g_items:
                await query.answer(t("qr_unavailable", lang), show_alert=True)
                return
            await query.answer("🎁")
            lines_g = []
            for gi in g_items:
                st_g = ("✅ Imeshatumika" if lang == "sw" else "✅ Redeemed") if gi.get("redeem_used_at") else ("🟢 Hai (Haijatumika)" if lang == "sw" else "🟢 Active (Unused)")
                lines_g.append(f"🎟️ <code>{esc(gi.get('plain_code') or '-')}</code> — {st_g}")
            await context.bot.send_message(
                chat_id=order["chat_id"],
                text=f"🎁 <b>Gift Redeem Code — #{esc(order['order_code'])}</b>\n\n<blockquote>" + "\n".join(lines_g) + "</blockquote>",
                parse_mode=ParseMode.HTML,
            )
            return
        qr_items = await db.get_order_qr_items(order["id"])
        if not qr_items:
            await query.answer(t("qr_unavailable", lang), show_alert=True)
            return
        ok_res, res_cnt = await db.increment_order_resend(order["id"], user.id, max_resends=5)
        if not ok_res:
            await query.answer(
                "⚠️ Umefika kikomo cha kutuma tena (mara 5) kwa oda hii. Wasiliana na msaada."
                if lang == "sw"
                else "⚠️ Resend limit reached (5/5) for this order. Please contact support.",
                show_alert=True,
            )
            return
        await query.answer(f"{t('sending_qr', lang)} ({res_cnt}/5)")
        try:
            ptype, dnote = await db.get_product_delivery_info(order["product_id"])
            total = len(qr_items)
            for idx, it in enumerate(qr_items, start=1):
                part = f"{idx}/{total}" if total > 1 else ""
                uid = await send_qr_delivery(
                    context.bot, order["chat_id"], order, it, lang, tz_name=settings.display_timezone, part_label=part,
                    product_type=ptype, delivery_note=dnote,
                )
                if uid:
                    await db.record_sent_qr(uid, int(it["id"]))
                if total > 1 and idx < total:
                    await asyncio.sleep(0.35)
        except Exception:
            logger.exception("Resend failed for order %s", order_id)
            await context.bot.send_message(chat_id=order["chat_id"], text=t("generic_error", lang))
        return

    # ---- Promo Code / Coupon (2.5) ----
    if data.startswith("p:cp:"):
        product_id = _arg_int(data, 2)
        if product_id is None:
            await query.answer()
            return
        p_cp_chk = await db.get_product(product_id)
        if p_cp_chk and p_cp_chk.get("vendor_id") is not None:
            if not await db.vendor_has_active_coupons(int(p_cp_chk["vendor_id"])):
                await query.answer(
                    "ℹ️ Duka hili halina kuponi kwa sasa / Promo codes apply to main store products only."
                    if lang == "sw"
                    else "ℹ️ Promo codes apply to main store products only.",
                    show_alert=True,
                )
                return
        await query.answer()
        for _st_k in ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state"):
            context.user_data.pop(_st_k, None)
        set_await(context, "coupon", product_id=product_id)
        await _safe_edit(query, t("ask_coupon", lang), cancel_await_kb(lang))
        return

    if data.startswith("p:cpclr:"):
        product_id = _arg_int(data, 2)
        context.user_data.pop("active_coupon", None)
        await query.answer("✅ Removed")
        product = await db.get_product(product_id) if product_id else None
        if product and product["is_active"] and int(product["stock_count"]) > 0:
            qty = int((context.user_data.get("order_qty") or {}).get(product_id, 1))
            vip_pct = await db.get_user_reseller_discount(user.id)
            is_g_clr = bool((context.user_data.get("gift_mode") or {}).get(product_id, False))
            text, kb = await render_product_view(
                db, settings, product, lang, coupon_code=None, qty=qty, reseller_pct=vip_pct, user_id=user.id, is_gift=is_g_clr
            )
            await _safe_edit(query, text, kb)
        return

    # ---- My Wallet Page (3.1) ----
    if data == "m:wal":
        await query.answer()
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        stats = await db.get_referral_stats(user.id)
        bal = await db.get_wallet_balance_usdt(user.id)
        txs = await db.get_wallet_transactions(user.id, limit=10)
        tzs_est = ""
        if any(m in settings.enabled_payment_methods() for m in ("SELCOM_LIPA", "DALIPAY")) and bal > 0:
            rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
            tzs_val = compute_tzs_amount(bal, rate, None)
            tzs_est = f" (~{fmt_tzs(tzs_val)} TZS)"
        try:
            tz = ZoneInfo(settings.display_timezone)
        except Exception:
            tz = timezone.utc
        if not txs:
            history = t("wallet_no_tx", lang)
        else:
            lines_h = []
            for tx in txs:
                amt = tx["amount_usdt"]
                sign = "+" if amt >= 0 else ""
                icon = "🟢" if amt >= 0 else "🔴"
                dt_s = datetime.fromtimestamp(int(tx["created_at"]), tz=tz).strftime("%d/%m %H:%M")
                ref = f" — {esc(tx['reference'])}" if tx.get("reference") else ""
                lines_h.append(f"{icon} <b>{sign}{amt:.2f} USDT</b> · {esc(tx['tx_type'])}{ref} <i>({dt_s})</i>")
            history = "\n".join(lines_h)
        text = t(
            "wallet_page",
            lang,
            balance=f"{bal:.2f}",
            tzs_est=tzs_est,
            earned=f"{stats['earned_usdt']:.2f}",
            support=esc(settings.support_contact),
            uid=user.id,
            history=history,
        )
        await _safe_edit(query, text, wallet_kb(lang))
        return

    # ---- Referral Page (2.4) ----
    if data == "m:ref":
        await query.answer()
        stats = await db.get_referral_stats(user.id)
        uname = context.bot.username or (await context.bot.get_me()).username
        link = f"https://t.me/{uname}?start=ref_{user.id}"
        text = t(
            "referral_page",
            lang,
            pct=stats["commission_pct"],
            count=stats["invited_count"],
            earned=f"{stats['earned_usdt']:.2f}",
            wallet=f"{stats['wallet_usdt']:.2f}",
            link=esc(link),
        )
        if hasattr(db, "get_referral_milestone_progress"):
            ms_p = await db.get_referral_milestone_progress(user.id)
            nxt = ms_p.get("next_milestone")
            ms_lines = [
                f"{'✅' if m['claimed'] else '🎯'} {m['count']} {'wanunuzi' if lang == 'sw' else 'buyers'} → <b>+${m['bonus_usdt']:.2f}</b>"
                for m in ms_p.get("milestones") or []
            ]
            if ms_lines:
                hdr_ms = "🏆 <b>Malengo ya Bonus (Milestones):</b>" if lang == "sw" else "🏆 <b>Bonus Milestones:</b>"
                prog_s = (
                    f"\n<i>Maendeleo: {ms_p['paid_buyers']}/{nxt['count']} wanunuzi</i>"
                    if nxt and lang == "sw"
                    else f"\n<i>Progress: {ms_p['paid_buyers']}/{nxt['count']} paid buyers</i>"
                    if nxt
                    else ""
                )
                text += f"\n\n{hdr_ms}\n<blockquote>" + "\n".join(ms_lines) + prog_s + "</blockquote>"
        if hasattr(db, "get_monthly_referral_leaderboard"):
            lb = await db.get_monthly_referral_leaderboard(limit=5)
            if lb:
                medals = {1: "🥇", 2: "🥈", 3: "🥉"}
                lb_lines = [
                    f"{medals.get(r['rank'], str(r['rank']) + '.')} {esc(r['label'])} — <b>{r['buyers']}</b>"
                    for r in lb
                ]
                lb_hdr = "📈 <b>Top 5 Referrers (Mwezi Huu):</b>" if lang == "sw" else "📈 <b>Top 5 Referrers (This Month):</b>"
                text += f"\n\n{lb_hdr}\n<blockquote>" + "\n".join(lb_lines) + "</blockquote>"
        await _safe_edit(query, text, referral_kb(link, lang))
        return

    # ---- Support & Self-Service FAQ ----
    if data == "m:help":
        await query.answer()
        await _safe_edit(
            query,
            _format_support_screen_text(t("support_text", lang, support=esc(settings.support_contact)), lang),
            support_menu_kb(lang),
        )
        return

    if data.startswith("m:faq:"):
        fkey = data.split(":", 2)[2]
        sw_f = lang == "sw"
        from app.button_style import InlineKeyboardButton as _FB, InlineKeyboardMarkup as _FM, make_button as _fmb
        from app.handlers.support import SUPPORT_QUICK_REPLIES

        if fkey == "pay":
            title_f = "💳 Jinsi ya Kulipa" if sw_f else "💳 How to Pay"
            body_f = (
                "1️⃣ <b>Lipa Namba (Selcom — TZ Pekee):</b> Chagua mtandao wako (M-Pesa/Mixx/Airtel/Halopesa), lipa kiasi kamili cha TZS, kisha bonyeza <b>Tuma SMS ya Selcom</b> na upaste SMS kutoka <b>Selcom</b> pekee.\n\n"
                "2️⃣ <b>Binance Pay (Bila Makato):</b> Tuma USDT ukiweka <b>Order Code</b> kwenye sehemu ya <b>Note</b> — bidhaa inafika kiotomatiki!\n\n"
                "3️⃣ <b>USDT BEP20 (BSC):</b> Tuma kiasi kamili kwenda anwani iliyoonyeshwa kisha bonyeza <b>Wasilisha TxID</b>.\n\n"
                "4️⃣ <b>Bot Wallet:</b> Lipa kwa bonyezo 1 papo hapo bila kusubiri."
                if sw_f
                else "1️⃣ <b>Lipa Namba (Selcom — TZ Only):</b> Pick your mobile network, pay the exact TZS amount, tap <b>Send Selcom SMS</b>, and paste ONLY the SMS from <b>Selcom</b>.\n\n"
                "2️⃣ <b>Binance Pay (0 Fee):</b> Send USDT with your <b>Order Code</b> in the <b>Note</b> field for instant delivery!\n\n"
                "3️⃣ <b>USDT BEP20 (BSC):</b> Send the exact USDT amount to the shown address, then tap <b>Submit TxID</b>.\n\n"
                "4️⃣ <b>Bot Wallet:</b> 1-Click instant checkout with zero waiting."
            )
        elif fkey in SUPPORT_QUICK_REPLIES:
            lbl_f, sw_txt, en_txt = SUPPORT_QUICK_REPLIES[fkey]
            title_f = lbl_f
            body_f = esc(sw_txt if sw_f else en_txt)
        else:
            await query.answer()
            return
        await query.answer()
        faq_kb = _FM([
            [_fmb("✉️ Bado Nahitaji Msaada (Live Support)" if sw_f else "✉️ Still Need Help (Live Support)", "m:sup:new", "primary")],
            [
                _FB(text=("⬅️ Rudi Msaada" if sw_f else "⬅️ Back to Support"), callback_data="m:help"),
                _FB(text=t("btn_home", lang), callback_data="m:home"),
            ],
        ])
        await _safe_edit(query, f"❓ <b>{esc(title_f)}</b>\n\n<blockquote>{body_f}</blockquote>", faq_kb)
        return

    if data == "m:sup:new":
        await query.answer()
        set_await(context, "support_msg")
        await _safe_edit(query, t("support_ask_msg", lang), cancel_await_kb(lang))
        return

    if data == "m:sup:end":
        clear_await(context)
        await query.answer("✅")
        await _safe_edit(query, t("support_chat_ended", lang), back_home_kb(lang))
        return

    # ---- Unknown / outdated button: always answer the tap so the loading spinner never hangs ----
    await query.answer()




_ONLINE_WAIT_POLLS = 2
_ONLINE_WAIT_INTERVAL = 1.0


def _format_selcom_validation_error(err: str, info: dict, order_code: str, sw: bool) -> str:
    if err == "not_selcom":
        return (
            "⚠️ <b>Hii si SMS ya Selcom.</b>\n\n"
            "<blockquote>SMS sahihi lazima ianze na <code>Selcom Pay</code>. "
            "Ukishalipa unapokea SMS 2 — moja ya mtandao wako (M-Pesa/Mixx/Airtel/Halopesa) "
            "na nyingine kutoka <b>Selcom</b>.\n\n"
            "Nakili (copy) na upaste hapa <b>SMS iliyotoka Selcom PEKEE</b> (au bonyeza Ghairi).</blockquote>"
            if sw
            else "⚠️ <b>This is not a Selcom SMS.</b>\n\n"
            "<blockquote>The valid SMS must start with <code>Selcom Pay</code>. "
            "After paying you receive 2 SMS — one from your mobile network and another from <b>Selcom</b>.\n\n"
            "Copy and paste <b>ONLY the SMS from Selcom</b> below (or tap Cancel).</blockquote>"
        )
    if err == "incomplete_format":
        missing = ", ".join(info.get("missing") or [])
        return (
            f"⚠️ <b>SMS ya Selcom haijakamilika au imekatwa.</b>\n\n"
            f"<blockquote>Taarifa zinazokosekana: <code>{esc(missing)}</code>.\n\n"
            "Tafadhali nakili (copy) <b>SMS yote nzima</b> kutoka Selcom kuanzia "
            "<code>Selcom Pay</code>, Merchant#, TZS, TransID, Ref, Channel, Payer hadi Tarehe na Muda wa mwisho.</blockquote>"
            if sw
            else f"⚠️ <b>Incomplete Selcom SMS format.</b>\n\n"
            f"<blockquote>Missing fields: <code>{esc(missing)}</code>.\n\n"
            "Please copy and paste the <b>ENTIRE SMS</b> from Selcom starting from "
            "<code>Selcom Pay</code> all the way down to the date &amp; time.</blockquote>"
        )
    if err == "bank_not_allowed":
        return (
            "🚫 <b>Malipo ya Benki hayaruhusiwi kwa uthibitisho wa kiotomatiki.</b>\n\n"
            "<blockquote>Mfumo huu unakubali <b>Mobile Money pekee</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). "
            "Kama tayari umelipa kupitia Benki, tafadhali wasiliana na msaada.</blockquote>"
            if sw
            else "🚫 <b>Bank payments are not supported for automatic verification.</b>\n\n"
            "<blockquote>This store accepts <b>Mobile Money only</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). "
            "If you already paid via Bank, please contact support.</blockquote>"
        )
    if err == "wrong_merchant":
        return (
            f"⚠️ <b>Lipa Namba kwenye SMS si sahihi.</b>\n\n"
            f"<blockquote>SMS uliyotuma inaonyesha Merchant# <code>{esc(info.get('got', ''))}</code>, "
            f"badala ya Lipa Namba yetu <code>{esc(info.get('expected', ''))}</code>.\n"
            "Tafadhali paste SMS ya malipo uliyotuma kwetu pekee.</blockquote>"
            if sw
            else f"⚠️ <b>Wrong Lipa Namba in SMS.</b>\n\n"
            f"<blockquote>Your SMS shows Merchant# <code>{esc(info.get('got', ''))}</code> "
            f"instead of our Lipa Namba <code>{esc(info.get('expected', ''))}</code>.\n"
            "Please paste the payment SMS sent to our Lipa Namba only.</blockquote>"
        )
    if err == "wrong_amount":
        return (
            f"⚠️ <b>Kiasi kwenye SMS hakilingani na oda #{esc(order_code)}.</b>\n\n"
            f"<blockquote>Kwenye SMS: <code>{fmt_tzs(info.get('got'))}</code> TZS\n"
            f"Kinachotakiwa: <code>{fmt_tzs(info.get('expected'))}</code> TZS\n\n"
            "Tafadhali paste SMS sahihi ya oda hii (au bonyeza Ghairi).</blockquote>"
            if sw
            else f"⚠️ <b>Amount in SMS does not match order #{esc(order_code)}.</b>\n\n"
            f"<blockquote>In SMS: <code>{fmt_tzs(info.get('got'))}</code> TZS\n"
            f"Expected: <code>{fmt_tzs(info.get('expected'))}</code> TZS\n\n"
            "Please paste the correct Selcom SMS for this order (or tap Cancel).</blockquote>"
        )
    return "⚠️ Invalid Selcom SMS."


async def process_payment_sms_proof(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    """Handle a customer-pasted Selcom Pay SMS with strict format & MacroDroid online anti-fraud."""
    import asyncio
    from app.sms_webhook import (
        _notify_operators,
        get_macro_online_status,
        try_match_order_with_customer_sms,
        validate_customer_selcom_sms,
    )
    from app.selcom import send_proof_to_admin

    db, settings, verifier = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return

    raw_sms = (msg.text or "").strip()
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    sw = lang == "sw"
    order_id = int(state["order_id"])

    async def say_raw(text: str, kb=None) -> None:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    order = await db.get_order(order_id)
    if not order or int(order["user_id"]) != user.id or order["payment_method"] != SELCOM:
        clear_await(context)
        await say_raw(t("proof_closed", lang))
        return
    grace_ok_sms = (
        order["status"] == "EXPIRED"
        and settings.late_payment_grace_minutes > 0
        and int(time.time()) <= int(order.get("expires_at") or 0) + settings.late_payment_grace_minutes * 60
    )
    if order["status"] != "PENDING" and not grace_ok_sms:
        clear_await(context)
        await say_raw(t("proof_closed", lang))
        return

    exp_tzs = int(order.get("expected_amount_tzs") or 0)
    parsed, err, info = validate_customer_selcom_sms(
        raw_sms,
        expected_merchant=settings.selcom_lipa_number,
        expected_amount_tzs=exp_tzs,
    )
    if err or not parsed:
        await say_raw(
            _format_selcom_validation_error(err or "not_selcom", info, order["order_code"], sw),
            kb=cancel_await_kb(lang),
        )
        return

    if await db.is_selcom_trans_id_used(parsed["trans_id"], exclude_order_id=order_id):
        clear_await(context)
        await say_raw(t("proof_duplicate", lang, support=esc(settings.support_contact)))
        return

    # 1. Try instant match against already-received merchant Selcom receipts
    matched = await try_match_order_with_customer_sms(
        context.bot, db, settings, verifier, order, raw_sms
    )
    if matched:
        clear_await(context)
        context.user_data.pop(f"sms_fail_{order_id}", None)
        return

    # 2. Check if MacroDroid on merchant phone is LIVE/ONLINE
    macro = await get_macro_online_status(db)
    auto_on = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
    try:
        auto_max_tzs = int((await db.get_setting("selcom_auto_max_tzs", "0")) or "0")
    except ValueError:
        auto_max_tzs = 0
    over_auto_cap = auto_max_tzs > 0 and exp_tzs > auto_max_tzs
    if macro.get("is_online") and auto_on and not over_auto_cap:
        # Save SMS on PENDING/grace-EXPIRED order (does NOT spam admin; auto-delivers if Selcom arrives seconds later)
        await db.save_pending_order_customer_sms(
            order_id, user.id, raw_sms, grace_minutes=settings.late_payment_grace_minutes
        )
        wait_txt = (
            "⏳ <b>Inahakiki malipo yako kwenye mfumo...</b>"
            if sw
            else "⏳ <b>Checking your payment in our system...</b>"
        )
        await say_raw(wait_txt)
        for _ in range(_ONLINE_WAIT_POLLS):
            if _ONLINE_WAIT_INTERVAL > 0:
                await asyncio.sleep(_ONLINE_WAIT_INTERVAL)
            fresh = await db.get_order(order_id)
            if not fresh or fresh["status"] in ("PAID", "PAID_NO_STOCK"):
                clear_await(context)
                context.user_data.pop(f"sms_fail_{order_id}", None)
                return
            matched = await try_match_order_with_customer_sms(
                context.bot, db, settings, verifier, fresh, raw_sms
            )
            if matched:
                clear_await(context)
                context.user_data.pop(f"sms_fail_{order_id}", None)
                return

        fail_key = f"sms_fail_{order_id}"
        fails = int(context.user_data.get(fail_key) or 0) + 1
        context.user_data[fail_key] = fails
        clear_await(context)

        if fails >= 3:
            blk_txt = (
                f"🚫 <b>Malipo hayajathibitishwa — oda #{esc(order['order_code'])}</b>\n\n"
                f"<blockquote>TransID <code>{esc(parsed['trans_id'])}</code> haijapokelewa kwenye mfumo wetu "
                "baada ya majaribio 3. Kama kweli umelipa, wasiliana na msaada "
                f"({esc(settings.support_contact)}).</blockquote>"
                if sw
                else f"🚫 <b>Payment not found — order #{esc(order['order_code'])}</b>\n\n"
                f"<blockquote>TransID <code>{esc(parsed['trans_id'])}</code> was not received by our system "
                "after 3 attempts. If you genuinely paid, please contact support "
                f"({esc(settings.support_contact)}).</blockquote>"
            )
            await say_raw(blk_txt)
            fraud_alert = (
                f"🚨 <b>Suspected Fake Selcom SMS (Blocked)</b>\n\n"
                f"<blockquote>👤 <b>User:</b> <code>{user.id}</code> (@{esc(user.username or '-')})\n"
                f"🧾 <b>Order:</b> #{esc(order['order_code'])}\n"
                f"💰 <b>Claimed:</b> <code>{fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
                f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
                f"🔁 <b>Attempts:</b> {fails} (MacroDroid is 🟢 ONLINE, no matching SMS received)</blockquote>"
            )
            await _notify_operators(context.bot, settings, fraud_alert)
        else:
            not_yet_txt = (
                f"⏳ <b>Malipo yenye TransID <code>{esc(parsed['trans_id'])}</code> bado hayajafika kwenye mfumo.</b>\n\n"
                "<blockquote>• Kama ndio kwanza umelipa, subiri sekunde 30 — malipo yakiingia oda yako itatumwa "
                "<b>moja kwa moja</b> (au bonyeza <b>Tuma SMS ya Selcom</b> ujaribu tena).\n"
                "• Hakikisha umelipa kikamilifu kwenda Lipa Namba sahihi kabla ya kutuma SMS.</blockquote>"
                if sw
                else f"⏳ <b>Payment with TransID <code>{esc(parsed['trans_id'])}</code> has not arrived in our system yet.</b>\n\n"
                "<blockquote>• If you just paid, wait 30 seconds — once Selcom delivers it your order will arrive "
                "<b>automatically</b> (or tap <b>Send Selcom SMS</b> to retry).\n"
                "• Make sure you completed payment to the exact Lipa Namba above.</blockquote>"
            )
            await say_raw(not_yet_txt)
        return

    # 3. Fallback when MacroDroid is OFFLINE or Heartbeat not configured -> Admin manual review
    outcome = await db.save_order_customer_sms(
        order_id,
        user.id,
        raw_sms,
        max_awaiting=settings.max_awaiting_approval,
        grace_minutes=settings.late_payment_grace_minutes,
    )
    clear_await(context)
    if outcome == "closed":
        await say_raw(t("proof_closed", lang))
        return
    if outcome == "limit":
        await say_raw(t("proof_limit", lang, max=settings.max_awaiting_approval))
        return
    if outcome == "duplicate":
        await say_raw(t("proof_duplicate", lang, support=esc(settings.support_contact)))
        return

    order = await db.get_order(order_id) or order
    await say_raw(t("proof_received", lang, order_code=esc(order["order_code"])))
    mid_sms = order.get("payment_message_id")
    if mid_sms and hasattr(context.bot, "edit_message_reply_markup"):
        try:
            await context.bot.edit_message_reply_markup(chat_id=order["chat_id"], message_id=int(mid_sms), reply_markup=None)
        except TelegramError:
            pass
    warn = ""
    if macro.get("configured") and not macro.get("is_online"):
        mins = max(1, int(macro.get("age_sec") or 0) // 60)
        warn = f"⚠️ MacroDroid OFFLINE (dak {mins} zilizopita) — Hakiki kwa mkono"
    for op_id in settings.operator_ids:
        await send_proof_to_admin(context.bot, db, order, op_id, with_buttons=True, warning_line=warn)

async def process_payment_proof(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    """The customer sent a PHOTO or image DOCUMENT while the bot waited for a Selcom payment screenshot."""
    db, settings, verifier = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    is_doc = False
    if msg.photo:
        media = msg.photo[-1]
    elif msg.document and (msg.document.mime_type or "").lower().startswith("image/"):
        media = msg.document
        is_doc = True
    else:
        return

    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    order_id = int(state["order_id"])
    file_id = media.file_id
    unique_id = getattr(media, "file_unique_id", "") or ""

    async def say(key: str, **kw) -> None:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=t(key, lang, **kw),
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    outcome = await db.submit_payment_proof(
        order_id,
        user.id,
        file_id,
        settings.max_awaiting_approval,
        unique_id=unique_id,
        is_doc=is_doc,
        grace_minutes=settings.late_payment_grace_minutes,
    )
    clear_await(context)
    if outcome == "closed":
        await say("proof_closed")
        return
    if outcome == "limit":
        await say("proof_limit", max=settings.max_awaiting_approval)
        return
    if outcome == "duplicate":
        prev = await db.find_proof_reuse(unique_id, exclude_order_id=order_id)
        cur_ord = await db.get_order(order_id)
        await say("proof_duplicate", support=esc(settings.support_contact))
        prev_code = esc(prev["order_code"]) if prev else "unknown"
        prev_status = esc(prev["status"]) if prev else "used"
        cur_code = esc(cur_ord["order_code"]) if cur_ord else str(order_id)
        await verifier.alert_admins(
            context.bot,
            "🚨 <b>ONYO: Screenshot ya Selcom Iliyorudiwa!</b>\n"
            f"Picha hii ilishawahi kutumwa kwenye Oda <code>#{prev_code}</code> ({prev_status}).\n"
            f"Mteja: {esc(user.full_name)} [<code>{user.id}</code>] amejaribu kuituma tena kwenye "
            f"Oda <code>#{cur_code}</code> (imezuiwa moja kwa moja).",
        )
        return

    order = await db.get_order(order_id)
    if not order:
        return
    await say("proof_received", order_code=esc(order["order_code"]))
    mid = order.get("payment_message_id")
    if mid:
        try:
            await context.bot.edit_message_reply_markup(chat_id=order["chat_id"], message_id=int(mid), reply_markup=None)
        except TelegramError:
            pass
    prev_rej = await db.find_proof_reuse(unique_id, exclude_order_id=order_id, include_rejected=True)
    warn_parts: list[str] = []
    if prev_rej:
        warn_parts.append(
            f"⚠️ <b>ONYO:</b> Picha hii ilishawahi kutumwa kwenye Oda <code>#{esc(prev_rej['order_code'])}</code> "
            f"(hali: {esc(prev_rej['status'])})!"
        )
    # H2: Perceptual dHash catches re-uploaded / re-screenshotted identical receipts with a new file_unique_id
    try:
        _fsize = getattr(media, "file_size", None)
        if isinstance(_fsize, int) and 0 < _fsize <= 5_000_000:
            tg_f = await media.get_file()
            raw_img = bytes(await tg_f.download_as_bytearray())
            from app.qr_utils import compute_safe_dhash
            dhash = await asyncio.to_thread(compute_safe_dhash, raw_img)
            prev_vis = await db.check_and_record_proof_dhash(dhash, order_id, order["order_code"])
            if prev_vis and (not prev_rej or prev_vis["order_code"] != prev_rej["order_code"]):
                warn_parts.append(
                    f"🚨 <b>ONYO (Picha Inafanana!):</b> Screenshot inayofanana kabisa ilishatumwa kwenye Oda "
                    f"<code>#{esc(prev_vis['order_code'])}</code> (hali: {esc(prev_vis['status'])}, user <code>{prev_vis['user_id']}</code>)!"
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("dHash check skipped for order %s: %s", order_id, exc)
    warn = "\n".join(warn_parts)
    sent = await notify_admins_proof(context.bot, db, settings, order, warning_line=warn)
    if sent == 0:
        logger.error("Payment proof of order %s reached NO admin", order["order_code"])
