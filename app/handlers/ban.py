from __future__ import annotations

import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.config import Settings
from app.database import Database
from app.locales import esc
from app.handlers.audit import record_audit

logger = logging.getLogger(__name__)

# Throttle ban notices per user (seconds) so spammers cannot trigger Telegram flood limits
_BAN_NOTICE_COOLDOWN = 30
_LAST_BAN_NOTICE: dict[int, float] = {}


def _ban_list_kb(banned: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Ban Mteja (User ID)", callback_data="b:add")]
    ]
    for u in banned:
        uid = int(u["user_id"])
        name = (u.get("full_name") or "").strip() or (f"@{u['username']}" if u.get("username") else f"User {uid}")
        rows.append(
            [InlineKeyboardButton(text=f"🔓 Unban: {name[:20]} ({uid})", callback_data=f"b:un:{uid}")]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


async def _render_ban_list(db: Database) -> tuple[str, InlineKeyboardMarkup]:
    banned = await db.list_banned_users(limit=30)
    if not banned:
        body = "<i>Hakuna mtumiaji aliyefungiwa kwa sasa.</i>"
    else:
        lines = []
        cur_len = 0
        for u in banned:
            uid = int(u["user_id"])
            name = (u.get("full_name") or "").strip()[:40] or f"User {uid}"
            uname = f" (@{u['username'][:32]})" if u.get("username") else ""
            raw_r = (u.get("ban_reason") or "").strip()
            reason = f" — <i>{esc(raw_r[:60])}</i>" if raw_r else ""
            line = f"• <b>{esc(name)}</b>{esc(uname)} [<code>{uid}</code>]{reason}"
            if lines and cur_len + len(line) + 1 > 3400:
                lines.append(f"<i>… na wengine {len(banned) - len(lines)}</i>")
                break
            lines.append(line)
            cur_len += len(line) + 1
        body = "\n".join(lines)
    text = (
        f"🚫 <b>Waliofungiwa Kutumia Bot ({len(banned)})</b>\n\n"
        f"{body}\n\n"
        "<blockquote>Bonyeza jina kumfungulia (Unban), bonyeza ➕ kuongeza mpya, au tuma:\n"
        "• <code>/ban USER_ID Sababu</code>\n"
        "• <code>/unban USER_ID</code></blockquote>"
    )
    return text, _ban_list_kb(banned)


async def ban_gatekeeper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global group=-1 gatekeeper: blocks banned users from every command, button, input, and support."""
    user = update.effective_user
    if not user:
        return
    bd = context.application.bot_data
    db: Database | None = bd.get("db")
    settings: Settings | None = bd.get("settings")
    if not db or not settings:
        return
    if settings.is_operator(user.id):
        return
    if not db.is_user_banned_fast(user.id):
        return

    if update.callback_query:
        try:
            await update.callback_query.answer(
                "🚫 Akaunti yako imefungiwa kutumia bot hii / Your account is banned.",
                show_alert=True,
            )
        except TelegramError:
            pass
        raise ApplicationHandlerStop

    chat = update.effective_chat
    if chat and chat.type == ChatType.PRIVATE and update.effective_message:
        now = time.monotonic()
        from app.domain.ttl_cache import prune_expired_stamps
        prune_expired_stamps(_LAST_BAN_NOTICE, now, max_age_s=_BAN_NOTICE_COOLDOWN * 2, max_entries=500)
        if now - _LAST_BAN_NOTICE.get(user.id, 0.0) >= _BAN_NOTICE_COOLDOWN:
            _LAST_BAN_NOTICE[user.id] = now
            info = await db.get_ban_info(user.id)
            lang = (info.get("lang") if info else "sw") or "sw"
            reason = (info.get("ban_reason") or "").strip() if info else ""
            if lang == "sw":
                r_line = f"\n<b>Sababu:</b> {esc(reason)}" if reason else ""
                txt = (
                    f"🚫 <b>Akaunti yako imefungiwa kutumia bot hii.</b>{r_line}\n\n"
                    f"Kama unaamini ni makosa, wasiliana na {esc(settings.support_contact)}."
                )
            else:
                r_line = f"\n<b>Reason:</b> {esc(reason)}" if reason else ""
                txt = (
                    f"🚫 <b>Your account has been banned from using this bot.</b>{r_line}\n\n"
                    f"If you believe this is a mistake, contact {esc(settings.support_contact)}."
                )
            try:
                await context.bot.send_message(chat_id=chat.id, text=txt, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass

    raise ApplicationHandlerStop


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ban <USER_ID> [reason]"""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or user.id not in settings.admin_ids:
        return
    if update.effective_chat and update.effective_chat.type != ChatType.PRIVATE:
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return
    try:
        target_uid = int(context.args[0]) if context.args else 0
    except ValueError:
        target_uid = 0
    if not context.args or target_uid == 0:
        await msg.reply_text(
            "⚠️ Tumia: <code>/ban USER_ID Sababu</code>\nMfano: <code>/ban 7489951057 Utapeli wa screenshot</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if target_uid <= 0:
        await msg.reply_text("⚠️ User ID si sahihi.")
        return
    if settings.is_operator(target_uid):
        await msg.reply_text("⚠️ Huwezi kum-ban Admin.")
        return
    reason = " ".join(context.args[1:]).strip()[:200]
    await db.ban_user(target_uid, reason)
    await record_audit(db, settings, user, "USER_BAN", str(target_uid), reason)
    r_txt = f"\nSababu: <i>{esc(reason)}</i>" if reason else ""
    await msg.reply_text(
        f"🚫 Mtumiaji <code>{target_uid}</code> amefungiwa (BANNED).{r_txt}",
        parse_mode=ParseMode.HTML,
    )


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unban <USER_ID>"""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or user.id not in settings.admin_ids:
        return
    if update.effective_chat and update.effective_chat.type != ChatType.PRIVATE:
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return
    try:
        target_uid = int(context.args[0]) if context.args else 0
    except ValueError:
        target_uid = 0
    if not context.args or target_uid <= 0:
        await msg.reply_text("⚠️ Tumia: <code>/unban USER_ID</code>", parse_mode=ParseMode.HTML)
        return
    await db.unban_user(target_uid)
    _LAST_BAN_NOTICE.pop(target_uid, None)
    await record_audit(db, settings, user, "USER_UNBAN", str(target_uid))
    await msg.reply_text(
        f"✅ Mtumiaji <code>{target_uid}</code> amefunguliwa (UNBANNED).",
        parse_mode=ParseMode.HTML,
    )


async def handle_ban_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process admin text when adding a banned user from /admin -> Ban Users."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not settings.is_owner(user.id):
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, update.effective_user, context):
        return
    raw = (msg.text or "").strip()
    if "|" in raw:
        parts = [x.strip() for x in raw.split("|", 1)]
        uid_raw, reason = parts[0], parts[1][:200]
    else:
        toks = raw.split(None, 1)
        uid_raw = toks[0] if toks else ""
        reason = toks[1].strip()[:200] if len(toks) > 1 else ""

    uid_clean = uid_raw.split(":")[-1].strip()
    if not uid_clean.isdigit() or int(uid_clean) <= 0:
        await msg.reply_text(
            "⚠️ Tuma <code>USER_ID</code> sahihi (au <code>USER_ID | Sababu</code>).",
            parse_mode=ParseMode.HTML,
        )
        return
    target_uid = int(uid_clean)
    if settings.is_operator(target_uid):
        await msg.reply_text("⚠️ Huwezi kum-ban Admin.")
        return

    context.user_data.pop("ban_await", None)
    await db.ban_user(target_uid, reason)
    await record_audit(db, settings, update.effective_user, "USER_BAN", str(target_uid), reason)
    text, kb = await _render_ban_list(db)
    await msg.reply_text(
        f"🚫 <code>{target_uid}</code> amefungiwa!\n\n{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def ban_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle b:* admin buttons (list, add, unban, cancel, and 1-tap toggle from Support Inbox)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if user.id not in settings.admin_ids:
        await query.answer("Admin only.", show_alert=True)
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Use Ban Manager in private chat.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else user.id

    if action in ("list", "cancel"):
        context.user_data.pop("ban_await", None)
        await query.answer()
        text, kb = await _render_ban_list(db)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action == "add":
        from app.handlers.admin import clear_all_admin_states
        clear_all_admin_states(context)
        context.user_data["ban_await"] = True
        await query.answer()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="b:cancel")]])
        add_txt = (
            "🚫 <b>Ban Mtumiaji</b>\n\n"
            "<blockquote>Tuma <code>USER_ID</code> au <code>USER_ID | Sababu</code>\n\n"
            "<b>Mfano:</b>\n"
            "• <code>7489951057</code>\n"
            "• <code>7489951057 | Utapeli wa screenshot</code></blockquote>"
        )
        try:
            await query.edit_message_text(add_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            await context.bot.send_message(chat_id=chat_id, text=add_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    if not uid:
        await query.answer()
        return

    if action == "un":
        await db.unban_user(uid)
        _LAST_BAN_NOTICE.pop(uid, None)
        await record_audit(db, settings, user, "USER_UNBAN", str(uid))
        await query.answer(f"✅ {uid} amefunguliwa")
        text, kb = await _render_ban_list(db)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            pass
        return

    if action == "chat_toggle":
        if settings.is_operator(uid):
            await query.answer("⚠️ Huwezi kum-ban Admin.", show_alert=True)
            return
        if db.is_user_banned_fast(uid):
            await db.unban_user(uid)
            await record_audit(db, settings, user, "USER_UNBAN", str(uid), "Support Inbox")
            await query.answer(f"✅ {uid} amefunguliwa (Unbanned)")
        else:
            await db.ban_user(uid, "Banned from Support Inbox")
            await record_audit(db, settings, user, "USER_BAN", str(uid), "Support Inbox")
            await query.answer(f"🚫 {uid} amefungiwa (Banned)")
        from app.handlers.support import _render_customer_chat, _safe_edit_or_send
        text, kb = await _render_customer_chat(db, settings, uid)
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return
    await query.answer()
