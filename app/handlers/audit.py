from __future__ import annotations

import logging
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.locales import esc
from app.timefmt import fmt_full

logger = logging.getLogger(__name__)
AUDIT_PER_PAGE = 10


async def record_audit(
    db: Database,
    settings: Settings,
    user,
    action: str,
    target: str = "",
    details: str = "",
) -> None:
    """Safely record an Owner/Staff action in audit_logs without ever breaking the main flow."""
    try:
        uid = int(getattr(user, "id", 0) or 0)
        role = "OWNER" if settings.is_owner(uid) else ("STAFF" if settings.is_staff(uid) else "SYSTEM")
        uname = getattr(user, "username", None)
        fname = getattr(user, "full_name", None) or ""
        who = f"@{uname}" if uname else (fname[:24] if fname else str(uid))
        full_details = f"{who} | {details}".strip(" |") if details else who
        await db.log_audit(uid, role, action, target=target, details=full_details)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Audit log failed (%s): %s", action, exc)


def _audit_kb(page: int, total: int) -> InlineKeyboardMarkup:
    pages = max(1, -(-total // AUDIT_PER_PAGE))
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Nyuma", callback_data=f"au:list:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"au:list:{page}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Mbele ▶️", callback_data=f"au:list:{page + 1}"))
    rows: list[list[InlineKeyboardButton]] = [nav]
    rows.append(
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data=f"au:list:{page}"),
            InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _render_audit(db: Database, settings: Settings, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, int(page))
    rows, total = await db.list_audit_logs(limit=AUDIT_PER_PAGE, offset=page * AUDIT_PER_PAGE)
    if not rows:
        body = "<i>Hakuna rekodi za Audit Log bado.</i>"
    else:
        lines: list[str] = []
        for r in rows:
            ts_str, tz_lbl = fmt_full(r["created_at"], settings.display_timezone)
            badge = "👑" if r["actor_role"] == "OWNER" else ("🧑‍💼" if r["actor_role"] == "STAFF" else "🤖")
            tgt = f" → <code>{esc(r['target'])}</code>" if r.get("target") else ""
            det = f"\n   <i>{esc(str(r['details'])[:160])}</i>" if r.get("details") else ""
            lines.append(
                f"{badge} <b>{esc(r['action'])}</b>{tgt}\n"
                f"   🕒 {esc(ts_str)} {esc(tz_lbl)} · <code>{r['actor_id']}</code>{det}"
            )
        header = f"📜 <b>Audit Log (Jumla: {total})</b>\n\n"
        kept: list[str] = []
        cur_len = len(header)
        for blk in lines:
            if kept and cur_len + len(blk) + 2 > 3950:
                break
            kept.append(blk)
            cur_len += len(blk) + 2
        return header + "\n\n".join(kept), _audit_kb(page, total)
    text = f"📜 <b>Audit Log (Jumla: {total})</b>\n\n{body}"
    return text, _audit_kb(page, total)


async def audit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/audit — Owner-only view of Owner & Staff activity log."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or (chat and chat.type != "private"):
        return
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    text, kb = await _render_audit(db, settings, 0)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))


async def audit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        await query.answer("Use Audit Log in private chat.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    await query.answer()
    text, kb = await _render_audit(db, settings, page)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            await context.bot.send_message(chat_id=user.id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:
        await context.bot.send_message(chat_id=user.id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
