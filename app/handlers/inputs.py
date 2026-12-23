"""One entry point for free text / photos / documents sent to the bot.

Admin flows (uploads, edits) keep priority; otherwise the text answers whatever the bot asked the
customer for (Binance ID, TxID, Binance Pay Order ID, redeem code)."""
from __future__ import annotations

import logging

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.guards import on_cooldown, send_with_retry
from app.handlers.admin import admin_input_handler
from app.handlers.customer import create_and_show_order, is_store_locked, render_product_view
from app.handlers.redeem_customer import process_redeem
from app.handlers.states import clear_await, get_await
from app.keyboards import cancel_await_kb
from app.locales import esc, t
from app.menu import LOCKED_TEXT
from app.txid import extract_pay_order_id, extract_txid, pay_key
from app.verifier import PaymentVerifier

logger = logging.getLogger(__name__)
# flags set by the verifier that mean "the customer was already told what is wrong"
_PROBLEM_PREFIXES = ("UNDERPAID", "OVERPAID", "MISMATCH", "OLD_TX", "WRONG_ADDR", "STATUS", "USED", "ABANDONED")


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


async def input_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != "private":
        return
    _db, settings, _ = _deps(context)
    is_owner = settings.is_owner(user.id)
    is_admin = settings.is_operator(user.id)

    if is_owner and context.user_data.get("tfa_await"):
        from app.handlers.totp_admin import handle_tfa_input
        await handle_tfa_input(update, context)
        return

    if is_admin and context.user_data.get("support_reply_uid"):
        from app.handlers.support import send_admin_dm_reply
        await send_admin_dm_reply(update, context)
        return

    if is_owner and context.user_data.get("staff_await"):
        from app.handlers.staff import handle_staff_input
        await handle_staff_input(update, context)
        return

    if is_owner and isinstance(context.user_data.get("broadcast_state"), dict) and context.user_data["broadcast_state"].get("step") == "compose":
        from app.handlers.broadcast import handle_broadcast_input
        await handle_broadcast_input(update, context)
        return

    if is_owner and isinstance(context.user_data.get("channel_state"), dict):
        from app.channel_board import handle_channel_input
        await handle_channel_input(update, context)
        return

    if is_owner and context.user_data.get("ban_await"):
        from app.handlers.ban import handle_ban_input
        await handle_ban_input(update, context)
        return

    if is_admin and isinstance(context.user_data.get("admin_state"), dict):
        await admin_input_handler(update, context)
        return

    state = get_await(context)

    if state and state.get("type") == "support_msg":
        from app.handlers.support import send_customer_support_message
        await send_customer_support_message(update, context)
        return

    if state and str(state.get("type") or "").startswith("vnd_"):
        from app.handlers.vendor import handle_vendor_input
        await handle_vendor_input(update, context, state)
        return

    if state and state.get("type") == "order_chat":
        from app.handlers.order_chat import handle_order_chat_input
        await handle_order_chat_input(update, context, state)
        return

    # Selcom payment screenshot: a customer waiting to send one gets the PHOTO here, before the admin
    # fallback below (which would treat it as a "find this QR" lookup). Admin uploads/edits that are in
    # progress (admin_state) were already served above, so stock uploads keep working.
    if getattr(msg, "contact", None):
        from app.handlers.customer import process_contact_verification
        await process_contact_verification(update, context, state)
        return

    if state and state.get("type") == "verify_phone":
        from app.country_lock import is_cancel_contact_text, verify_contact_kb
        from app.handlers.states import clear_await
        from app.menu import reply_menu_kb
        record = await _db.upsert_user(user.id, user.username, user.full_name)
        lang = record["lang"]
        if is_cancel_contact_text(msg.text):
            clear_await(context)
            cancel_txt = (
                "🌍 <b>Hakuna shida!</b>\n\n"
                "<blockquote>Unaweza kuendelea kufurahia huduma na vifurushi vyetu vya <b>Global</b> "
                "vinavyopatikana katika nchi zote bila kikwazo chochote.\n\n"
                "Bonyeza <b>🛒 Nunua Sasa</b> hapa chini kuangalia vifurushi vilivyopo.</blockquote>"
                if lang == "sw" else
                "🌍 <b>No problem!</b>\n\n"
                "<blockquote>You can continue enjoying our <b>Global</b> plans and services "
                "available in all countries with no restrictions.\n\n"
                "Tap <b>🛒 Buy Now</b> below to explore available plans.</blockquote>"
            )
            await send_with_retry(
                context.bot.send_message, chat_id=chat.id, text=cancel_txt,
                parse_mode=ParseMode.HTML, reply_markup=reply_menu_kb(lang, is_admin=is_admin),
            )
            return
        await send_with_retry(
            context.bot.send_message, chat_id=chat.id,
            text="👇 Bonyeza <b>✅ Done</b> kuendelea au <b>❌ Ghairi</b>." if lang == "sw" else "👇 Tap <b>✅ Done</b> to continue or <b>❌ Cancel</b>.",
            parse_mode=ParseMode.HTML, reply_markup=verify_contact_kb(lang),
        )
        return

    if state and state.get("type") == "dalipay_phone":
        if msg.text and msg.text.strip():
            from app.handlers.customer import process_dalipay_phone_input
            await process_dalipay_phone_input(update, context, state)
            return

    if state and state.get("type") == "dalipay_topup_phone":
        if msg.text and msg.text.strip():
            from app.handlers.topup import process_dalipay_topup_phone_input
            await process_dalipay_topup_phone_input(update, context, state)
            return

    if state and state.get("type") == "topup_proof":
        if msg.text and msg.text.strip():
            from app.handlers.topup import process_topup_sms_proof
            await process_topup_sms_proof(update, context, state)
        else:
            record = await _db.upsert_user(user.id, user.username, user.full_name)
            await send_with_retry(
                context.bot.send_message,
                chat_id=chat.id,
                text=t("proof_need_photo", record["lang"]),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(record["lang"]),
            )
        return

    if state and state.get("type") == "payment_proof":
        if msg.text and msg.text.strip():
            from app.handlers.customer import process_payment_sms_proof
            await process_payment_sms_proof(update, context, state)
        else:
            record = await _db.upsert_user(user.id, user.username, user.full_name)
            await send_with_retry(
                context.bot.send_message,
                chat_id=chat.id,
                text=t("proof_need_photo", record["lang"]),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(record["lang"]),
            )
        return

    if state and msg.text:
        await handle_customer_input(update, context, state)
        return
    if state:
        rec_s = await _db.upsert_user(user.id, user.username, user.full_name)
        lg_s = rec_s["lang"]
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=("⚠️ Tafadhali tuma maandishi (au bonyeza Ghairi)." if lg_s == "sw" else "⚠️ Please send text (or tap Cancel)."),
            reply_markup=cancel_await_kb(lg_s),
        )
        return

    if is_admin:
        await admin_input_handler(update, context)


async def handle_customer_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    db, settings, verifier = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    raw = (msg.text or "").strip()
    kind = state.get("type")

    if kind == "redeem":
        await process_redeem(update, context, raw)
        return

    if kind in ("topup_amount", "topup_txid", "topup_pay_order_id"):
        from app.handlers.topup import handle_topup_text_input
        await handle_topup_text_input(update, context, state)
        return

    if kind == "reseller_qty":
        from app.handlers.reseller import handle_reseller_qty_input
        await handle_reseller_qty_input(update, context, state)
        return

    if kind == "shop_search":
        rec_q = await db.upsert_user(user.id, user.username, user.full_name)
        lg_q = rec_q["lang"]
        if on_cooldown(context, "shop_search", 2):
            await send_with_retry(
                context.bot.send_message, chat_id=chat.id,
                text=("⏳ Subiri sekunde chache..." if lg_q == "sw" else "⏳ Please wait a couple seconds..."),
            )
            return
        clear_await(context)
        if not settings.is_operator(user.id) and await is_store_locked(db):
            await send_with_retry(context.bot.send_message, chat_id=chat.id, text=LOCKED_TEXT.get(lg_q, LOCKED_TEXT["en"]), parse_mode=ParseMode.HTML)
            return
        from app.guards import replace_ui_msg
        from app.keyboards import products_kb
        found = await db.search_public_products(raw, limit=20)
        if not found:
            no_txt = (
                f"🔍 Hakuna bidhaa iliyopatikana kwa <code>{esc(raw[:40])}</code>. Jaribu neno lingine."
                if lg_q == "sw"
                else f"🔍 No products found matching <code>{esc(raw[:40])}</code>. Try another keyword."
            )
            sent_ns = await send_with_retry(
                context.bot.send_message, chat_id=chat.id, text=no_txt, parse_mode=ParseMode.HTML,
                reply_markup=products_kb([], lg_q, has_categories=True),
            )
        else:
            hdr_s = (
                f"🔍 <b>Matokeo ya '{esc(raw[:40])}' ({len(found)})</b>"
                if lg_q == "sw"
                else f"🔍 <b>Search Results for '{esc(raw[:40])}' ({len(found)})</b>"
            )
            sent_ns = await send_with_retry(
                context.bot.send_message, chat_id=chat.id, text=hdr_s, parse_mode=ParseMode.HTML,
                reply_markup=products_kb(found, lg_q, await db.get_featured_product_id(), has_categories=True),
            )
        await replace_ui_msg(context.bot, context, chat.id, getattr(sent_ns, "message_id", None))
        return

    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    bot = context.bot

    async def say(text: str, **kw) -> None:
        await send_with_retry(
            bot.send_message,
            chat_id=chat.id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **kw,
        )

    # ---------------- Promo Code / Coupon (2.5) ----------------
    if kind == "coupon":
        import time as _cp_time
        if not settings.is_operator(user.id) and await is_store_locked(db):
            clear_await(context)
            await say(LOCKED_TEXT.get(lang, LOCKED_TEXT["en"]))
            return
        now_cp = _cp_time.monotonic()
        if now_cp < float(context.user_data.get("_cp_lock_until") or 0.0):
            clear_await(context)
            await say("🔒 Majaribio mengi ya kuponi yameshindwa. Jaribu tena baada ya dakika 5." if lang == "sw" else "🔒 Too many invalid promo attempts. Please try again in 5 minutes.")
            return
        if on_cooldown(context, "coupon_try", 3):
            await say("⏳ Subiri sekunde chache kabla ya kujaribu kuponi nyingine." if lang == "sw" else "⏳ Please wait a few seconds before trying another promo code.", reply_markup=cancel_await_kb(lang))
            return
        product_id = int(state["product_id"])
        product = await db.get_product(product_id)
        if not product or not product["is_active"] or int(product["stock_count"]) <= 0:
            clear_await(context)
            await say(t("out_of_stock_alert", lang))
            return
        vip_pct = await db.get_user_reseller_discount(user.id)
        qty = max(1, min(int((context.user_data.get("order_qty") or {}).get(product_id, 1)), int(product["stock_count"]), 10))
        from app.pricing import resolve_qty_pricing
        is_vc = product.get("vendor_id") is not None
        fl_c = 0 if is_vc else await db.get_active_flash_pct(int(product["id"]), product.get("category"))
        bt_c = [] if is_vc else await db.get_bundle_tiers()
        pr_c = resolve_qty_pricing(product["price_usdt"], qty, vip_pct=(0 if is_vc else vip_pct), bundle_tiers=bt_c, flash_pct=fl_c)
        subtotal_p = pr_c.subtotal_usdt
        cp_info, status = await db.validate_coupon(raw, subtotal_p, user_id=user.id, product_vendor_id=product.get("vendor_id"))
        if status == "country_verify_required":
            cp_row = await db.get_coupon_by_code(raw)
            if cp_row:
                from app.handlers.customer import prompt_coupon_country_verification
                await prompt_coupon_country_verification(context, chat.id, product_id, cp_row["code"], cp_row.get("allowed_country_prefixes") or "", lang)
                return
        if status == "country_blocked":
            msg_blk = (
                "🚫 Samahani, promo code hii haipatikani katika nchi yako."
                if lang == "sw" else
                "🚫 Sorry, this promo code is not available in your country."
            )
            await say(msg_blk, reply_markup=cancel_await_kb(lang))
            return
        if status == "already_used":
            msg_used = (
                "⚠️ Tayari umeshatumia promo code hii awali (mara 1 kwa kila mteja)."
                if lang == "sw"
                else "⚠️ You have already used this promo code (1 use per customer)."
            )
            await say(msg_used, reply_markup=cancel_await_kb(lang))
            return
        if status != "ok" or not cp_info:
            fails_cp = [ts for ts in context.user_data.get("_cp_fails", []) if now_cp - ts < 300]
            fails_cp.append(now_cp)
            context.user_data["_cp_fails"] = fails_cp
            if len(fails_cp) >= 5:
                context.user_data["_cp_lock_until"] = now_cp + 300
                context.user_data["_cp_fails"] = []
                clear_await(context)
                await say("🔒 Majaribio mengi ya kuponi yameshindwa. Jaribu tena baada ya dakika 5." if lang == "sw" else "🔒 Too many invalid promo attempts. Please try again in 5 minutes.")
                return
            key = {"expired": "coupon_expired", "exhausted": "coupon_exhausted"}.get(status, "coupon_invalid")
            await say(t(key, lang), reply_markup=cancel_await_kb(lang))
            return
        context.user_data.pop("_cp_fails", None)
        clear_await(context)
        context.user_data["active_coupon"] = cp_info["code"]
        banner = t("coupon_applied_banner", lang, code=esc(cp_info["code"]), discount=esc(cp_info["discount_usdt"]))
        is_g_cp = bool((context.user_data.get("gift_mode") or {}).get(product_id, False))
        text, kb = await render_product_view(db, settings, product, lang, coupon_code=cp_info["code"], qty=qty, reseller_pct=vip_pct, user_id=user.id, is_gift=is_g_cp)
        await say(f"{banner}\n\n{text}", reply_markup=kb)
        return

    # ---------------- Legacy Binance ID state fallback (C1 hardened) ----------------
    if kind == "binance_id":
        clear_await(context)
        if not settings.is_operator(user.id) and await is_store_locked(db):
            await say(LOCKED_TEXT.get(lang, LOCKED_TEXT["en"]))
            return
        await create_and_show_order(
            context, user, chat.id, int(state["product_id"]), "BINANCE_PAY", lang, payer_id=None
        )
        return

    # ---------------- BEP20 TxID / Binance Pay Order ID ----------------
    if kind in ("txid", "pay_order_id"):
        order_id = int(state["order_id"])
        if kind == "txid":
            key = extract_txid(raw)
            if not key:
                await say(t("txid_invalid", lang), reply_markup=cancel_await_kb(lang))
                return
        else:
            oid = extract_pay_order_id(raw)
            if not oid:
                await say(t("pay_order_id_invalid", lang), reply_markup=cancel_await_kb(lang))
                return
            key = pay_key(oid)

        if on_cooldown(context, "tx_submit", 8):
            wait_msg = (
                "⏳ Subiri sekunde chache kabla ya kutuma TxID/Order ID nyingine."
                if lang == "sw"
                else "⏳ Please wait a few seconds before submitting another TxID/Order ID."
            )
            await say(wait_msg, reply_markup=cancel_await_kb(lang))
            return

        sub_hist: dict[int, list[str]] = context.user_data.setdefault("_tx_submits", {})
        if len(sub_hist) > 20:
            for old_k in list(sub_hist.keys())[:-20]:
                sub_hist.pop(old_k, None)
        tried = sub_hist.setdefault(order_id, [])
        if key not in tried and len(tried) >= 5:
            clear_await(context)
            lim_msg = (
                f"⚠️ Umefikia kikomo cha majaribio ya TxID kwa oda hii. Wasiliana na {esc(settings.support_contact)}."
                if lang == "sw"
                else f"⚠️ Maximum TxID submission attempts reached for this order. Contact {esc(settings.support_contact)}."
            )
            await say(lim_msg)
            return

        outcome = await db.submit_tx_to_order(
            order_id, user.id, key, grace_minutes=settings.late_payment_grace_minutes
        )
        if outcome == "closed":
            clear_await(context)
            await say(t("txid_closed", lang))
            return
        if outcome == "duplicate":
            clear_await(context)
            await say(t("txid_duplicate", lang, support=esc(settings.support_contact)))
            order = await db.get_order(order_id)
            await verifier.alert_admins(
                bot,
                "⚠️ <b>Duplicate TxID submission</b>\n"
                f"User <code>{user.id}</code> tried to use a TxID that is already attached to an order or "
                f"already used.\nOrder: <code>#{esc(order['order_code']) if order else order_id}</code>\n"
                f"TxID: <code>{esc(key)}</code>",
            )
            return

        if key not in tried:
            tried.append(key)

        clear_await(context)
        # Respect GLOBAL_SCAN_GAP_SECONDS and _scan_lock (prevents Binance API 429/418 flood)
        await verifier.refresh_for_customer(bot)
        order = await db.get_order(order_id)
        if not order or order["status"] in ("PAID", "PAID_NO_STOCK"):
            return  # the verifier already delivered / told the customer
        flag = order.get("submit_flag") or ""
        if flag.startswith(_PROBLEM_PREFIXES):
            return  # the verifier already explained the problem to the customer and the admin
        await say(t("txid_received" if kind == "txid" else "pay_order_id_received", lang))
        return
