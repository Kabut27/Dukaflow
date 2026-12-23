"""Owner-only Fraud & Abuse Monitor Dashboard (F5)."""
from __future__ import annotations

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit


async def _render_fraud_dashboard(db: Database) -> tuple[str, InlineKeyboardMarkup]:
    m = await db.get_fraud_metrics()
    risk_flags = []
    if m["new_users_1h"] >= 15:
        risk_flags.append(f"⚠️ High signup velocity ({m['new_users_1h']}/hr)")
    if m["dup_proof_hashes"] > 0:
        risk_flags.append(f"🚨 Duplicate Selcom screenshot groups: {m['dup_proof_hashes']}")
    if m["redeem_fails_24h"] >= 10:
        risk_flags.append(f"⚠️ Elevated redeem failures ({m['redeem_fails_24h']} in 24h)")
    if m["unmatched_deposits"] > 0:
        risk_flags.append(f"📥 Unmatched deposits waiting: {m['unmatched_deposits']}")

    status_hdr = "🟢 <b>Normal — No active spikes</b>" if not risk_flags else "\n".join(risk_flags)

    txt = (
        "🛡️ <b>Fraud &amp; Abuse Monitor</b>\n\n"
        f"{status_hdr}\n\n"
        "📈 <b>Velocity &amp; Abuse Signals:</b>\n"
        "<blockquote>"
        f"• 👥 New Users: <b>{m['new_users_1h']}</b> (1h) | <b>{m['new_users_24h']}</b> (24h)\n"
        f"• 🚫 Rejected Selcom (24h): <b>{m['rejected_24h']}</b>\n"
        f"• ⌛ Expired / ❌ Cancelled (24h): <b>{m['expired_24h']}</b> / <b>{m['cancelled_24h']}</b>\n"
        f"• 🔑 Failed Redeem Attempts (24h): <b>{m['redeem_fails_24h']}</b> (🔒 Locked now: <b>{m['active_redeem_locks']}</b>)\n"
        f"• 🖼️ Duplicate Proof dHash Groups: <b>{m['dup_proof_hashes']}</b>\n"
        f"• 📥 Unmatched Binance Deposits: <b>{m['unmatched_deposits']}</b>\n"
        f"• 🕵️ Pending Manual Approvals: <b>{m['awaiting_orders']}</b> orders · <b>{m['awaiting_topups']}</b> top-ups\n"
        f"• 🚫 Total Banned Users: <b>{m['banned_users']}</b>"
        "</blockquote>\n\n"
        "⚡ <b>Emergency Switches:</b>\n"
        f"• Store: <b>{'🔒 LOCKED' if m['store_locked'] else '🔓 OPEN'}</b> · "
        f"Welcome Gift: <b>{'🟢 ON' if m['welcome_gift_on'] else '🔴 OFF'}</b>"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                text="🔓 Unlock Store" if m["store_locked"] else "🔒 Emergency Lock Store",
                callback_data="fr:lock",
            ),
            InlineKeyboardButton(
                text="🔴 Pause Welcome Gift" if m["welcome_gift_on"] else "🟢 Enable Welcome Gift",
                callback_data="fr:gift",
            ),
        ],
        [
            InlineKeyboardButton(text="📥 Unmatched Deposits", callback_data="a:unm"),
            InlineKeyboardButton(text="🚫 Banned Users", callback_data="b:list"),
        ],
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data="fr:home"),
            InlineKeyboardButton(text="⬅️ System & Backup", callback_data="a:cat:sys"),
        ],
    ])
    return txt, kb


async def fraud_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    txt, kb = await _render_fraud_dashboard(db)
    await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))


async def fraud_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only.", show_alert=True)
        return
    if query.message and query.message.chat.type != "private":
        await query.answer("Use Fraud Monitor in private chat.", show_alert=True)
        return

    data = query.data or ""
    if data in ("fr:lock", "fr:gift"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
    if data == "fr:lock":
        now_locked = (await db.get_setting("locked", "0")) != "1"
        await db.set_setting("locked", "1" if now_locked else "0")
        await record_audit(db, settings, user, "FRAUD_STORE_LOCK" if now_locked else "FRAUD_STORE_UNLOCK")
        await query.answer("🔒 Store LOCKED" if now_locked else "🔓 Store OPEN")
    elif data == "fr:gift":
        cur_on = (await db.get_setting("new_user_auto_redeem", "0")).strip().lower() in ("1", "true", "on", "yes")
        await db.set_setting("new_user_auto_redeem", "0" if cur_on else "1")
        await record_audit(db, settings, user, "FRAUD_GIFT_TOGGLE", f"enabled={'0' if cur_on else '1'}")
        await query.answer("🔴 Welcome Gift PAUSED" if cur_on else "🟢 Welcome Gift ON")
    else:
        await query.answer()

    txt, kb = await _render_fraud_dashboard(db)
    try:
        await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise
    except TelegramError:
        pass
