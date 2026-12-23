from __future__ import annotations

import logging
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.locales import esc

logger = logging.getLogger(__name__)


def _staff_kb(db_staff: list[int], users_map: dict[int, dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Ongeza Staff (User ID)", callback_data="st:add")]
    ]
    for uid in db_staff:
        u = users_map.get(uid) or {}
        name = (u.get("full_name") or "").strip() or (f"@{u['username']}" if u.get("username") else f"User {uid}")
        rows.append(
            [InlineKeyboardButton(text=f"❌ Ondoa Staff: {name[:20]} ({uid})", callback_data=f"st:del:{uid}")]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


async def _render_staff_panel(db: Database, settings: Settings) -> tuple[str, InlineKeyboardMarkup]:
    env_staff = [uid for uid in settings.staff_ids if uid not in settings.admin_ids]
    db_staff = [uid for uid in await db.list_dynamic_staff_ids() if uid not in settings.admin_ids]
    all_ids = list(dict.fromkeys([*settings.admin_ids, *env_staff, *db_staff]))
    users_map = await db.get_users_brief(all_ids)

    def _fmt_user(uid: int, tag: str = "") -> str:
        u = users_map.get(uid) or {}
        name = (u.get("full_name") or "").strip() or f"User {uid}"
        uname = f" (@{u['username']})" if u.get("username") else ""
        suffix = f" <i>[{tag}]</i>" if tag else ""
        return f"• <b>{esc(name)}</b>{esc(uname)} [<code>{uid}</code>]{suffix}"

    owner_lines = [_fmt_user(uid) for uid in settings.admin_ids]
    staff_lines: list[str] = []
    for uid in env_staff:
        staff_lines.append(_fmt_user(uid, ".env"))
    for uid in db_staff:
        if uid not in env_staff:
            staff_lines.append(_fmt_user(uid, "Panel"))

    staff_body = "\n".join(staff_lines) if staff_lines else "<i>Hakuna Staff bado.</i>"
    text = (
        "🧑‍💼 <b>Owner &amp; Staff (RBAC)</b>\n\n"
        f"👑 <b>Owners ({len(owner_lines)}):</b>\n"
        + "\n".join(owner_lines)
        + f"\n\n🧑‍💼 <b>Staff ({len(staff_lines)}):</b>\n"
        + staff_body
        + "\n\n<blockquote>"
        "<b>Ruhusa za Staff:</b> Support Inbox (<code>/inbox</code>), Selcom Approvals, Queue/Deliver, "
        "Tafuta &amp; Badilisha eSIM, Scan Binance.\n"
        "<b>Zimezuiwa kwa Staff:</b> Mapato (Sales), Backups, Bei/Bidhaa, Wallet, Coupons, VIP, Ban, Broadcast, Audit Log."
        "</blockquote>"
    )
    removable = [uid for uid in db_staff if uid not in env_staff]
    return text, _staff_kb(removable, users_map)


async def _safe_edit(query, bot, chat_id: int, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def staff_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/staff — Owner-only Owner & Staff manager."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or (chat and chat.type != "private"):
        return
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return
    from app.handlers.admin import clear_all_admin_states
    clear_all_admin_states(context)
    text, kb = await _render_staff_panel(db, settings)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def handle_staff_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not settings.is_owner(user.id):
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return
    raw = (msg.text or "").strip().split(":")[-1].strip()
    if not raw.isdigit() or int(raw) <= 0:
        await msg.reply_text("⚠️ Tuma Telegram <code>USER_ID</code> sahihi (namba tu).", parse_mode=ParseMode.HTML)
        return
    target_uid = int(raw)
    if settings.is_owner(target_uid):
        context.user_data.pop("staff_await", None)
        await msg.reply_text("ℹ️ Mtumiaji huyu tayari ni <b>Owner</b>.", parse_mode=ParseMode.HTML)
        return
    if db.is_user_banned_fast(target_uid):
        await msg.reply_text("⛔ Mtumiaji huyu amefungiwa (BANNED). Mfungue kwanza kwa /unban kabla ya kumfanya Staff.")
        return
    if settings.is_staff(target_uid):
        context.user_data.pop("staff_await", None)
        await msg.reply_text("ℹ️ Mtumiaji huyu tayari ni <b>Staff</b>.", parse_mode=ParseMode.HTML)
        return

    context.user_data.pop("staff_await", None)
    await db.add_staff_id(target_uid)
    await record_audit(db, settings, user, "STAFF_ADD", str(target_uid))
    for aid in settings.admin_ids:
        if int(aid) != int(user.id):
            try:
                await context.bot.send_message(chat_id=aid, text=f"🛡️ <b>RBAC Notice:</b> Owner <code>{user.id}</code> added Staff <code>{target_uid}</code>.", parse_mode=ParseMode.HTML)
            except TelegramError:
                pass
    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=(
                "🧑‍💼 <b>Umeongezwa kama Staff!</b>\n\n"
                "Unaweza kutumia <code>/admin</code> (Staff Panel) au <code>/inbox</code> (Support Inbox)."
            ),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass
    text, kb = await _render_staff_panel(db, settings)
    await msg.reply_text(
        f"✅ <code>{target_uid}</code> ameongezwa kama Staff!\n\n{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def staff_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    if query.message and query.message.chat.type != "private":
        await query.answer("Use Staff manager in private chat.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else user.id

    if action in ("list", "cancel"):
        context.user_data.pop("staff_await", None)
        await query.answer("Imeghairiwa" if action == "cancel" else None)
        text, kb = await _render_staff_panel(db, settings)
        await _safe_edit(query, context.bot, chat_id, text, kb)
        return

    if action == "add":
        from app.handlers.admin import clear_all_admin_states
        clear_all_admin_states(context)
        context.user_data["staff_await"] = True
        await query.answer()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi", callback_data="st:cancel")]])
        await _safe_edit(
            query,
            context.bot,
            chat_id,
            "➕ <b>Ongeza Staff Mpya</b>\n\n"
            "<blockquote>Tuma Telegram <code>USER_ID</code> ya mfanyakazi/msaidizi wako.\n"
            "Mfano: <code>7489951057</code>\n\n"
            "<i>Kidokezo: Mfanyakazi anaweza kupata ID yake kwa kubonyeza <b>Akaunti Yangu</b> ndani ya bot.</i></blockquote>",
            kb,
        )
        return

    if action == "del":
        uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if uid in settings.staff_ids:
            await query.answer("⚠️ Staff huyu amewekwa kwenye .env (STAFF_IDS) — muondoe kupitia .env.", show_alert=True)
            return
        if uid > 0:
            await db.remove_staff_id(uid)
            await record_audit(db, settings, user, "STAFF_REMOVE", str(uid))
            for aid in settings.admin_ids:
                if int(aid) != int(user.id):
                    try:
                        await context.bot.send_message(chat_id=aid, text=f"🛡️ <b>RBAC Notice:</b> Owner <code>{user.id}</code> removed Staff <code>{uid}</code>.", parse_mode=ParseMode.HTML)
                    except TelegramError:
                        pass
            await query.answer(f"✅ Staff {uid} ameondolewa")
        else:
            await query.answer()
        text, kb = await _render_staff_panel(db, settings)
        await _safe_edit(query, context.bot, chat_id, text, kb)
        return
    await query.answer()
