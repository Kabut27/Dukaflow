from __future__ import annotations

import asyncio
import logging
import math
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.locales import esc
from app.selcom import SELCOM, order_amount_text

logger = logging.getLogger(__name__)

SEGMENTS = {
    "ALL": "📢 Watumiaji Wote",
    "BUYERS": "🛒 Wanunuzi Pekee",
    "SW": "🇹🇿 Kiswahili (SW)",
    "EN": "🇬🇧 English (EN)",
}

_BG_TASKS: set[asyncio.Task] = set()


def _bc_state(bot_data: dict) -> dict:
    st = bot_data.get("_broadcast_runtime")
    if st is None:
        st = {"lock": asyncio.Lock(), "running": False}
        bot_data["_broadcast_runtime"] = st
    return st


def _bc_home_kb(counts: dict[str, int], nudge_on: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=f"📢 Wote ({counts['ALL']})", callback_data="bc:seg:ALL")],
            [InlineKeyboardButton(text=f"🛒 Wanunuzi Pekee ({counts['BUYERS']})", callback_data="bc:seg:BUYERS")],
            [
                InlineKeyboardButton(text=f"🇹🇿 SW ({counts['SW']})", callback_data="bc:seg:SW"),
                InlineKeyboardButton(text=f"🇬🇧 EN ({counts['EN']})", callback_data="bc:seg:EN"),
            ],
            [
                InlineKeyboardButton(
                    text="🔔 Auto-Nudge (10-15m): ON" if nudge_on else "🔕 Auto-Nudge (10-15m): OFF",
                    callback_data="bc:nudge",
                )
            ],
            [InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")],
        ]
    )


async def _render_bc_home(db: Database) -> tuple[str, InlineKeyboardMarkup]:
    counts = await db.get_broadcast_counts()
    nudge_on = (await db.get_setting("abandoned_nudge", "1")) == "1"
    text = (
        "📢 <b>Targeted Broadcast &amp; Auto-Nudge</b>\n\n"
        "<blockquote>"
        f"👥 <b>Wote (Active):</b> {counts['ALL']}\n"
        f"🛒 <b>Wanunuzi:</b> {counts['BUYERS']}\n"
        f"🇹🇿 <b>Kiswahili:</b> {counts['SW']} | 🇬🇧 <b>English:</b> {counts['EN']}\n\n"
        f"🔔 <b>Abandoned Order Nudge (10–15 min):</b> {'<b>IMEWASHWA (ON)</b>' if nudge_on else '<b>IMEZIMWA (OFF)</b>'}"
        "</blockquote>\n"
        "Chagua kundi la kutumia tangazo hapa chini (waliofungiwa/banned hawatafikiwa):"
    )
    return text, _bc_home_kb(counts, nudge_on)


async def _safe_edit(query, bot, chat_id: int, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except TelegramError:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/broadcast — Owner-only targeted broadcast menu."""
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
    text, kb = await _render_bc_home(db)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def _build_bc_cta_kb(cta_target: str = "", cta_label: str = "") -> InlineKeyboardMarkup | None:
    tgt = (cta_target or "").strip()
    if not tgt or tgt == "none":
        return None
    from app.button_style import InlineKeyboardMarkup as _BM, make_button as _bmb
    lbl = (cta_label or "").strip()
    if tgt == "shop":
        return _BM([[_bmb(lbl or "🛍️ Fungua Duka / Open Store", "m:shop", "success")]])
    if tgt.isdigit():
        return _BM([[_bmb(lbl or "🛒 Nunua Sasa / Buy Now", f"p:v:{tgt}", "success")]])
    return None


def _render_bc_confirm(st: dict, target_cnt: int) -> tuple[str, InlineKeyboardMarkup]:
    from app.button_style import InlineKeyboardButton as _BB, InlineKeyboardMarkup as _BM, make_button as _bmb
    segment = st.get("segment", "ALL")
    cta_tgt = str(st.get("cta_target") or "none")
    cta_lbl = str(st.get("cta_label") or "")
    btn_line = (
        f"🔘 <b>Kitufe:</b> <b>{esc(cta_lbl)}</b>\n"
        if cta_tgt != "none" and cta_lbl
        else "🔘 <b>Kitufe:</b> <i>Hakuna (Tangazo la kawaida)</i>\n"
    )
    kb = _BM(
        [
            [_bmb(f"🚀 Tuma Sasa ({target_cnt} watumiaji)", "bc:go", "success")],
            [_BB(text=("🔄 Badili / Ondoa Kitufe" if cta_tgt != "none" else "🛒 Weka Kitufe cha Nunua Sasa"), callback_data="bc:btn_pick")],
            [_BB(text="❌ Ghairi", callback_data="bc:cancel")],
        ]
    )
    txt = (
        "📋 <b>Thibitisha Broadcast</b>\n\n"
        "<blockquote>"
        f"🎯 <b>Kundi:</b> {esc(SEGMENTS.get(segment, segment))}\n"
        f"👥 <b>Idadi ya Walengwa:</b> <b>{target_cnt}</b>\n"
        f"{btn_line}\n"
        "Ujumbe ulioandika/kutuma hapo juu utatumwa kama ulivyo (pamoja na picha/caption/format)."
        "</blockquote>"
    )
    return txt, kb


async def _run_broadcast_task(
    bot,
    db: Database,
    settings: Settings,
    actor,
    segment: str,
    from_chat_id: int,
    src_message_id: int,
    status_chat_id: int,
    status_message_id: int,
    bc_state: dict,
    cta_target: str = "",
    cta_label: str = "",
) -> None:
    try:
        async with bc_state["lock"]:
            recipients = await db.get_broadcast_recipients(segment)
            total = len(recipients)
            sent = 0
            failed = 0
            blocked = 0
            aborted_note = ""
            _cta_kb = _build_bc_cta_kb(cta_target, cta_label)
            _cp_kw = {"reply_markup": _cta_kb} if _cta_kb is not None else {}
            for idx, uid in enumerate(recipients, start=1):
                delivered_u = False
                aborted = False
                for _att in range(3):
                    try:
                        await bot.copy_message(
                            chat_id=uid,
                            from_chat_id=from_chat_id,
                            message_id=src_message_id,
                            **_cp_kw,
                        )
                        sent += 1
                        delivered_u = True
                        break
                    except RetryAfter as exc:
                        ra = getattr(exc, "retry_after", 2)
                        ra_s = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
                        await asyncio.sleep(max(1.0, min(ra_s + 0.5, 60.0)))
                        continue
                    except Forbidden:
                        blocked += 1
                        failed += 1
                        await db.mark_user_blocked(uid, True)
                        delivered_u = True
                        break
                    except BadRequest as exc:
                        low_err = str(exc).lower()
                        if "message to copy not found" in low_err or "message_id_invalid" in low_err:
                            aborted_note = "\n⚠️ <b>Imesimamishwa:</b> Ujumbe wa chanzo umefutwa."
                            aborted = True
                            break
                        if "chat not found" in low_err or "user is deactivated" in low_err:
                            blocked += 1
                            await db.mark_user_blocked(uid, True)
                        failed += 1
                        delivered_u = True
                        break
                    except TelegramError:
                        failed += 1
                        delivered_u = True
                        break
                if aborted:
                    break
                if not delivered_u:
                    failed += 1

                # ~18-20 msg/sec max to stay well within Telegram global rate limits
                await asyncio.sleep(0.05)

                if total >= 25 and idx % 25 == 0 and idx < total:
                    try:
                        await bot.edit_message_text(
                            chat_id=status_chat_id,
                            message_id=status_message_id,
                            text=(
                                f"⏳ <b>Inatuma Broadcast ({esc(SEGMENTS.get(segment, segment))})...</b>\n\n"
                                f"Maendeleo: <b>{idx}/{total}</b>\n"
                                f"✅ Zimefika: <b>{sent}</b> | ❌ Zimeshindikana: <b>{failed}</b>"
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    except TelegramError:
                        pass

            await record_audit(
                db,
                settings,
                actor,
                "BROADCAST_SENT",
                segment,
                f"total={total} sent={sent} failed={failed} blocked={blocked}",
            )
            title = "⚠️ <b>Broadcast Imesimamishwa</b>" if aborted_note else "✅ <b>Broadcast Imekamilika!</b>"
            done_text = (
                f"{title}\n\n"
                f"<blockquote>"
                f"🎯 <b>Kundi:</b> {esc(SEGMENTS.get(segment, segment))}\n"
                f"👥 <b>Walengwa:</b> {total}\n"
                f"✅ <b>Zimefika:</b> {sent}\n"
                f"🚫 <b>Walioblock (watarukwa ijayo):</b> {blocked}\n"
                f"❌ <b>Zingine zilizoshindikana:</b> {max(0, failed - blocked)}"
                f"{aborted_note}"
                f"</blockquote>"
            )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")]])
            try:
                await bot.edit_message_text(
                    chat_id=status_chat_id,
                    message_id=status_message_id,
                    text=done_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            except TelegramError:
                try:
                    await bot.send_message(chat_id=status_chat_id, text=done_text, parse_mode=ParseMode.HTML, reply_markup=kb)
                except TelegramError:
                    pass
    except Exception as exc:
        logger.exception("Broadcast task crashed: %s", exc)
        try:
            await bot.edit_message_text(
                chat_id=status_chat_id,
                message_id=status_message_id,
                text=f"❌ <b>Broadcast imesimama ghafla:</b> <code>{esc(str(exc)[:120])}</code>",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
    finally:
        bc_state["running"] = False

async def handle_broadcast_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture Owner's broadcast message (text/photo/video/document) and show confirmation."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not settings.is_owner(user.id):
        return
    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return

    st = context.user_data.get("broadcast_state")
    if not isinstance(st, dict) or st.get("step") != "compose":
        context.user_data.pop("broadcast_state", None)
        return

    segment = st.get("segment", "ALL")
    counts = await db.get_broadcast_counts()
    target_cnt = int(counts.get(segment, 0))
    if target_cnt <= 0:
        context.user_data.pop("broadcast_state", None)
        await msg.reply_text("⚠️ Hakuna watumiaji kwenye kundi hili kwa sasa.")
        return

    st_new = {
        "step": "confirm",
        "segment": segment,
        "from_chat_id": msg.chat_id,
        "src_message_id": msg.message_id,
        "target_cnt": target_cnt,
        "cta_target": "none",
        "cta_label": "",
    }
    context.user_data["broadcast_state"] = st_new
    c_txt, c_kb = _render_bc_confirm(st_new, target_cnt)
    await msg.reply_text(c_txt, parse_mode=ParseMode.HTML, reply_markup=c_kb)


async def broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        await query.answer("Use Broadcast in private chat.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else user.id

    if action in ("home", "cancel"):
        context.user_data.pop("broadcast_state", None)
        await query.answer("Imeghairiwa" if action == "cancel" else None)
        text, kb = await _render_bc_home(db)
        await _safe_edit(query, context.bot, chat_id, text, kb)
        return

    if action == "nudge":
        cur_on = (await db.get_setting("abandoned_nudge", "1")) == "1"
        new_on = not cur_on
        await db.set_setting("abandoned_nudge", "1" if new_on else "0")
        await record_audit(db, settings, user, "NUDGE_TOGGLE", "abandoned_nudge", "ON" if new_on else "OFF")
        await query.answer("🔔 Auto-Nudge: ON" if new_on else "🔕 Auto-Nudge: OFF")
        text, kb = await _render_bc_home(db)
        await _safe_edit(query, context.bot, chat_id, text, kb)
        return

    if action == "seg":
        segment = parts[2] if len(parts) > 2 else "ALL"
        if segment not in SEGMENTS:
            await query.answer()
            return
        counts = await db.get_broadcast_counts()
        cnt = int(counts.get(segment, 0))
        if cnt <= 0:
            await query.answer("⚠️ Hakuna mtumiaji kwenye kundi hili.", show_alert=True)
            return
        from app.handlers.admin import clear_all_admin_states
        clear_all_admin_states(context)
        context.user_data["broadcast_state"] = {"step": "compose", "segment": segment}
        await query.answer()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi", callback_data="bc:cancel")]])
        await _safe_edit(
            query,
            context.bot,
            chat_id,
            f"✍️ <b>Andika Tangazo — {esc(SEGMENTS[segment])} ({cnt})</b>\n\n"
            "<blockquote>"
            "Tuma ujumbe wako sasa: unaweza kutuma <b>maandishi</b>, <b>picha yenye maelezo</b>, "
            "<b>video</b>, au <b>faili</b>.\n\n"
            "Baada ya kutuma utaona kitufe cha kuthibitisha kabla tangazo halijaenda kwa wateja."
            "</blockquote>",
            kb,
        )
        return

    if action == "btn_pick":
        st = context.user_data.get("broadcast_state")
        if not isinstance(st, dict) or st.get("step") != "confirm":
            await query.answer("⚠️ Hakuna tangazo lililo tayari.", show_alert=True)
            return
        await query.answer()
        prods = await db.list_products(include_inactive=False)
        rows_b = [
            [InlineKeyboardButton(text="🚫 Bila Kitufe (Tangazo la kawaida)", callback_data="bc:btn:none")],
            [InlineKeyboardButton(text="🛍️ Kitufe: Fungua Duka Zima", callback_data="bc:btn:shop")],
        ]
        from app.selcom import compute_tzs_amount, fmt_tzs
        _bc_rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        _bc_tzs_ov = await db.get_all_settings_prefix("tzs_price:")
        for p in prods[:15]:
            if p.get("local_price_only"):
                _rfx = _bc_tzs_ov.get(f"tzs_price:{p['id']}", "")
                _fx = int(_rfx) if _rfx.isdigit() and int(_rfx) > 0 else None
                _tv = compute_tzs_amount(p["price_usdt"], _bc_rate, _fx)
                _ptxt = f"{fmt_tzs(_tv)} TZS"
            else:
                _ptxt = f"${p['price_usdt']}"
            rows_b.append([
                InlineKeyboardButton(
                    text=f"🛒 {p['name_en'][:24]} ({_ptxt})",
                    callback_data=f"bc:btn:{p['id']}",
                )
            ])
        rows_b.append([InlineKeyboardButton(text="⬅️ Rudi Kwenye Uthibitisho", callback_data="bc:btn_back")])
        await _safe_edit(
            query,
            context.bot,
            chat_id,
            "🛒 <b>Chagua Kitufe cha 'Nunua Sasa' Chini ya Tangazo</b>\n\n"
            "<blockquote>Mteja akibonyeza kitufe hiki ndani ya chat, atafunguliwa moja kwa moja bidhaa au duka bila kuandika chochote:</blockquote>",
            InlineKeyboardMarkup(rows_b),
        )
        return

    if action == "btn":
        st = context.user_data.get("broadcast_state")
        if not isinstance(st, dict) or st.get("step") != "confirm":
            await query.answer("⚠️ Hakuna tangazo lililo tayari.", show_alert=True)
            return
        tgt = parts[2] if len(parts) > 2 else "none"
        if tgt == "none":
            st["cta_target"] = "none"
            st["cta_label"] = ""
        elif tgt == "shop":
            st["cta_target"] = "shop"
            st["cta_label"] = "🛍️ Fungua Duka / Open Store"
        elif tgt.isdigit():
            pr = await db.get_product(int(tgt))
            if not pr:
                await query.answer("Bidhaa haikupatikana.", show_alert=True)
                return
            st["cta_target"] = str(pr["id"])
            if pr.get("local_price_only"):
                from app.selcom import compute_tzs_amount, fmt_tzs
                _b_rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
                _b_fx = await db.get_product_tzs_price(int(pr["id"]))
                _b_tzs = compute_tzs_amount(pr["price_usdt"], _b_rate, _b_fx)
                _b_name = (pr.get("name_sw") or pr["name_en"])[:20]
                st["cta_label"] = f"🛒 Nunua {_b_name} ({fmt_tzs(_b_tzs)} TZS)"
            else:
                st["cta_label"] = f"🛒 Nunua {pr['name_en'][:22]} (${pr['price_usdt']})"
        else:
            await query.answer()
            return
        await query.answer("✅ Kitufe kimewekwa!")
        c_txt, c_kb = _render_bc_confirm(st, int(st.get("target_cnt") or 0))
        await _safe_edit(query, context.bot, chat_id, c_txt, c_kb)
        return

    if action == "btn_back":
        st = context.user_data.get("broadcast_state")
        if not isinstance(st, dict) or st.get("step") != "confirm":
            await query.answer()
            return
        await query.answer()
        c_txt, c_kb = _render_bc_confirm(st, int(st.get("target_cnt") or 0))
        await _safe_edit(query, context.bot, chat_id, c_txt, c_kb)
        return

    if action == "go":
        bc_rt = _bc_state(context.application.bot_data)
        if bc_rt["running"] or bc_rt["lock"].locked():
            await query.answer("⏳ Kuna broadcast nyingine inaendelea. Subiri ikamilike.", show_alert=True)
            return
        st = context.user_data.pop("broadcast_state", None)
        if not isinstance(st, dict) or st.get("step") != "confirm":
            await query.answer("⚠️ Hakuna tangazo lililo tayari. Anza upya.", show_alert=True)
            return
        await query.answer("🚀 Broadcast imeanza!")
        segment = st["segment"]
        status_text = f"🚀 <b>Inaanza kutuma Broadcast ({esc(SEGMENTS.get(segment, segment))})...</b>"
        try:
            await query.edit_message_text(status_text, parse_mode=ParseMode.HTML)
            status_mid = query.message.message_id
        except TelegramError:
            sent = await context.bot.send_message(chat_id=chat_id, text=status_text, parse_mode=ParseMode.HTML)
            status_mid = sent.message_id

        bc_rt["running"] = True
        _task = asyncio.create_task(
            _run_broadcast_task(
                bot=context.bot,
                db=db,
                settings=settings,
                actor=user,
                segment=segment,
                from_chat_id=int(st["from_chat_id"]),
                src_message_id=int(st["src_message_id"]),
                status_chat_id=chat_id,
                status_message_id=status_mid,
                bc_state=bc_rt,
                cta_target=str(st.get("cta_target") or ""),
                cta_label=str(st.get("cta_label") or ""),
            )
        )
        _BG_TASKS.add(_task)
        _task.add_done_callback(_BG_TASKS.discard)
        return

    await query.answer()


def _nudge_kb(order: dict, lang: str) -> InlineKeyboardMarkup:
    oid = int(order["id"])
    method = order.get("payment_method") or ""
    sw = lang == "sw"
    rows: list[list[InlineKeyboardButton]] = []
    if method == "DALIPAY":
        if order.get("dalipay_uuid") and str(order.get("dalipay_status") or "").lower() == "processing":
            rows.append([InlineKeyboardButton(text="🔄 Angalia Hali ya Malipo" if sw else "🔄 Check Payment Status", callback_data=f"o:chk:{oid}")])
        else:
            rows.append([InlineKeyboardButton(text="📲 Chagua Mtandao / Lipa Sasa" if sw else "📲 Choose Network & Pay", callback_data=f"o:dpretry:{oid}")])
    elif method == SELCOM:
        rows.append([InlineKeyboardButton(text="📩 Tuma SMS ya Selcom" if sw else "📩 Send Selcom SMS", callback_data=f"o:prf:{oid}")])
    elif method == "BEP20":
        rows.append([InlineKeyboardButton(text="🔑 Weka TxID" if sw else "🔑 Submit TxID", callback_data=f"o:sub:{oid}")])
        rows.append([InlineKeyboardButton(text="✅ Hakiki Malipo" if sw else "✅ Verify Payment", callback_data=f"o:chk:{oid}")])
    elif method == "BINANCE_PAY":
        rows.append([InlineKeyboardButton(text="🧾 Wasilisha Order ID" if sw else "🧾 Submit Order ID", callback_data=f"o:poid:{oid}")])
        rows.append([InlineKeyboardButton(text="✅ Hakiki Malipo" if sw else "✅ Verify Payment", callback_data=f"o:chk:{oid}")])
    else:
        rows.append([InlineKeyboardButton(text="✅ Hakiki Malipo" if sw else "✅ Verify Payment", callback_data=f"o:chk:{oid}")])
    rows.append(
        [
            InlineKeyboardButton(text="💬 Msaada" if sw else "💬 Support", callback_data="m:help"),
            InlineKeyboardButton(text="❌ Ghairi Oda" if sw else "❌ Cancel Order", callback_data=f"o:can:{oid}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def abandoned_order_nudge_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 60s: send strictly ONE reminder per PENDING order (10–15 min window) with no payment/proof/SMS."""
    bd = context.application.bot_data
    db: Database | None = bd.get("db")
    if not db:
        return
    if (await db.get_setting("abandoned_nudge", "1")) != "1":
        return
    if (await db.get_setting("locked", "0")) == "1":
        return

    orders = await db.get_abandoned_orders_to_nudge(min_age_seconds=600, min_remaining_seconds=60, max_age_seconds=900)
    if not orders:
        return

    now = int(time.time())
    for o in orders:
        oid = int(o["id"])
        # Atomically claim PENDING order before nudging so paid/cancelled orders are never nudged
        if not await db.mark_order_nudged(oid):
            continue
        lang = o.get("lang") or "en"
        mins_left = max(1, math.ceil((int(o["expires_at"]) - now) / 60))
        amt = esc(order_amount_text(o))
        plan = esc(o["product_name_snapshot"])
        code = esc(o["order_code"])
        if lang == "sw":
            txt = (
                f"⏰ <b>Ukumbusho wa Oda #{code}</b>\n\n"
                f"<blockquote>"
                f"📦 <b>Kifurushi:</b> {plan}\n"
                f"💰 <b>Kiasi:</b> <code>{amt}</code>\n"
                f"⏳ <b>Muda uliobaki:</b> ~dakika {mins_left}"
                f"</blockquote>\n\n"
                "Oda yako bado inasubiri malipo. Kama umeshalipa au unahitaji kukamilisha sasa, tumia vitufe hapa chini 👇"
            )
        else:
            txt = (
                f"⏰ <b>Order Reminder #{code}</b>\n\n"
                f"<blockquote>"
                f"📦 <b>Plan:</b> {plan}\n"
                f"💰 <b>Amount:</b> <code>{amt}</code>\n"
                f"⏳ <b>Time left:</b> ~{mins_left} min"
                f"</blockquote>\n\n"
                "Your order is still awaiting payment. Ready to complete or already paid? Tap a button below 👇"
            )
        try:
            await context.bot.send_message(
                chat_id=int(o["chat_id"]),
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=_nudge_kb(o, lang),
            )
        except Forbidden:
            await db.mark_user_blocked(int(o["user_id"]), True)
        except TelegramError as exc:
            logger.debug("Nudge send failed for order %s: %s", oid, exc)
