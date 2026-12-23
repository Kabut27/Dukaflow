"""Optional Owner TOTP 2FA Guard (F6) for sensitive actions (Payment Setup, Wallet Adjust, Stock Clear, Full Backup)."""
from __future__ import annotations

import asyncio
import functools
import hmac
import io
import logging
import time
from typing import Any, Awaitable, Callable

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
from app.config import Settings, decrypt_secret, encrypt_secret
from app.database import Database
from app.handlers.audit import record_audit
from app.locales import esc
from app.qr_utils import generate_qr_png
from app.totp import generate_totp_secret, otpauth_uri, totp_at

logger = logging.getLogger(__name__)

TFA_SESSION_SECONDS = 900  # 15 minutes unlocked after valid 6-digit TOTP
TFA_LOCK_SECONDS = 600     # 10 minutes lockout after 5 bad codes


async def get_owner_totp_state(db: Database, settings: Settings, user_id: int | None = None) -> tuple[str, str | None]:
    """Return ('disabled', None) | ('enabled', secret) | ('corrupt', None) for fail-closed 2FA (M2)."""
    raw = ""
    if user_id:
        raw = (await db.get_setting(f"cfg:owner_totp_secret:{int(user_id)}", "")).strip()
    if not raw:
        raw = (await db.get_setting("cfg:owner_totp_secret", "")).strip()
    if not raw:
        return "disabled", None
    if raw.startswith("ENC:"):
        try:
            return "enabled", decrypt_secret(raw[4:], settings.redeem_secret)
        except Exception as exc:  # noqa: BLE001
            logger.error("CRITICAL: Failed to decrypt owner TOTP secret (fail-closed): %s", type(exc).__name__)
            return "corrupt", None
    return "enabled", raw


async def get_owner_totp_secret(db: Database, settings: Settings, user_id: int | None = None) -> str | None:
    state, secret = await get_owner_totp_state(db, settings, user_id=user_id)
    return secret if state == "enabled" else None


def _clear_transient_admin(context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.guards import ADMIN_TRANSIENT_KEYS
    ud = getattr(context, "user_data", None)
    if isinstance(ud, dict):
        for k in ADMIN_TRANSIENT_KEYS:
            ud.pop(k, None)


async def _alert_tfa_lockout(bot, db: Database, settings: Settings, user) -> None:
    await record_audit(db, settings, user, "OWNER_2FA_LOCKOUT", str(user.id))
    for aid in settings.admin_ids:
        try:
            await bot.send_message(
                chat_id=aid,
                text=f"🚨 <b>SECURITY ALERT: Owner 2FA Locked (10m)</b>\nUser <code>{user.id}</code> entered 5 invalid 2FA codes.",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass


def _verify_totp_no_replay(bot_data: dict, user_id: int, secret: str, code: str) -> bool:
    clean = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(clean) != 6 or not secret:
        return False
    cur_step = int(time.time()) // 30
    matched_step: int | None = None
    try:
        for delta in (-1, 0, 1):
            expected = totp_at(secret, ts=(cur_step + delta) * 30, step=30)
            if hmac.compare_digest(clean, expected):
                matched_step = cur_step + delta
                break
    except Exception:
        return False
    if matched_step is None:
        return False
    last_steps: dict[int, int] = bot_data.setdefault("_tfa_last_step", {})
    if matched_step <= last_steps.get(int(user_id), -1):
        return False
    last_steps[int(user_id)] = matched_step
    return True


def is_tfa_unlocked(bot_data: dict, user_id: int) -> bool:
    sessions: dict[int, float] = bot_data.get("_tfa_sessions", {})
    return time.monotonic() < sessions.get(int(user_id), 0.0)


def unlock_tfa_session(bot_data: dict, user_id: int) -> None:
    sessions: dict[int, float] = bot_data.setdefault("_tfa_sessions", {})
    sessions[int(user_id)] = time.monotonic() + TFA_SESSION_SECONDS


def lock_tfa_session(bot_data: dict, user_id: int) -> None:
    sessions: dict[int, float] = bot_data.get("_tfa_sessions", {})
    sessions.pop(int(user_id), None)


def _check_tfa_ratelimit(bot_data: dict, user_id: int) -> int:
    locks: dict[int, float] = bot_data.get("_tfa_locks", {})
    rem = locks.get(int(user_id), 0.0) - time.monotonic()
    return max(0, int(rem))


def _record_tfa_failure(bot_data: dict, user_id: int) -> bool:
    fails: dict[int, list[float]] = bot_data.setdefault("_tfa_fails", {})
    now = time.monotonic()
    stamps = [t for t in fails.get(int(user_id), []) if now - t < 600]
    stamps.append(now)
    fails[int(user_id)] = stamps
    if len(stamps) >= 5:
        bot_data.setdefault("_tfa_locks", {})[int(user_id)] = now + TFA_LOCK_SECONDS
        fails[int(user_id)] = []
        return True
    return False


async def check_tfa_gate(query, user, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Returns True if action may proceed (2FA disabled OR session unlocked).
    Otherwise prompts Owner to enter 6-digit TOTP code and returns False."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        return True
    state, secret = await get_owner_totp_state(db, settings, user_id=user.id)
    if state == "corrupt":
        await query.answer(
            "🚨 2FA imefungwa kwa usalama (fail-closed): siri ya TOTP haikufunguka! Angalia data/.redeem_secret.",
            show_alert=True,
        )
        return False
    if state != "enabled" or not secret:
        return True
    if is_tfa_unlocked(bd, user.id):
        return True
    _clear_transient_admin(context)
    context.user_data["tfa_await"] = {"mode": "unlock"}
    await query.answer("🔐 2FA inahitajika! Tuma code ya tarakimu 6 (au /2fa 123456).", show_alert=True)
    try:
        await context.bot.send_message(
            chat_id=user.id,
            text=(
                "🔐 <b>Owner 2FA Verification Required</b>\n\n"
                "<blockquote>Send your 6-digit code from Authenticator now (or use <code>/2fa 123456</code>).\n"
                "Once verified, sensitive actions stay unlocked for <b>15 minutes</b>.</blockquote>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
        )
    except TelegramError:
        pass
    return False


async def check_tfa_gate_msg(msg, user, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Command/input counterpart to check_tfa_gate (fail-closed, never prompts 2FA in groups)."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not user or not settings.is_owner(user.id):
        return True
    state, secret = await get_owner_totp_state(db, settings, user_id=user.id)
    if state == "corrupt":
        corrupt_txt = "🚨 2FA imefungwa kwa usalama (fail-closed): siri ya TOTP haikufunguka! Angalia data/.redeem_secret."
        if msg:
            try:
                await msg.reply_text(corrupt_txt)
            except TelegramError:
                await context.bot.send_message(chat_id=user.id, text=corrupt_txt)
        return False
    if state != "enabled" or not secret:
        return True
    if is_tfa_unlocked(bd, user.id):
        return True
    if msg and getattr(msg, "chat", None) and msg.chat.type != ChatType.PRIVATE:
        await msg.reply_text("🔐 2FA inahitajika: fungua session kwanza DM kwa kutuma /2fa CODE.")
        return False
    _clear_transient_admin(context)
    context.user_data["tfa_await"] = {"mode": "unlock"}
    prompt_txt = (
        "🔐 <b>Owner 2FA Verification Required</b>\n\n"
        "<blockquote>Send your 6-digit code from Authenticator now (or use <code>/2fa 123456</code>).\n"
        "Once verified, sensitive actions stay unlocked for <b>15 minutes</b>.</blockquote>"
    )
    prompt_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]])
    if msg:
        try:
            await msg.reply_text(prompt_txt, parse_mode=ParseMode.HTML, reply_markup=prompt_kb)
        except TelegramError:
            await context.bot.send_message(chat_id=user.id, text=prompt_txt, parse_mode=ParseMode.HTML, reply_markup=prompt_kb)
    return False


def require_tfa_callback(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Wrap an Owner callback handler (like setup_callback) with the optional 2FA session gate."""

    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
        query = update.callback_query
        user = update.effective_user
        if query and user and not await check_tfa_gate(query, user, context):
            return None
        return await handler(update, context)

    return wrapper


async def _render_tfa_home(db: Database, settings: Settings, bot_data: dict, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    state_2fa, _ = await get_owner_totp_state(db, settings, user_id=user_id)
    if state_2fa == "corrupt":
        txt = (
            "🚨 <b>Owner 2FA — FAIL-CLOSED (CORRUPT SECRET)</b>\n\n"
            "<blockquote>"
            "Siri ya 2FA (<code>cfg:owner_totp_secret</code>) haikufunguka.\n"
            "Vitendo nyeti vimefungwa kwa usalama hadi <code>REDEEM_SECRET</code> / <code>data/.redeem_secret</code> irekebishwe."
            "</blockquote>"
        )
        return txt, InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ System & Backup", callback_data="a:cat:sys")]])
    enabled = state_2fa == "enabled"
    unlocked = is_tfa_unlocked(bot_data, user_id)
    if enabled:
        sess_txt = "🔓 Unlocked (active 15m session)" if unlocked else "🔒 Locked (send <code>/2fa CODE</code> to unlock)"
        txt = (
            "🔐 <b>Owner 2FA (Authenticator TOTP)</b>\n\n"
            "<blockquote>"
            f"📌 <b>Status:</b> 🟢 <b>ENABLED</b>\n"
            f"⏱️ <b>Session:</b> {sess_txt}\n\n"
            "Protects: Store &amp; Payment Setup, User Wallet Adjust, Clear All Stock, and Full Backup."
            "</blockquote>"
        )
        rows = []
        if unlocked:
            rows.append([InlineKeyboardButton(text="🔒 Lock Session Now", callback_data="tfa:lock")])
        else:
            rows.append([InlineKeyboardButton(text="🔓 Unlock (Enter 6-Digit Code)", callback_data="tfa:unlock")])
        rows.append([InlineKeyboardButton(text="🔴 Disable 2FA", callback_data="tfa:dis")])
        rows.append([InlineKeyboardButton(text="⬅️ System & Backup", callback_data="a:cat:sys")])
    else:
        txt = (
            "🔐 <b>Owner 2FA (Authenticator TOTP)</b>\n\n"
            "<blockquote>"
            "📌 <b>Status:</b> 🔴 <b>DISABLED</b>\n\n"
            "Add Google Authenticator / Authy / Aegis 6-digit protection before changing payment keys, "
            "adjusting wallets, clearing stock, or downloading full backups."
            "</blockquote>"
        )
        rows = [
            [InlineKeyboardButton(text="🟢 Enable Owner 2FA (Setup QR)", callback_data="tfa:setup")],
            [InlineKeyboardButton(text="⬅️ System & Backup", callback_data="a:cat:sys")],
        ]
    return txt, InlineKeyboardMarkup(rows)


async def tfa_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/2fa [6-digit-code] — inspect Owner 2FA or unlock sensitive session for 15 minutes."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return

    code_arg = "".join(context.args or []).strip()
    if code_arg:
        try:
            await msg.delete()
        except TelegramError:
            pass
        async def _send_tfa(text: str, **kw) -> None:
            await context.bot.send_message(chat_id=user.id, text=text, **kw)
        state_2fa, secret = await get_owner_totp_state(db, settings, user_id=user.id)
        if state_2fa == "corrupt":
            await _send_tfa("🚨 2FA imefungwa kwa usalama (fail-closed): siri ya TOTP haikufunguka! Angalia data/.redeem_secret.")
            return
        if state_2fa != "enabled" or not secret:
            await _send_tfa("ℹ️ Owner 2FA is not enabled yet. Open /admin → System & Backup → Owner 2FA.")
            return
        rem = _check_tfa_ratelimit(bd, user.id)
        if rem > 0:
            await _send_tfa(f"🔒 Too many bad codes. Try again in {max(1, rem // 60)} min.")
            return
        if _verify_totp_no_replay(bd, user.id, secret, code_arg):
            unlock_tfa_session(bd, user.id)
            context.user_data.pop("tfa_await", None)
            await record_audit(db, settings, user, "OWNER_2FA_UNLOCK")
            await _send_tfa("🔓 <b>2FA Verified!</b> Sensitive Owner actions unlocked for <b>15 minutes</b>.", parse_mode=ParseMode.HTML)
        else:
            locked_now = _record_tfa_failure(bd, user.id)
            if locked_now:
                await _alert_tfa_lockout(context.bot, db, settings, user)
            await _send_tfa("🔒 Too many bad codes (locked 10m)." if locked_now else "❌ Invalid 6-digit code. Try again.")
        return

    txt, kb = await _render_tfa_home(db, settings, bd, user.id)
    await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)


async def tfa_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Use 2FA in private chat.", show_alert=True)
        return

    data = query.data or ""
    if data in ("tfa:home", "tfa:cancel"):
        prev_tfa = context.user_data.pop("tfa_await", None)
        if isinstance(prev_tfa, dict) and prev_tfa.get("qr_msg_id") and hasattr(context.bot, "delete_message"):
            try:
                await context.bot.delete_message(chat_id=user.id, message_id=int(prev_tfa["qr_msg_id"]))
            except TelegramError:
                pass
        await query.answer()
        txt, kb = await _render_tfa_home(db, settings, bd, user.id)
        try:
            await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                await context.bot.send_message(chat_id=user.id, text=txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data == "tfa:lock":
        lock_tfa_session(bd, user.id)
        try:
            from app.webapp_features import revoke_tfa_session
            revoke_tfa_session(user.id)
        except Exception:
            pass
        await record_audit(db, settings, user, "OWNER_2FA_LOCK")
        await query.answer("🔒 Session locked.")
        txt, kb = await _render_tfa_home(db, settings, bd, user.id)
        try:
            await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            pass
        return

    if data == "tfa:unlock":
        state_2fa, _ = await get_owner_totp_state(db, settings, user_id=user.id)
        if state_2fa != "enabled":
            await query.answer(
                "🚨 2FA ipo fail-closed (corrupt secret)." if state_2fa == "corrupt" else "ℹ️ 2FA is not enabled.",
                show_alert=True,
            )
            return
        await query.answer()
        _clear_transient_admin(context)
        context.user_data["tfa_await"] = {"mode": "unlock"}
        try:
            await query.edit_message_text(
                "🔓 <b>Unlock Owner 2FA Session</b>\n\n<blockquote>Send your current 6-digit code from your Authenticator app:</blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
            )
        except TelegramError:
            await context.bot.send_message(
                chat_id=user.id,
                text="🔓 <b>Unlock Owner 2FA Session</b>\n\n<blockquote>Send your current 6-digit code from your Authenticator app:</blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
            )
        return

    if data == "tfa:setup":
        state_2fa, _ = await get_owner_totp_state(db, settings, user_id=user.id)
        if state_2fa != "disabled":
            await query.answer(
                "🚨 2FA imefungwa fail-closed (corrupt secret). Haiwezi kuanzishwa upya."
                if state_2fa == "corrupt"
                else "🔐 Owner 2FA tayari imewashwa. Izime kwanza kwa code halali.",
                show_alert=True,
            )
            return
        await query.answer("🔐 Generating QR...")
        sec = generate_totp_secret()
        uri = otpauth_uri(sec, f"Admin-{user.id}", settings.store_name or "DukaBot")
        png = await asyncio.to_thread(generate_qr_png, uri)
        bio = io.BytesIO(png)
        bio.name = "dukabot_2fa_qr.png"
        _clear_transient_admin(context)
        sent_qr = await context.bot.send_photo(
            chat_id=user.id,
            photo=bio,
            caption=(
                "🔐 <b>Setup Owner 2FA</b>\n\n"
                "1️⃣ Scan this QR in <b>Google Authenticator / Authy / Aegis</b>\n"
                f"   Or enter manual key: <code>{esc(sec)}</code>\n"
                "2️⃣ Send the <b>6-digit code</b> shown in your app right now to confirm &amp; enable 2FA.\n\n"
                "<i>⚠️ Save the manual key safely — delete this message once added.</i>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
        )
        context.user_data["tfa_await"] = {"mode": "setup", "secret": sec, "qr_msg_id": getattr(sent_qr, "message_id", None)}
        return

    if data == "tfa:dis":
        state_2fa, _ = await get_owner_totp_state(db, settings, user_id=user.id)
        if state_2fa != "enabled":
            await query.answer(
                "🚨 2FA ipo fail-closed (corrupt secret)." if state_2fa == "corrupt" else "ℹ️ 2FA is not enabled.",
                show_alert=True,
            )
            return
        await query.answer()
        _clear_transient_admin(context)
        context.user_data["tfa_await"] = {"mode": "disable"}
        try:
            await query.edit_message_text(
                "🔴 <b>Disable Owner 2FA</b>\n\n<blockquote>Enter a valid <b>6-digit code</b> from your Authenticator app to disable 2FA:</blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
            )
        except TelegramError:
            await context.bot.send_message(
                chat_id=user.id,
                text="🔴 <b>Disable Owner 2FA</b>\n\n<blockquote>Enter a valid <b>6-digit code</b> from your Authenticator app to disable 2FA:</blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data="tfa:cancel")]]),
            )
        return

    await query.answer()


async def handle_tfa_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        context.user_data.pop("tfa_await", None)
        return

    st = context.user_data.get("tfa_await")
    if not isinstance(st, dict):
        context.user_data.pop("tfa_await", None)
        return

    rem = _check_tfa_ratelimit(bd, user.id)
    if rem > 0:
        context.user_data.pop("tfa_await", None)
        await msg.reply_text(f"🔒 Too many failed 2FA attempts. Wait {max(1, rem // 60)} min.")
        return

    code = (msg.text or "").strip()
    mode = st.get("mode")

    if mode == "setup":
        cur_state, _ = await get_owner_totp_state(db, settings, user_id=user.id)
        if cur_state != "disabled":
            context.user_data.pop("tfa_await", None)
            await msg.reply_text("⛔ Owner 2FA is already configured (cannot overwrite).")
            return
        if not msg.text or len("".join(ch for ch in code if ch.isdigit())) != 6:
            await msg.reply_text("⚠️ Send a 6-digit code from your Authenticator app (or tap Cancel).")
            return
        pending_sec = str(st.get("secret") or "")
        if not _verify_totp_no_replay(bd, user.id, pending_sec, code):
            locked_now = _record_tfa_failure(bd, user.id)
            if locked_now:
                context.user_data.pop("tfa_await", None)
                await _alert_tfa_lockout(context.bot, db, settings, user)
                await msg.reply_text("🔒 Too many failed 2FA codes. Locked for 10 minutes.")
            else:
                await msg.reply_text("❌ Code did not match. Send the current 6-digit code (or tap Cancel).")
            return
        enc = "ENC:" + encrypt_secret(pending_sec, settings.redeem_secret)
        await db.set_setting(f"cfg:owner_totp_secret:{int(user.id)}", enc)
        unlock_tfa_session(bd, user.id)
        qr_mid = st.get("qr_msg_id")
        context.user_data.pop("tfa_await", None)
        if qr_mid and hasattr(context.bot, "delete_message"):
            try:
                await context.bot.delete_message(chat_id=user.id, message_id=int(qr_mid))
            except TelegramError:
                pass
        await record_audit(db, settings, user, "OWNER_2FA_ENABLED")
        for aid in settings.admin_ids:
            if int(aid) != int(user.id):
                try:
                    await context.bot.send_message(chat_id=aid, text=f"🔐 <b>Security Notice:</b> Owner <code>{user.id}</code> enabled 2FA.", parse_mode=ParseMode.HTML)
                except TelegramError:
                    pass
        try:
            await msg.delete()
        except TelegramError:
            pass
        txt, kb = await _render_tfa_home(db, settings, bd, user.id)
        await context.bot.send_message(
            chat_id=user.id,
            text=f"✅ <b>Owner 2FA is now ENABLED!</b>\n\n{txt}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    state_2fa, secret = await get_owner_totp_state(db, settings, user_id=user.id)
    if state_2fa == "corrupt":
        context.user_data.pop("tfa_await", None)
        await msg.reply_text("🚨 2FA imefungwa kwa usalama (fail-closed): siri ya TOTP haikufunguka! Angalia data/.redeem_secret.")
        return
    if state_2fa != "enabled" or not secret:
        context.user_data.pop("tfa_await", None)
        await msg.reply_text("ℹ️ Owner 2FA is not enabled.")
        return

    if not msg.text or len("".join(ch for ch in code if ch.isdigit())) != 6:
        await msg.reply_text("⚠️ Please send a 6-digit code from your Authenticator app (or tap Cancel).")
        return

    if not _verify_totp_no_replay(bd, user.id, secret, code):
        locked_now = _record_tfa_failure(bd, user.id)
        if locked_now:
            context.user_data.pop("tfa_await", None)
            await _alert_tfa_lockout(context.bot, db, settings, user)
            await msg.reply_text("🔒 Too many failed 2FA codes. Locked for 10 minutes.")
        else:
            await msg.reply_text("❌ Invalid 6-digit code. Try again.")
        return

    try:
        await msg.delete()
    except TelegramError:
        pass
    context.user_data.pop("tfa_await", None)

    if mode == "disable":
        had_per_user = bool((await db.get_setting(f"cfg:owner_totp_secret:{int(user.id)}", "")).strip())
        await db.set_setting(f"cfg:owner_totp_secret:{int(user.id)}", "")
        if not had_per_user:
            await db.set_setting("cfg:owner_totp_secret", "")
        lock_tfa_session(bd, user.id)
        await record_audit(db, settings, user, "OWNER_2FA_DISABLED")
        for aid in settings.admin_ids:
            if int(aid) != int(user.id):
                try:
                    await context.bot.send_message(chat_id=aid, text=f"🚨 <b>SECURITY ALERT:</b> Owner <code>{user.id}</code> DISABLED 2FA!", parse_mode=ParseMode.HTML)
                except TelegramError:
                    pass
        txt, kb = await _render_tfa_home(db, settings, bd, user.id)
        await context.bot.send_message(
            chat_id=user.id,
            text=f"✅ <b>Owner 2FA has been DISABLED.</b>\n\n{txt}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    unlock_tfa_session(bd, user.id)
    await record_audit(db, settings, user, "OWNER_2FA_UNLOCK")
    await context.bot.send_message(
        chat_id=user.id,
        text="🔓 <b>2FA Verified!</b> Sensitive Owner actions are unlocked for <b>15 minutes</b>. Tap your action button again.",
        parse_mode=ParseMode.HTML,
    )
