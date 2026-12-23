"""Anonymous Buyer <-> Vendor Order Chat for MANUAL Marketplace Escrow orders (och:*)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.guards import on_cooldown, send_with_retry
from app.handlers.states import clear_await, set_await
from app.locales import esc
from app.product_types import _esc_capped

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"]


def _fmt_hm(ts: int, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%H:%M")


def _extract_media(msg) -> tuple[str, str, str | None]:
    if getattr(msg, "photo", None):
        return "PHOTO", (msg.caption or "").strip(), msg.photo[-1].file_id
    if getattr(msg, "document", None):
        return "DOCUMENT", (msg.caption or msg.document.file_name or "").strip(), msg.document.file_id
    if getattr(msg, "video", None):
        return "VIDEO", (msg.caption or "").strip(), msg.video.file_id
    if getattr(msg, "voice", None):
        return "VOICE", (msg.caption or "").strip(), msg.voice.file_id
    return "TEXT", (msg.text or "").strip(), None


def _chat_view_kb(ctx_info: dict, lang: str) -> InlineKeyboardMarkup:
    oid = ctx_info["order_id"]
    sw = lang == "sw"
    rows: list[list[InlineKeyboardButton]] = []
    if ctx_info["is_open"]:
        rows.append([
            make_button("✍️ Andika Ujumbe" if sw else "✍️ Send Message", f"och:write:{oid}", "primary"),
            InlineKeyboardButton(text="🔄 Refresh", callback_data=f"och:open:{oid}"),
        ])
    else:
        rows.append([InlineKeyboardButton(text="🔄 Refresh", callback_data=f"och:open:{oid}")])
    if ctx_info["role"] == "VENDOR":
        is_adm_m = bool(ctx_info.get("is_admin_manual"))
        if ctx_info["escrow_released"] == 0:
            dlv_cb = f"och:dlv:{oid}" if is_adm_m else f"v:dlv:{oid}"
            rows.append([make_button("📦 Tuma Bidhaa (Deliver)", dlv_cb, "success")])
        back_lbl, back_cb = ("⬅️ Admin Panel", "a:home") if is_adm_m else ("⬅️ Duka Langu", "v:home")
        rows.append([InlineKeyboardButton(text=back_lbl, callback_data=back_cb)])
    else:
        rows.append([InlineKeyboardButton(text=("⬅️ Oda Yangu" if sw else "⬅️ My Order"), callback_data=f"o:v:{oid}")])
    return InlineKeyboardMarkup(rows)


async def _render_order_chat(db: Database, settings: Settings, ctx_info: dict, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    msgs = await db.list_order_chat_messages(ctx_info["order_id"], limit=10)
    st_lbl = ("🟢 Wazi (Escrow Hai)" if sw else "🟢 Open (Escrow Active)") if ctx_info["is_open"] else ("🔒 Imefungwa" if sw else "🔒 Closed")
    peer_title = esc(ctx_info["shop_name"]) if ctx_info["role"] == "BUYER" else ("Mteja (Siri)" if sw else "Buyer (Anonymous)")
    hdr = (
        f"💬 <b>Order Chat — #{esc(ctx_info['order_code'])}</b>\n"
        f"<blockquote>📦 <b>{'Bidhaa' if sw else 'Item'}:</b> {esc(ctx_info['product_name'])}\n"
        f"👤 <b>{'Mshirika' if sw else 'Chat with'}:</b> {peer_title}\n"
        f"📌 <b>{'Hali' if sw else 'Status'}:</b> {st_lbl}</blockquote>"
    )
    if not msgs:
        body = (
            "<i>Hakuna ujumbe bado. Bonyeza ✍️ Andika Ujumbe kutuma maelezo kwa usalama bila kufichua contacts zako.</i>"
            if sw
            else "<i>No messages yet. Tap ✍️ Send Message to communicate safely without sharing personal contacts.</i>"
        )
    else:
        blocks: list[str] = []
        for m in msgs:
            hm = _fmt_hm(int(m["created_at"]), settings.display_timezone)
            mine = m["sender_role"] == ctx_info["role"]
            who = ("🧑‍💻 <b>Wewe</b>" if sw else "🧑‍💻 <b>You</b>") if mine else (f"🏪 <b>{esc(ctx_info['shop_name'])}</b>" if m["sender_role"] == "VENDOR" else ("👤 <b>Mteja</b>" if sw else "👤 <b>Buyer</b>"))
            mt = m.get("msg_type") or "TEXT"
            tag = f"[{mt}] " if mt != "TEXT" else ""
            txt_s = _esc_capped((m.get("text") or "").strip(), 400)
            blocks.append(f"{who} <i>({hm})</i>\n{tag}{txt_s}")
        body = "\n\n".join(blocks[-8:])
    return f"{hdr}\n\n{body}", _chat_view_kb(ctx_info, lang)


async def order_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    db, settings = _deps(context)
    lang = await db.get_user_lang(user.id)
    sw = lang == "sw"

    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 2 else ""
    try:
        oid = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        oid = 0
    if oid <= 0:
        await query.answer()
        return

    info = await db.get_order_chat_context(
        oid,
        user.id,
        is_admin=settings.is_operator(user.id),
        store_name=settings.store_name,
        admin_chat_ids=settings.operator_ids,
    )
    if not info:
        await query.answer("Chat ya oda hii haipatikani." if sw else "Order chat unavailable.", show_alert=True)
        return

    if action in ("open", "cancel"):
        clear_await(context)
        await query.answer()
        txt, kb = await _render_order_chat(db, settings, info, lang)
        try:
            await query.edit_message_text(
                txt, parse_mode=ParseMode.HTML, reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                await context.bot.send_message(chat_id=user.id, text=txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            await context.bot.send_message(chat_id=user.id, text=txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action == "write":
        if info["role"] == "VENDOR" and not info.get("is_admin_manual"):
            v_chk = await db.get_vendor_by_user(user.id)
            if not v_chk or v_chk.get("status") != "ACTIVE":
                await query.answer("🚫 Duka lako limesimamishwa / Shop suspended.", show_alert=True)
                return
        if not info["is_open"]:
            await query.answer(
                "🔒 Chat imefungwa kwa sababu Escrow imeshakamilika." if sw else "🔒 Chat is closed because Escrow is resolved.",
                show_alert=True,
            )
            return
        await query.answer()
        set_await(context, "order_chat", order_id=oid)
        prompt = (
            f"✍️ <b>Tuma Ujumbe — Oda #{esc(info['order_code'])}</b>\n\n"
            "<blockquote>Andika ujumbe au tuma picha/faili hapa chini. Bot itaufikisha kwa siri bila kuonyesha namba wala username yako.</blockquote>"
            if sw
            else f"✍️ <b>Send Message — Order #{esc(info['order_code'])}</b>\n\n"
            "<blockquote>Type your message or send a photo/file below. It is relayed anonymously without exposing your username or phone.</blockquote>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=("❌ Ghairi" if sw else "❌ Cancel"), callback_data=f"och:cancel:{oid}")]])
        try:
            await query.edit_message_text(prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            await context.bot.send_message(chat_id=user.id, text=prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action == "dlv":
        if not info.get("is_admin_manual") or info["role"] != "VENDOR":
            await query.answer("Admin only.", show_alert=True)
            return
        if info["escrow_released"] != 0:
            await query.answer("Oda hii tayari imekamilika.", show_alert=True)
            return
        await query.answer()
        set_await(context, "order_chat", order_id=oid, deliver=True)
        prompt = (
            f"🚚 <b>Tuma Bidhaa (Admin Manual) — Oda #{esc(info['order_code'])}</b>\n\n"
            f"<blockquote>📦 <b>Bidhaa:</b> {esc(info['product_name'])}\n"
            "Tuma ujumbe/maelezo, picha, au faili la bidhaa hapa chini sasa hivi. "
            "Bot itamfikishia mteja moja kwa moja na kuweka oda kama <b>Imekamilika (Delivered)</b>.</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="💬 Chat na Mteja", callback_data=f"och:open:{oid}")],
            [InlineKeyboardButton(text="❌ Ghairi", callback_data=f"och:cancel:{oid}")],
        ])
        try:
            await query.edit_message_text(prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            await context.bot.send_message(chat_id=user.id, text=prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    await query.answer()


async def handle_order_chat_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    db, settings = _deps(context)
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    oid = int(state.get("order_id") or 0)
    lang = await db.get_user_lang(user.id)
    sw = lang == "sw"

    if on_cooldown(context, "ochat", 2):
        await msg.reply_text("⏳ Subiri sekunde chache kabla ya kutuma ujumbe mwingine." if sw else "⏳ Please wait a couple seconds before sending another message.")
        return
    info = await db.get_order_chat_context(
        oid,
        user.id,
        is_admin=settings.is_operator(user.id),
        store_name=settings.store_name,
        admin_chat_ids=settings.operator_ids,
    )
    if not info or not info["is_open"]:
        clear_await(context)
        await msg.reply_text("🔒 Chat ya oda hii imefungwa." if sw else "🔒 This order chat is closed.")
        return
    if info["role"] == "VENDOR" and not info.get("is_admin_manual"):
        v_chk = await db.get_vendor_by_user(user.id)
        if not v_chk or v_chk.get("status") != "ACTIVE":
            clear_await(context)
            await msg.reply_text("🚫 Duka lako limesimamishwa." if sw else "🚫 Your shop is suspended.")
            return

    msg_type, body_text, file_id = _extract_media(msg)
    if not body_text and not file_id:
        await msg.reply_text("⚠️ Tuma maandishi, picha, au faili." if sw else "⚠️ Send text, a photo, or a file.")
        return
    clear_await(context)

    is_admin_deliver = bool(state.get("deliver")) and bool(info.get("is_admin_manual")) and info["role"] == "VENDOR"
    peer_lang = await db.get_user_lang(info["peer_user_id"])
    p_sw = peer_lang == "sw"
    safe_code = esc(str(info["order_code"] or "")[:32])
    safe_prod = esc(str(info["product_name"] or "")[:80])
    safe_shop = esc(str(info["shop_name"] or "")[:60])
    sender_lbl = (
        f"🏪 <b>{safe_shop}</b>"
        if info["role"] == "VENDOR"
        else ("👤 <b>Mteja</b>" if p_sw else "👤 <b>Buyer</b>")
    )
    if is_admin_deliver:
        relay_hdr = (
            f"📦 <b>Bidhaa Yako Imewasilishwa — Oda #{safe_code}</b>\n"
            f"🏷️ <b>Bidhaa:</b> {safe_prod}"
            if p_sw
            else f"📦 <b>Your Order Has Been Delivered — #{safe_code}</b>\n"
            f"🏷️ <b>Item:</b> {safe_prod}"
        )
        relay_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=("🧾 Oda Yangu" if p_sw else "🧾 My Order"), callback_data=f"o:v:{oid}")]])
    else:
        relay_hdr = f"💬 <b>Oda #{safe_code}</b> — {sender_lbl}"
        reply_rows = [[make_button("💬 Jibu" if p_sw else "💬 Reply", f"och:write:{oid}", "primary")]]
        if info["role"] == "BUYER" and info["escrow_released"] == 0:
            dlv_cb = f"och:dlv:{oid}" if info.get("is_admin_manual") else f"v:dlv:{oid}"
            reply_rows[0].append(make_button("📦 Tuma Bidhaa", dlv_cb, "success"))
        relay_kb = InlineKeyboardMarkup(reply_rows)

    targets = list(info.get("peer_chat_ids") or [info["peer_chat_id"]])
    delivered_any = False
    for tgt_chat in targets:
        try:
            if msg_type == "TEXT":
                await send_with_retry(
                    context.bot.send_message,
                    chat_id=tgt_chat,
                    text=f"{relay_hdr}\n\n<blockquote>{_esc_capped(body_text, 3400)}</blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=relay_kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            else:
                cap_hdr = relay_hdr
                cap = f"{cap_hdr}\n\n{_esc_capped(body_text, max(0, 1000 - len(cap_hdr)))}" if body_text else cap_hdr
                if msg_type == "PHOTO":
                    await context.bot.send_photo(chat_id=tgt_chat, photo=file_id, caption=cap, parse_mode=ParseMode.HTML, reply_markup=relay_kb)
                elif msg_type == "DOCUMENT":
                    await context.bot.send_document(chat_id=tgt_chat, document=file_id, caption=cap, parse_mode=ParseMode.HTML, reply_markup=relay_kb)
                elif msg_type == "VIDEO":
                    await context.bot.send_video(chat_id=tgt_chat, video=file_id, caption=cap, parse_mode=ParseMode.HTML, reply_markup=relay_kb)
                else:
                    await context.bot.send_voice(chat_id=tgt_chat, voice=file_id, caption=cap, parse_mode=ParseMode.HTML, reply_markup=relay_kb)
            delivered_any = True
        except TelegramError as exc:
            logger.warning("Order chat relay failed for order %s chat %s: %s", oid, tgt_chat, exc)

    if not delivered_any:
        await msg.reply_text("⚠️ Imeshindwa kumfikishia ujumbe kwa sasa." if sw else "⚠️ Could not deliver message right now.")
        return

    await db.add_order_chat_message(oid, info["role"], user.id, body_text, msg_type=msg_type, file_id=file_id)
    if is_admin_deliver:
        marked = await db.mark_admin_manual_delivered(oid, user.id)
        if marked:
            from app.handlers.audit import record_audit
            await record_audit(db, settings, user, "ADMIN_MANUAL_DELIVER", info["order_code"], body_text[:80])
        await msg.reply_text(
            f"✅ <b>Bidhaa imewasilishwa kwa mteja!</b>\nOda <code>#{esc(info['order_code'])}</code> imewekwa kama <b>Imekamilika (Delivered)</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")]]),
        )
        return
    await msg.reply_text(
        f"✅ <b>Ujumbe umetumwa</b> kwenye Oda <code>#{esc(info['order_code'])}</code>."
        if sw
        else f"✅ <b>Message sent</b> on Order <code>#{esc(info['order_code'])}</code>.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text=("💬 Fungua Chat" if sw else "💬 Open Chat"), callback_data=f"och:open:{oid}")]]),
    )
