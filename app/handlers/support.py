from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.handlers.states import clear_await
from app.locales import esc, status_label, t
from app.handlers.audit import record_audit

logger = logging.getLogger(__name__)

# (admin_id, customer_uid) -> alert message_id, so bursts from 1 customer update ONE alert in-place
_ACTIVE_ALERTS: dict[tuple[int, int], int] = {}
INBOX_PAGE_SIZE = 8

# W5A: 1-tap Support Quick-Reply Templates (key -> (button_label, sw_text, en_text))
SUPPORT_QUICK_REPLIES: dict[str, tuple[str, str, str]] = {
    "esim_ios": (
        "📱 eSIM iPhone",
        "📱 Mwongozo wa eSIM (iPhone):\n1. Fungua Settings → Mobile Service / Cellular → Add eSIM\n2. Chagua Use QR Code (scan QR au bonyeza Enter Details Manually kisha bandika SM-DP+ na Activation Code)\n3. Washa laini mpya ya eSIM na uhakikishe Data Roaming iko ON.",
        "📱 iPhone eSIM Setup Guide:\n1. Open Settings → Cellular / Mobile Service → Add eSIM\n2. Choose Use QR Code (scan the QR or tap Enter Details Manually and paste SM-DP+ & Activation Code)\n3. Enable the new eSIM line and make sure Data Roaming is turned ON.",
    ),
    "esim_and": (
        "🤖 eSIM Android",
        "🤖 Mwongozo wa eSIM (Android):\n1. Fungua Settings → Connections / Network & Internet → SIM Manager → Add eSIM\n2. Scan QR code uliyotumiwa (au ingiza Activation Code kwa mkono)\n3. Chagua eSIM hiyo kwa Mobile Data na washa Data Roaming.",
        "🤖 Android eSIM Setup Guide:\n1. Open Settings → Connections / Network & Internet → SIM Manager → Add eSIM\n2. Scan the QR code sent to you (or enter the Activation Code manually)\n3. Select the eSIM for Mobile Data and enable Data Roaming.",
    ),
    "vpn_cfg": (
        "📁 Mwongozo Config/File",
        "📁 Mwongozo wa Config/Faili:\n1. Pakua (Download) faili tulilokutumia hapa Telegram\n2. Fungua app husika (mf. HTTP Injector / NPV Tunnel / OpenVPN) kisha bonyeza Import Config na uchague faili hilo\n3. Hakikisha Mobile Data ipo ON kisha bonyeza Start / Connect.",
        "📁 Config/File Setup Guide:\n1. Download the file delivered to you here on Telegram\n2. Open the required app (e.g. HTTP Injector / NPV Tunnel / OpenVPN), tap Import Config, and select the file\n3. Make sure Mobile Data is ON, then tap Start / Connect.",
    ),
    "pay_proof": (
        "🧾 Omba Risiti/TxID",
        "🧾 Tafadhali tutumie hapa screenshot iliyo wazi ya malipo yako, SMS kamili ya Selcom Pay, au Binance TxID/Order ID pamoja na namba ya oda yako (#ES...) ili tukuhudumie haraka.",
        "🧾 Please send a clear screenshot of your payment, the full Selcom Pay SMS, or your Binance TxID/Order ID along with your order code (#ES...) so we can assist you immediately.",
    ),
    "resend": (
        "🔁 Jinsi ya Resend",
        "🔁 Unaweza kujitumia upya QR/bidhaa yako muda wowote bila kusubiri: bonyeza 📦 Oda Zangu → chagua oda yako → bonyeza 🔁 Tuma Tena.",
        "🔁 You can re-send your QR/item anytime: tap 📦 My Orders → select your paid order → tap 🔁 Resend.",
    ),
    "wait": (
        "⏳ Tunaangalia",
        "⏳ Asante kwa kuwasiliana nasi! Tunaangalia suala lako sasa hivi na tutakurudia ndani ya dakika chache.",
        "⏳ Thank you for reaching out! We are checking your issue right now and will get back to you in a few minutes.",
    ),
}


def _tz(settings: Settings):
    try:
        return ZoneInfo(settings.display_timezone)
    except Exception:
        return timezone.utc


def _fmt_hm(ts: int, settings: Settings) -> str:
    return datetime.fromtimestamp(int(ts), tz=_tz(settings)).strftime("%H:%M")


async def _get_support_group_id(db: Database, settings: Settings) -> int | None:
    raw = (await db.get_setting("support_group_id") or "").strip()
    if raw and raw.lstrip("-").isdigit():
        return int(raw)
    return settings.support_group_id


def _topic_title(prefix: str, full_name: str | None, username: str | None, user_id: int) -> str:
    uname = f"@{username}" if username else ""
    base = (full_name or uname or f"User {user_id}").strip()
    return f"{prefix} {base[:46]} ({user_id})"[:128]


def _extract_msg_payload(msg) -> tuple[str, str, str | None]:
    """Return (msg_type, text_or_caption, file_id)."""
    if msg.photo:
        return "PHOTO", (msg.caption or "").strip(), msg.photo[-1].file_id
    if msg.document:
        return "DOCUMENT", (msg.caption or msg.document.file_name or "").strip(), msg.document.file_id
    if msg.voice:
        return "VOICE", (msg.caption or "").strip(), msg.voice.file_id
    if msg.video:
        return "VIDEO", (msg.caption or "").strip(), msg.video.file_id
    return "TEXT", (msg.text or "").strip(), None


def _media_label(msg_type: str) -> str:
    return {
        "PHOTO": "📷 Picha",
        "DOCUMENT": "📄 Faili",
        "VOICE": "🎤 Sauti",
        "VIDEO": "🎬 Video",
    }.get(msg_type, "")


def _support_reply_btn(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text=t("btn_support_reply", lang), callback_data="m:sup:new")]]
    )


def _support_done_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=t("btn_support_end", lang), callback_data="m:sup:end")],
            [InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")],
        ]
    )


def _topic_card_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="🔄 Refresh Info", callback_data=f"s:card:{user_id}"),
                InlineKeyboardButton(text="🔒 Close Ticket", callback_data=f"s:close:{user_id}"),
            ]
        ]
    )


def _inbox_kb(threads: list[dict], status_filter: str, page: int, open_cnt: int, closed_cnt: int, total: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"{'• ' if status_filter == 'OPEN' else ''}📬 Wazi ({open_cnt}){' •' if status_filter == 'OPEN' else ''}",
                callback_data="s:inbox:OPEN:0",
            ),
            InlineKeyboardButton(
                text=f"{'• ' if status_filter == 'CLOSED' else ''}🔒 Zilizofungwa ({closed_cnt}){' •' if status_filter == 'CLOSED' else ''}",
                callback_data="s:inbox:CLOSED:0",
            ),
        ]
    ]
    for th in threads:
        uid = int(th["user_id"])
        name = (th.get("full_name") or "").strip() or (f"@{th['username']}" if th.get("username") else f"User {uid}")
        unread = int(th.get("unread_count") or 0)
        if status_filter == "CLOSED":
            icon = "🔒"
            tail = "Imefungwa"
        elif unread > 0:
            icon = "🔴"
            tail = f"{unread} mpya"
        else:
            icon = "🟢"
            tail = "Imejibiwa" if th.get("last_sender") == "ADMIN" else "Imesomwa"
        label = f"{icon} {name[:24]} · {tail}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"s:chat:{uid}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Nyuma", callback_data=f"s:inbox:{status_filter}:{page - 1}"))
    if (page + 1) * INBOX_PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Mbele ➡️", callback_data=f"s:inbox:{status_filter}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data=f"s:inbox:{status_filter}:{page}"),
            InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _quick_replies_kb(user_id: int) -> InlineKeyboardMarkup:
    items = list(SUPPORT_QUICK_REPLIES.items())
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(items), 2):
        row = [
            InlineKeyboardButton(text=lbl, callback_data=f"s:qrs:{user_id}:{key}")
            for key, (lbl, _, _) in items[i : i + 2]
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton(text="⬅️ Rudi Chat", callback_data=f"s:chat:{user_id}")])
    return InlineKeyboardMarkup(rows)


def _chat_kb(user_id: int, status: str, has_media: bool, is_banned: bool = False, is_owner: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="✍️ Jibu Mteja", callback_data=f"s:dmreply:{user_id}"),
            InlineKeyboardButton(text="⚡ Quick Replies", callback_data=f"s:qr:{user_id}"),
        ]
    ]
    mid_row = [InlineKeyboardButton(text="🔄 Refresh", callback_data=f"s:chat:{user_id}")]
    if has_media:
        mid_row.append(InlineKeyboardButton(text="📎 Tazama Picha/Faili", callback_data=f"s:media:{user_id}"))
    rows.append(mid_row)

    if status == "CLOSED":
        toggle = InlineKeyboardButton(text="🔓 Fungua Chat Tena", callback_data=f"s:topen:{user_id}")
    else:
        toggle = InlineKeyboardButton(text="🔒 Funga Chat", callback_data=f"s:tclose:{user_id}")
    ban_btn = InlineKeyboardButton(
        text="✅ Unban Mteja" if is_banned else "🚫 Ban Mteja",
        callback_data=f"b:chat_toggle:{user_id}",
    )
    rows.append([toggle, ban_btn] if is_owner else [toggle])
    inbox_btn = InlineKeyboardButton(text="📥 Rudi Inbox", callback_data="s:inbox:OPEN:0")
    if is_owner:
        rows.append([
            InlineKeyboardButton(text="🗑️ Futa Chat", callback_data=f"s:tdel:{user_id}"),
            inbox_btn,
        ])
    else:
        rows.append([inbox_btn])
    return InlineKeyboardMarkup(rows)


async def _render_inbox(db: Database, status_filter: str = "OPEN", page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    status_filter = "CLOSED" if status_filter == "CLOSED" else "OPEN"
    page = max(0, int(page))
    open_cnt = await db.count_support_threads("OPEN")
    closed_cnt = await db.count_support_threads("CLOSED")
    unread_cnt = await db.count_unread_support_threads()
    total = open_cnt if status_filter == "OPEN" else closed_cnt
    threads = await db.list_support_threads(status_filter, limit=INBOX_PAGE_SIZE, offset=page * INBOX_PAGE_SIZE)

    title = "💬 <b>Support Inbox — Mazungumzo Wazi</b>" if status_filter == "OPEN" else "🔒 <b>Support Inbox — Zilizofungwa</b>"
    if not threads:
        body = "<i>Hakuna mazungumzo kwenye orodha hii kwa sasa.</i>"
    else:
        lines = []
        for th in threads:
            uid = int(th["user_id"])
            name = (th.get("full_name") or "").strip() or f"User {uid}"
            uname = f" (@{th['username']})" if th.get("username") else ""
            unread = int(th.get("unread_count") or 0)
            badge = f"🔴 <b>{unread} mpya</b>" if unread > 0 else ("🔒" if status_filter == "CLOSED" else "🟢")
            prev = (th.get("last_preview") or "").replace("\n", " ")[:48]
            lines.append(f"{badge} <b>{esc(name)}</b>{esc(uname)}\n    <i>“{esc(prev)}”</i>")
        body = "\n".join(lines)

    header_note = f"🔴 Zisizosomwa: <b>{unread_cnt}</b> | 📬 Wazi: <b>{open_cnt}</b> | 🔒 Zilizofungwa: <b>{closed_cnt}</b>"
    text = f"{title}\n{header_note}\n\n{body}\n\n<i>Bonyeza jina la mteja hapo chini kufungua chat yake:</i>"
    return text, _inbox_kb(threads, status_filter, page, open_cnt, closed_cnt, total)


async def _render_customer_chat(db: Database, settings: Settings, user_id: int, is_owner: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    u = await db.get_user(user_id)
    thread = await db.get_support_thread(user_id)
    status = thread["status"] if thread else "OPEN"
    full_name = (u.get("full_name") if u else None) or f"User {user_id}"
    uname = f"@{u['username']}" if (u and u.get("username")) else "—"
    bal = await db.get_wallet_balance_usdt(user_id)
    orders = await db.get_user_orders(user_id, limit=3, include_hidden=True)
    if orders:
        ord_lines = []
        for o_i in orders:
            amt_s = (
                f"{int(o_i.get('expected_amount_tzs') or 0):,} TZS"
                if o_i.get("payment_method") in ("SELCOM_LIPA", "DALIPAY")
                else f"{o_i['expected_amount']} USDT"
            )
            ord_lines.append(
                f"• <code>#{esc(o_i['order_code'])}</code> {esc(o_i['product_name_snapshot'][:22])} ({esc(amt_s)} · {status_label(o_i['status'], 'sw')})"
            )
        ord_summary = "\n" + "\n".join(ord_lines)
    else:
        ord_summary = " <i>Hana oda bado</i>"

    msgs = await db.get_support_messages(user_id, limit=14)
    has_media = any(m.get("file_id") for m in msgs)
    is_banned = db.is_user_banned_fast(user_id)
    st_badge = ("🚫 BANNED | " if is_banned else "") + ("🔒 Imefungwa" if status == "CLOSED" else "🟢 Wazi")

    header = (
        f"💬 <b>Chat ya {esc(full_name)}</b> ({esc(uname)})\n"
        f"🆔 <code>{user_id}</code> | 👛 <code>{bal:.2f} USDT</code> | {st_badge}\n"
        f"📦 <b>Oda za Mwisho:</b>{ord_summary}\n"
        "────────────────────"
    )

    if not msgs:
        convo = "<i>Hakuna ujumbe kwenye chat hii bado.</i>"
    else:
        blocks = []
        for m in msgs:
            hm = _fmt_hm(m["created_at"], settings)
            who = f"👤 <b>{esc(full_name[:20])}</b>" if m["sender"] == "CUSTOMER" else "🛠️ <b>Wewe (Admin)</b>"
            tag = _media_label(m.get("msg_type") or "TEXT")
            body_txt = (m.get("text") or "").strip()[:800]
            if tag and body_txt:
                content = f"[{tag}] {esc(body_txt)}"
            elif tag:
                content = f"[{tag}]"
            else:
                content = esc(body_txt)
            blocks.append(f"{who} <i>({hm})</i>\n{content}")
        # Keep safely below Telegram's 4096 char limit (preserve latest messages)
        selected: list[str] = []
        total_len = len(header) + 60
        for blk in reversed(blocks):
            if total_len + len(blk) + 2 > 3850 and selected:
                break
            selected.append(blk)
            total_len += len(blk) + 2
        convo = "\n\n".join(reversed(selected))

    return f"{header}\n\n{convo}", _chat_kb(user_id, status, has_media, is_banned=is_banned, is_owner=is_owner)


async def _safe_edit_or_send(query, bot, chat_id: int, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except TelegramError:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def _rename_topic(bot, group_id: int, thread_id: int, title: str) -> None:
    try:
        await bot.edit_forum_topic(chat_id=group_id, message_thread_id=thread_id, name=title)
    except TelegramError:
        pass


async def _ensure_topic(bot, db: Database, group_id: int, user) -> tuple[int, bool]:
    existing = await db.get_support_topic(user.id, group_id)
    title_red = _topic_title("🔴", user.full_name, user.username, user.id)
    if existing:
        tid = int(existing)
        try:
            await bot.reopen_forum_topic(chat_id=group_id, message_thread_id=tid)
        except TelegramError:
            pass
        await _rename_topic(bot, group_id, tid, title_red)
        return tid, False

    topic = await bot.create_forum_topic(chat_id=group_id, name=title_red)
    thread_id = int(topic.message_thread_id)
    await db.upsert_support_topic(user.id, group_id, thread_id)
    return thread_id, True


async def _build_customer_card(db: Database, user_id: int, full_name: str | None = None, username: str | None = None) -> str:
    if not full_name and not username:
        u = await db.get_user(user_id)
        if u:
            full_name = u.get("full_name")
            username = u.get("username")
    bal = await db.get_wallet_balance_usdt(user_id)
    orders = await db.get_user_orders(user_id, limit=3, include_hidden=True)
    uname = f"@{username}" if username else "—"
    if orders:
        from app.selcom import order_amount_text
        ord_lines = "\n".join(
            f"• <code>#{esc(o['order_code'])}</code> — {esc(o['product_name_snapshot'])} "
            f"({esc(order_amount_text(o))} · {status_label(o['status'], 'en')})"
            for o in orders
        )
    else:
        ord_lines = "<i>No orders yet</i>"

    return (
        f"👤 <b>Customer:</b> {esc(full_name or 'Unknown')} ({esc(uname)})\n"
        f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
        f"👛 <b>Wallet:</b> <code>{bal:.2f} USDT</code>\n\n"
        f"📦 <b>Last 3 Orders:</b>\n{ord_lines}\n\n"
        "<i>Andika jibu hapa ndani kumjibu mteja moja kwa moja.</i>"
    )


async def _send_customer_card(bot, db: Database, group_id: int, thread_id: int, user) -> None:
    card = await _build_customer_card(db, user.id, user.full_name, user.username)
    try:
        await bot.send_message(
            chat_id=group_id,
            message_thread_id=thread_id,
            text=card,
            parse_mode=ParseMode.HTML,
            reply_markup=_topic_card_kb(user.id),
        )
    except TelegramError as exc:
        logger.warning("Could not send support header card: %s", exc)


async def support_inbox_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/inbox — quick admin shortcut straight into In-Bot Support Inbox."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE or not settings.is_operator(user.id):
        return
    context.user_data.pop("support_reply_uid", None)
    text, kb = await _render_inbox(db, "OPEN", 0)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def bind_support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, chat, msg = update.effective_user, update.effective_chat, update.effective_message
    if not user or not chat or not msg or user.id not in settings.admin_ids:
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return

    if context.args and context.args[0].lower() == "off":
        await db.set_setting("support_group_id", "")
        await record_audit(db, settings, user, "SUPPORT_GROUP_BIND", "OFF")
        await msg.reply_text("✅ Support Group imetenganishwa (sasa unatumia In-Bot Support Inbox).")
        return

    if chat.type != ChatType.SUPERGROUP or not getattr(chat, "is_forum", False):
        await msg.reply_text(
            "⚠️ Tuma <code>/bind_support</code> ndani ya <b>Group yenye Topics (Forum)</b>.\n\n"
            "Au tumia <b>In-Bot Support Inbox</b> moja kwa moja kwa kutuma <code>/inbox</code> au ndani ya <code>/admin</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await db.set_setting("support_group_id", str(chat.id))
    await record_audit(db, settings, user, "SUPPORT_GROUP_BIND", str(chat.id))
    await msg.reply_text(
        f"✅ <b>Live Support Forum Topics Imeunganishwa!</b>\nGroup ID: <code>{chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def send_customer_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return

    _ud = getattr(context, "user_data", None)
    if isinstance(_ud, dict) and isinstance(_ud.get("await"), dict) and _ud["await"].get("type") == "support_msg":
        _ud["await"]["ts"] = time.time()
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    msg_type, body_text, file_id = _extract_msg_payload(msg)
    if not body_text and not file_id:
        return
    thread = await db.add_support_message(
        user_id=user.id,
        sender="CUSTOMER",
        text=body_text,
        msg_type=msg_type,
        file_id=file_id,
    )
    unread_for_user = int(thread["unread_count"] or 1)
    total_unread = await db.count_unread_support_threads()
    group_id = await _get_support_group_id(db, settings)

    if not group_id:
        # Clean, zero-spam In-Bot Inbox notification: update 1 compact alert per customer in-place
        uname = f" (@{user.username})" if user.username else ""
        preview = (body_text or _media_label(msg_type) or "...").replace("\n", " ")[:120]
        alert_text = (
            f"🔴 <b>Ujumbe Mpya wa Msaada</b> ({unread_for_user} mpya)\n"
            f"👤 <b>{esc(user.full_name or 'Mteja')}</b>{esc(uname)} | <code>{user.id}</code>\n"
            f"<blockquote>{esc(preview)}</blockquote>"
        )
        alert_kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(text=f"📂 Fungua Chat ya {(user.full_name or 'Mteja')[:18]}", callback_data=f"s:chat:{user.id}")],
                [InlineKeyboardButton(text=f"📥 Support Inbox (🔴 {total_unread})", callback_data="s:inbox:OPEN:0")],
            ]
        )
        for aid in settings.operator_ids:
            key = (aid, user.id)
            prev_mid = _ACTIVE_ALERTS.get(key)
            updated = False
            if prev_mid:
                try:
                    await context.bot.edit_message_text(
                        chat_id=aid,
                        message_id=prev_mid,
                        text=alert_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=alert_kb,
                    )
                    updated = True
                except TelegramError:
                    _ACTIVE_ALERTS.pop(key, None)
            if not updated:
                try:
                    sent = await context.bot.send_message(
                        chat_id=aid,
                        text=alert_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=alert_kb,
                    )
                    if len(_ACTIVE_ALERTS) >= 500:
                        for _old_k in list(_ACTIVE_ALERTS.keys())[:100]:
                            _ACTIVE_ALERTS.pop(_old_k, None)
                    _ACTIVE_ALERTS[key] = sent.message_id
                except TelegramError:
                    pass
        await msg.reply_text(
            t("support_msg_sent", lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_support_done_kb(lang),
        )
        return

    # Forum Topics mode (still synced to DB inbox above)
    try:
        thread_id, is_new = await _ensure_topic(context.bot, db, group_id, user)
        if is_new:
            await _send_customer_card(context.bot, db, group_id, thread_id, user)
        try:
            await context.bot.copy_message(
                chat_id=group_id,
                message_thread_id=thread_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
            )
        except TelegramError as exc:
            if "thread not found" in str(exc).lower() or "topic" in str(exc).lower():
                await db.delete_support_topic(user.id)
                thread_id, _ = await _ensure_topic(context.bot, db, group_id, user)
                await _send_customer_card(context.bot, db, group_id, thread_id, user)
                await context.bot.copy_message(
                    chat_id=group_id,
                    message_thread_id=thread_id,
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
            else:
                raise
    except TelegramError as exc:
        logger.error("Failed to relay support message to group %s: %s", group_id, exc)
        clear_await(context)
        await msg.reply_text(
            t("support_bridge_error", lang, support=esc(settings.support_contact)),
            parse_mode=ParseMode.HTML,
        )
        return

    await msg.reply_text(
        t("support_msg_sent", lang),
        parse_mode=ParseMode.HTML,
        reply_markup=_support_done_kb(lang),
    )


async def send_admin_dm_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Relay admin reply from In-Bot Support Inbox to the selected customer and refresh chat view."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    uid = context.user_data.get("support_reply_uid")
    if not user or not msg or not uid:
        return

    target_uid = int(uid)
    u_lang = await db.get_user_lang(target_uid)
    msg_type, body_text, file_id = _extract_msg_payload(msg)
    if not body_text and not file_id:
        await msg.reply_text("⚠️ Tuma maandishi, picha, faili, sauti, au video.")
        return

    try:
        if target_uid < 0:
            pass
        elif msg_type == "TEXT":
            await context.bot.send_message(
                chat_id=target_uid,
                text=f"💬 <b>{t('support_reply_header', u_lang)}</b>\n\n{esc(body_text[:3800])}",
                parse_mode=ParseMode.HTML,
                reply_markup=_support_reply_btn(u_lang),
            )
        else:
            await context.bot.copy_message(
                chat_id=target_uid,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
                reply_markup=_support_reply_btn(u_lang),
            )
    except Forbidden:
        context.user_data.pop("support_reply_uid", None)
        await db.mark_user_blocked(target_uid, True)
        await msg.reply_text(
            f"⚠️ Mteja <code>{target_uid}</code> ame-block bot.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="📥 Rudi Inbox", callback_data="s:inbox:OPEN:0")]]
            ),
        )
        return
    except TelegramError as exc:
        await msg.reply_text(
            f"⚠️ Imeshindwa kutuma kwa mteja <code>{target_uid}</code> ({esc(str(exc))}).",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="📥 Rudi Inbox", callback_data="s:inbox:OPEN:0")]]
            ),
        )
        return

    context.user_data.pop("support_reply_uid", None)
    await db.add_support_message(
        user_id=target_uid,
        sender="ADMIN",
        text=body_text,
        msg_type=msg_type,
        file_id=file_id,
        admin_id=user.id,
    )
    for _op_id in settings.operator_ids:
        _ACTIVE_ALERTS.pop((_op_id, target_uid), None)
    await record_audit(db, settings, user, "SUPPORT_REPLY", str(target_uid), body_text[:80])
    chat_text, chat_kb = await _render_customer_chat(db, settings, target_uid, is_owner=settings.is_owner(user.id))
    await msg.reply_text(f"✅ <b>Jibu limetumwa!</b>\n\n{chat_text}", parse_mode=ParseMode.HTML, reply_markup=chat_kb)


async def support_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle all s:* callbacks (In-Bot Support Inbox, Customer Chat, Reply, Media, Close/Reopen, Forum Cards)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_operator(user.id):
        await query.answer("Admin/Staff only.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else user.id
    if action not in ("card", "close") and query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Use Support Inbox in private chat with the bot.", show_alert=True)
        return

    if action == "inbox":
        context.user_data.pop("support_reply_uid", None)
        status_filter = parts[2] if len(parts) > 2 else "OPEN"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        await query.answer()
        text, kb = await _render_inbox(db, status_filter, page)
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "dmcancel":
        uid = context.user_data.pop("support_reply_uid", None)
        await query.answer("Imeghairiwa")
        if uid:
            text, kb = await _render_customer_chat(db, settings, int(uid), is_owner=settings.is_owner(user.id))
            await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        else:
            text, kb = await _render_inbox(db, "OPEN", 0)
            await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    uid = None
    if len(parts) > 2:
        _p2 = parts[2].strip()
        if _p2.isdigit() or (_p2.startswith('-') and _p2[1:].isdigit()):
            uid = int(_p2) or None
    if not uid:
        await query.answer()
        return

    if action == "chat":
        context.user_data.pop("support_reply_uid", None)
        await db.mark_support_thread_read(uid)
        _ACTIVE_ALERTS.pop((user.id, uid), None)
        await query.answer()
        text, kb = await _render_customer_chat(db, settings, uid, is_owner=settings.is_owner(user.id))
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "qr":
        await query.answer()
        u_lang = await db.get_user_lang(uid)
        lang_tag = "Kiswahili 🇹🇿" if u_lang == "sw" else "English 🇬🇧"
        await _safe_edit_or_send(
            query,
            context.bot,
            chat_id,
            f"⚡ <b>Quick Replies — User <code>{uid}</code></b>\n"
            f"<i>Ujumbe utatumwa moja kwa moja kwa lugha ya mteja ({lang_tag}):</i>",
            _quick_replies_kb(uid),
        )
        return

    if action == "qrs":
        tkey = parts[3] if len(parts) > 3 else ""
        tpl = SUPPORT_QUICK_REPLIES.get(tkey)
        if not tpl:
            await query.answer("Template not found.", show_alert=True)
            return
        u_lang = await db.get_user_lang(uid)
        body_text = tpl[1] if u_lang == "sw" else tpl[2]
        try:
            if uid < 0:
                pass
            else:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"💬 <b>{t('support_reply_header', u_lang)}</b>\n\n{esc(body_text)}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_support_reply_btn(u_lang),
                )
        except Forbidden:
            await db.mark_user_blocked(uid, True)
            await query.answer("⚠️ Mteja ame-block bot.", show_alert=True)
            return
        except TelegramError as exc:
            await query.answer(f"⚠️ Imeshindwa kutuma: {str(exc)[:100]}", show_alert=True)
            return
        await db.add_support_message(
            user_id=uid, sender="ADMIN", text=body_text, msg_type="TEXT", admin_id=user.id
        )
        for _op_id in settings.operator_ids:
            _ACTIVE_ALERTS.pop((_op_id, uid), None)
        await record_audit(db, settings, user, "SUPPORT_QUICK_REPLY", str(uid), tkey)
        await query.answer("⚡ Jibu limetumwa!")
        text, kb = await _render_customer_chat(db, settings, uid, is_owner=settings.is_owner(user.id))
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "dmreply":
        from app.handlers.admin import clear_all_admin_states
        clear_all_admin_states(context)
        context.user_data["support_reply_uid"] = uid
        await db.mark_support_thread_read(uid)
        _ACTIVE_ALERTS.pop((user.id, uid), None)
        await query.answer()
        u = await db.get_user(uid)
        name = (u.get("full_name") if u else None) or f"User {uid}"
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(text="⬅️ Rudi Chat", callback_data=f"s:chat:{uid}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data="s:dmcancel"),
                ]
            ]
        )
        await context.bot.send_message(
            chat_id=user.id,
            text=f"✍️ <b>Andika jibu lako (au tuma picha/faili) kwa {esc(name)}</b> (<code>{uid}</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if action == "media":
        msgs = await db.get_support_messages(uid, limit=20)
        media = [m for m in msgs if m.get("file_id")][-5:]
        if not media:
            await query.answer("Hakuna picha/faili kwenye chat hii.", show_alert=True)
            return
        await query.answer(f"Inatuma faili {len(media)}...")
        for m in media:
            who = "Mteja" if m["sender"] == "CUSTOMER" else "Admin"
            hm = _fmt_hm(m["created_at"], settings)
            cap = f"{who} ({hm})" + (f": {m['text']}" if m.get("text") else "")
            try:
                mt = m.get("msg_type")
                if mt == "PHOTO":
                    await context.bot.send_photo(chat_id=chat_id, photo=m["file_id"], caption=cap[:1000])
                elif mt == "DOCUMENT":
                    await context.bot.send_document(chat_id=chat_id, document=m["file_id"], caption=cap[:1000])
                elif mt == "VOICE":
                    await context.bot.send_voice(chat_id=chat_id, voice=m["file_id"], caption=cap[:1000])
                elif mt == "VIDEO":
                    await context.bot.send_video(chat_id=chat_id, video=m["file_id"], caption=cap[:1000])
            except TelegramError:
                pass
        return

    if action == "tclose":
        context.user_data.pop("support_reply_uid", None)
        await db.set_support_thread_status(uid, "CLOSED")
        await record_audit(db, settings, user, "SUPPORT_CLOSE", str(uid))
        for _op_id in settings.operator_ids:
            _ACTIVE_ALERTS.pop((_op_id, uid), None)
        u_lang = await db.get_user_lang(uid)
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=t("support_ticket_closed", u_lang),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        await query.answer("🔒 Chat imefungwa")
        text, kb = await _render_inbox(db, "OPEN", 0)
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "topen":
        await db.set_support_thread_status(uid, "OPEN")
        await query.answer("🔓 Chat imefunguliwa tena")
        text, kb = await _render_customer_chat(db, settings, uid, is_owner=settings.is_owner(user.id))
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "tdel":
        if not settings.is_owner(user.id):
            await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
            return
        await query.answer()
        u_rec = await db.get_user(uid)
        u_name = esc((u_rec.get("full_name") if u_rec else "") or f"User {uid}")
        confirm_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(text="✅ Ndiyo, Futa Kabisa", callback_data=f"s:tdelok:{uid}"),
                InlineKeyboardButton(text="❌ Hapana, Rudi", callback_data=f"s:chat:{uid}"),
            ]
        ])
        await _safe_edit_or_send(
            query,
            context.bot,
            chat_id,
            f"⚠️ <b>Futa Chat ya {u_name}?</b>\n\n"
            f"<blockquote>Meseji zote za support za mteja <code>{uid}</code> zitafutwa kabisa kwenye database. "
            "Mteja akiandika tena baadaye, chat mpya itafunguka.</blockquote>",
            confirm_kb,
        )
        return

    if action == "tdelok":
        if not settings.is_owner(user.id):
            await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
            return
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        if context.user_data.get("support_reply_uid") == uid:
            context.user_data.pop("support_reply_uid", None)
        for _op_id in settings.operator_ids:
            _ACTIVE_ALERTS.pop((_op_id, uid), None)
        _gid_del = await _get_support_group_id(db, settings)
        if _gid_del:
            _tid_del = await db.get_support_topic(uid, _gid_del)
            if _tid_del:
                try:
                    await context.bot.close_forum_topic(chat_id=_gid_del, message_thread_id=int(_tid_del))
                except TelegramError:
                    pass
        deleted = await db.delete_support_thread(uid)
        if deleted:
            await record_audit(db, settings, user, "SUPPORT_DELETE", str(uid))
        await query.answer("🗑️ Chat imefutwa kabisa" if deleted else "Chat tayari haipo")
        text, kb = await _render_inbox(db, "OPEN", 0)
        await _safe_edit_or_send(query, context.bot, chat_id, text, kb)
        return

    if action == "card":
        await query.answer("🔄 Updated")
        card = await _build_customer_card(db, uid)
        try:
            await query.edit_message_text(card, parse_mode=ParseMode.HTML, reply_markup=_topic_card_kb(uid))
        except TelegramError:
            pass
        return

    if action == "close":
        await db.set_support_thread_status(uid, "CLOSED")
        await record_audit(db, settings, user, "SUPPORT_CLOSE", str(uid), "Forum Topic")
        group_id = await _get_support_group_id(db, settings)
        msg = query.message
        thread_id = msg.message_thread_id if msg else None
        if group_id and thread_id:
            u = await db.get_user(uid)
            await _rename_topic(
                context.bot,
                group_id,
                thread_id,
                _topic_title("🔒", u.get("full_name") if u else None, u.get("username") if u else None, uid),
            )
            try:
                await context.bot.close_forum_topic(chat_id=group_id, message_thread_id=thread_id)
            except TelegramError:
                pass
        u_lang = await db.get_user_lang(uid)
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=t("support_ticket_closed", u_lang),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        await query.answer("🔒 Ticket imefungwa")
        return


async def support_group_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    msg = update.effective_message
    chat = update.effective_chat
    sender = update.effective_user

    if not msg or not chat or not sender or sender.is_bot:
        return
    if not settings.is_operator(sender.id):
        return
    group_id = await _get_support_group_id(db, settings)
    if not group_id or chat.id != group_id:
        return

    thread_id = msg.message_thread_id
    if not thread_id:
        return

    target_uid = await db.get_user_by_support_thread(chat.id, int(thread_id))
    if not target_uid:
        return

    u = await db.get_user(target_uid)
    full_name = u.get("full_name") if u else None
    username = u.get("username") if u else None

    text = (msg.text or "").strip()
    if text.lower().startswith("/close"):
        await db.set_support_thread_status(target_uid, "CLOSED")
        await record_audit(db, settings, sender, "SUPPORT_CLOSE", str(target_uid), "Forum Topic")
        await _rename_topic(context.bot, chat.id, thread_id, _topic_title("🔒", full_name, username, target_uid))
        try:
            await context.bot.close_forum_topic(chat_id=chat.id, message_thread_id=thread_id)
        except TelegramError:
            pass
        u_lang = await db.get_user_lang(target_uid)
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=t("support_ticket_closed", u_lang),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        try:
            await msg.reply_text("🔒 Ticket imefungwa na mteja amejulishwa.")
        except TelegramError:
            pass
        return

    if text.startswith("/"):
        return

    u_lang = await db.get_user_lang(target_uid)
    msg_type, body_text, file_id = _extract_msg_payload(msg)
    if not body_text and not file_id:
        return
    try:
        if msg_type == "TEXT":
            await context.bot.send_message(
                chat_id=target_uid,
                text=f"💬 <b>{t('support_reply_header', u_lang)}</b>\n\n{esc(body_text[:3800])}",
                parse_mode=ParseMode.HTML,
                reply_markup=_support_reply_btn(u_lang),
            )
        else:
            await context.bot.copy_message(
                chat_id=target_uid,
                from_chat_id=chat.id,
                message_id=msg.message_id,
                reply_markup=_support_reply_btn(u_lang),
            )
        await db.add_support_message(
            user_id=target_uid,
            sender="ADMIN",
            text=body_text,
            msg_type=msg_type,
            file_id=file_id,
            admin_id=sender.id,
        )
        await record_audit(db, settings, sender, "SUPPORT_REPLY", str(target_uid), body_text[:80])
        await _rename_topic(context.bot, chat.id, thread_id, _topic_title("🟢", full_name, username, target_uid))
    except Forbidden:
        await db.mark_user_blocked(target_uid, True)
        try:
            await msg.reply_text(f"⚠️ Mteja <code>{target_uid}</code> ame-block bot.", parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
    except TelegramError as exc:
        logger.warning("Could not deliver support reply to user %s: %s", target_uid, exc)
        try:
            await msg.reply_text(f"⚠️ Imeshindwa kumfikia mteja ({exc}).")
        except TelegramError:
            pass
