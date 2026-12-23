"""Self-Service Wallet Top-Up handlers (Binance Pay Note/Order ID, BEP20, Selcom Lipa)."""
from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
from app.config import Settings
from app.database import Database, ManualApprovalLimit, OrderLimitReached
from app.guards import on_cooldown, send_with_retry, untrack_ui_msg
from app.handlers.audit import record_audit
from app.handlers.states import clear_await, set_await
from app.keyboards import cancel_await_kb, wallet_kb
from app.locales import esc, method_label, t
from app.qr_utils import generate_qr_png
from app.selcom import SELCOM, admin_label, compute_tzs_amount, fmt_tzs
from app.txid import extract_pay_order_id, extract_txid, pay_key
from app.verifier import PaymentVerifier

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


def _arg_int(data: str, idx: int) -> int | None:
    try:
        v = int(data.split(":")[idx])
    except (IndexError, ValueError):
        return None
    return v if v > 0 else None


def _fmt_utc_hm(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%H:%M")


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


def _amount_picker_kb(lang: str) -> InlineKeyboardMarkup:
    sw = lang == "sw"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(text="💵 $5 USDT", callback_data="wt:amt:500"),
            InlineKeyboardButton(text="💵 $10 USDT", callback_data="wt:amt:1000"),
        ],
        [
            InlineKeyboardButton(text="💵 $20 USDT", callback_data="wt:amt:2000"),
            InlineKeyboardButton(text="💵 $50 USDT", callback_data="wt:amt:5000"),
        ],
        [InlineKeyboardButton(text=("✏️ Kiasi Kingine ($1–$500)" if sw else "✏️ Custom Amount ($1–$500)"), callback_data="wt:cust")],
        [InlineKeyboardButton(text=("⬅️ Wallet Yangu" if sw else "⬅️ My Wallet"), callback_data="m:wal")],
    ])


def _topup_methods_kb(cents: int, methods: list[str], lang: str) -> InlineKeyboardMarkup:
    icons = {"BINANCE_PAY": "💛", "BEP20": "🟡", "SELCOM_LIPA": "🇹🇿", "DALIPAY": "🇹🇿"}
    rows = [
        [InlineKeyboardButton(text=f"{icons.get(m, '💳')} {method_label(m, lang)}", callback_data=f"wt:new:{cents}:{m}")]
        for m in methods
    ]
    rows.append([InlineKeyboardButton(text=("⬅️ Badili Kiasi" if lang == "sw" else "⬅️ Change Amount"), callback_data="m:wtop")])
    return InlineKeyboardMarkup(rows)


def _topup_payment_kb(topup_id: int, lang: str, method: str, has_selcom_qr: bool = False, dalipay_pushed: bool = False) -> InlineKeyboardMarkup:
    sw = lang == "sw"
    rows: list[list[InlineKeyboardButton]] = []
    if method == "DALIPAY":
        if dalipay_pushed:
            rows.append([InlineKeyboardButton(text=("🔄 Angalia Hali ya Malipo" if sw else "🔄 Check Payment Status"), callback_data=f"wt:chk:{topup_id}")])
            rows.append([InlineKeyboardButton(text=("📲 Tuma USSD Push Tena" if sw else "📲 Retry USSD Push"), callback_data=f"wt:dpretry:{topup_id}")])
            rows.append([InlineKeyboardButton(text=("❌ Ghairi Top-Up" if sw else "❌ Cancel Top-Up"), callback_data=f"wt:can:{topup_id}")])
            return InlineKeyboardMarkup(rows)
        rows.append([
            InlineKeyboardButton(text="🔴 M-Pesa", callback_data=f"wt:dpnet:{topup_id}:Mpesa"),
            InlineKeyboardButton(text="🔵 Mixx by Yas", callback_data=f"wt:dpnet:{topup_id}:Tigo"),
        ])
        rows.append([
            InlineKeyboardButton(text="🔴 Airtel Money", callback_data=f"wt:dpnet:{topup_id}:Airtel"),
            InlineKeyboardButton(text="🟠 HaloPesa", callback_data=f"wt:dpnet:{topup_id}:Halopesa"),
        ])
        rows.append([InlineKeyboardButton(text="🟢 AzamPesa", callback_data=f"wt:dpnet:{topup_id}:Azampesa")])
        rows.append([InlineKeyboardButton(text=("❌ Ghairi Top-Up" if sw else "❌ Cancel Top-Up"), callback_data=f"wt:can:{topup_id}")])
        return InlineKeyboardMarkup(rows)

    if method == SELCOM:
        rows.append([InlineKeyboardButton(text=t("btn_send_proof", lang), callback_data=f"wt:prf:{topup_id}")])
        if has_selcom_qr:
            rows.append([InlineKeyboardButton(text=t("btn_pay_qr", lang), callback_data=f"wt:qr:{topup_id}")])
        rows.append([InlineKeyboardButton(text=("❌ Ghairi Top-Up" if sw else "❌ Cancel Top-Up"), callback_data=f"wt:can:{topup_id}")])
        return InlineKeyboardMarkup(rows)
    if method == "BEP20":
        rows.append([InlineKeyboardButton(text=t("btn_submit_txid", lang), callback_data=f"wt:sub:{topup_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_verify", lang), callback_data=f"wt:chk:{topup_id}")])
    if method == "BINANCE_PAY":
        rows.append([InlineKeyboardButton(text=t("btn_other_payer", lang), callback_data=f"wt:poid:{topup_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_pay_qr", lang), callback_data=f"wt:qr:{topup_id}")])
    rows.append([InlineKeyboardButton(text=("❌ Ghairi Top-Up" if sw else "❌ Cancel Top-Up"), callback_data=f"wt:can:{topup_id}")])
    return InlineKeyboardMarkup(rows)


def _topup_payment_text(topup: dict, settings: Settings, lang: str) -> str:
    sw = lang == "sw"
    tc = esc(topup["topup_code"])
    amt = esc(topup["expected_amount"])
    base_amt = esc(topup["amount_usdt"])
    exp_utc = _fmt_utc_hm(topup["expires_at"])
    method = topup["payment_method"]

    if method == "DALIPAY":
        from app.dalipay import mask_phone, provider_display_name
        tzs_s = fmt_tzs(topup.get("expected_amount_tzs"))
        dp_uuid = str(topup.get("dalipay_uuid") or "").strip()
        dp_st = str(topup.get("dalipay_status") or "").strip().lower()
        dp_prov = provider_display_name(topup.get("dalipay_provider"))
        dp_phone = mask_phone(topup.get("dalipay_phone"))
        dp_err = str(topup.get("dalipay_error") or "").strip()
        if dp_uuid and dp_st == "processing":
            if sw:
                return (
                    f"📲 <b>Weka PIN Kwenye Simu — Top-Up #{tc}</b>\n\n"
                    "<blockquote>"
                    f"💰 <b>Salio Litakaloongezwa:</b> <b>{base_amt} USDT</b>\n"
                    f"🇹🇿 <b>Kiasi:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
                    f"📡 <b>Mtandao:</b> {esc(dp_prov)}\n"
                    f"📱 <b>Namba:</b> <code>{esc(dp_phone)}</code>\n"
                    f"⏳ <b>Muda:</b> hadi {exp_utc} UTC"
                    "</blockquote>\n\n"
                    "⚡ <i>Weka <b>PIN</b> kwenye simu yako sasa — salio litaingia kwenye Wallet yako <b>kiotomatiki papo hapo</b>!</i>"
                )
            return (
                f"📲 <b>Enter PIN on Your Phone — Top-Up #{tc}</b>\n\n"
                "<blockquote>"
                f"💰 <b>Wallet Credit:</b> <b>{base_amt} USDT</b>\n"
                f"🇹🇿 <b>Amount:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
                f"📡 <b>Network:</b> {esc(dp_prov)}\n"
                f"📱 <b>Number:</b> <code>{esc(dp_phone)}</code>\n"
                f"⏳ <b>Valid until:</b> {exp_utc} UTC"
                "</blockquote>\n\n"
                "⚡ <i>Confirm the <b>PIN</b> prompt on your phone — your Wallet will be credited automatically!</i>"
            )
        fail_n = (
            f"\n\n⚠️ <b>Jaribio la mwisho lilishindikana:</b> {esc(dp_err or 'Muamala umekataliwa.')}"
            if (dp_st == "failed" and sw)
            else (f"\n\n⚠️ <b>Last attempt failed:</b> {esc(dp_err or 'Transaction declined.')}" if dp_st == "failed" else "")
        )
        if sw:
            return (
                f"👛 <b>Ongeza Salio — Lipa kwa Simu (AutoPay)</b>\n\n"
                "<blockquote>"
                f"🧾 <b>Kumbukumbu:</b> <code>{tc}</code>\n"
                f"💰 <b>Salio Litakaloongezwa:</b> <b>{base_amt} USDT</b>\n"
                f"🇹🇿 <b>Kiasi cha Kulipa:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
                f"⏳ <b>Muda:</b> dakika {settings.selcom_order_expire_minutes} (hadi {exp_utc} UTC)"
                "</blockquote>\n\n"
                "👇 Chagua mtandao wako wa simu hapa chini kupokea menyu ya <b>PIN</b> moja kwa moja!"
                f"{fail_n}"
            )
        return (
            f"👛 <b>Wallet Top-Up — Instant Mobile Money</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Reference:</b> <code>{tc}</code>\n"
            f"💰 <b>Wallet Credit:</b> <b>{base_amt} USDT</b>\n"
            f"🇹🇿 <b>Amount to Pay:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
            f"⏳ <b>Valid for:</b> {settings.selcom_order_expire_minutes} min (until {exp_utc} UTC)"
            "</blockquote>\n\n"
            "👇 Choose your mobile money network below to receive an instant <b>USSD PIN prompt</b>!"
            f"{fail_n}"
        )

    if method == SELCOM:
        tzs_s = fmt_tzs(topup.get("expected_amount_tzs"))
        lipa = esc(settings.selcom_lipa_number)
        if sw:
            return (
                f"👛 <b>Ongeza Salio la Wallet — Selcom Lipa</b>\n\n"
                "<blockquote>"
                f"🧾 <b>Kumbukumbu:</b> <code>{tc}</code>\n"
                f"💰 <b>Salio Litakaloongezwa:</b> <b>{base_amt} USDT</b>\n"
                f"🇹🇿 <b>Kiasi cha Kulipa:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
                f"🏪 <b>Selcom Lipa Namba:</b> <code>{lipa}</code>\n"
                f"⏳ <b>Muda:</b> dakika {settings.selcom_order_expire_minutes} (hadi {exp_utc} UTC)"
                "</blockquote>\n\n"
                "⚠️ <b>Tumia Mobile Money PEKEE</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). <b>USILIPIE kupitia Benki.</b>\n"
                "📩 Ukishalipa, bonyeza <b>Tuma SMS ya Selcom</b> hapa chini kisha upaste meseji kutoka <b>Selcom</b> — "
                "salio litaingia kwenye Wallet yako kiotomatiki papo hapo!"
            )
        return (
            f"👛 <b>Wallet Top-Up — Selcom Lipa</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Reference:</b> <code>{tc}</code>\n"
            f"💰 <b>Wallet Credit:</b> <b>{base_amt} USDT</b>\n"
            f"🇹🇿 <b>Amount to Pay:</b> <code>{tzs_s}</code> <b>TZS</b>\n"
            f"🏪 <b>Selcom Lipa Namba:</b> <code>{lipa}</code>\n"
            f"⏳ <b>Valid for:</b> {settings.selcom_order_expire_minutes} min (until {exp_utc} UTC)"
            "</blockquote>\n\n"
            "⚠️ <b>Mobile Money ONLY</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). <b>Do NOT pay via Bank.</b>\n"
            "📩 After paying, tap <b>Send Selcom SMS</b> below and paste the SMS from <b>Selcom</b> — "
            "your Wallet will be credited automatically right away!"
        )

    if method == "BINANCE_PAY":
        pid = esc(settings.binance_pay_id)
        nick = esc(settings.binance_pay_nickname)
        if sw:
            return (
                f"👛 <b>Ongeza Salio — Binance Pay</b>\n\n"
                "<blockquote>"
                f"🧾 <b>Kumbukumbu:</b> <code>{tc}</code>\n"
                f"💵 <b>Kiasi:</b> <code>{amt}</code> USDT\n"
                f"🆔 <b>Binance Pay ID:</b> <code>{pid}</code>\n"
                f"🏷️ <b>Jina:</b> {nick}\n"
                f"📝 <b>Note (Weka hii):</b> <code>{tc}</code>"
                "</blockquote>\n\n"
                "✅ <b>Uthibitisho wa Haraka:</b>\n"
                f"1️⃣ Tuma <b>{amt} USDT</b> ukiweka <code>{tc}</code> kwenye <b>Note</b> — salio litaingia <b>kiotomatiki</b>.\n"
                "2️⃣ Kama ulisahau Note, bonyeza <b>Wasilisha Order ID / Tx ID</b> hapa chini.\n\n"
                f"⏳ <i>Muda: dakika {settings.order_expire_minutes} (hadi {exp_utc} UTC)</i>"
            )
        return (
            f"👛 <b>Wallet Top-Up — Binance Pay</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Reference:</b> <code>{tc}</code>\n"
            f"💵 <b>Amount:</b> <code>{amt}</code> USDT\n"
            f"🆔 <b>Binance Pay ID:</b> <code>{pid}</code>\n"
            f"🏷️ <b>Nickname:</b> {nick}\n"
            f"📝 <b>Note (Recommended):</b> <code>{tc}</code>"
            "</blockquote>\n\n"
            "✅ <b>Instant Credit:</b>\n"
            f"1️⃣ Send <b>{amt} USDT</b> with <code>{tc}</code> in the <b>Note</b> — Wallet credits <b>automatically</b>.\n"
            "2️⃣ Forgot the Note? Tap <b>Submit Pay Order / Tx ID</b> below.\n\n"
            f"⏳ <i>Expires in {settings.order_expire_minutes} min ({exp_utc} UTC)</i>"
        )

    addr = esc(settings.usdt_bep20_address)
    if sw:
        return (
            f"👛 <b>Ongeza Salio — USDT (BEP20)</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Kumbukumbu:</b> <code>{tc}</code>\n"
            f"💰 <b>Salio Litakaloongezwa:</b> <b>{base_amt} USDT</b>\n"
            f"💵 <b>Kiasi cha Kutuma:</b> <code>{amt}</code> USDT\n"
            f"🌐 <b>Mtandao:</b> BEP20 (BSC)\n"
            f"🏦 <b>Anwani:</b>\n<code>{addr}</code>"
            "</blockquote>\n\n"
            f"📌 Hakikisha <b>kiasi kamili kinachofika</b> ni <code>{amt}</code> USDT kisha bonyeza <b>Wasilisha TxID</b>.\n"
            f"⏳ <i>Muda: dakika {settings.order_expire_minutes} (hadi {exp_utc} UTC)</i>"
        )
    return (
        f"👛 <b>Wallet Top-Up — USDT (BEP20)</b>\n\n"
        "<blockquote>"
        f"🧾 <b>Reference:</b> <code>{tc}</code>\n"
        f"💰 <b>Wallet Credit:</b> <b>{base_amt} USDT</b>\n"
        f"💵 <b>Amount to Send:</b> <code>{amt}</code> USDT\n"
        f"🌐 <b>Network:</b> BEP20 (BSC)\n"
        f"🏦 <b>Address:</b>\n<code>{addr}</code>"
        "</blockquote>\n\n"
        f"📌 Make sure the <b>exact received amount</b> is <code>{amt}</code> USDT, then tap <b>Submit TxID</b>.\n"
        f"⏳ <i>Expires in {settings.order_expire_minutes} min ({exp_utc} UTC)</i>"
    )


async def _render_method_step(db: Database, settings: Settings, amount_dec: Decimal, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    methods = settings.enabled_payment_methods()
    cents = int((amount_dec * 100).to_integral_value(ROUND_HALF_UP))
    tzs_line = ""
    if SELCOM in methods or "DALIPAY" in methods:
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        tzs_val = compute_tzs_amount(amount_dec, rate, None)
        tzs_line = f" (~<b>{fmt_tzs(tzs_val)} TZS</b>)"
    if lang == "sw":
        txt = (
            f"👛 <b>Ongeza Salio: {amount_dec:.2f} USDT</b>{tzs_line}\n\n"
            "<blockquote>Chagua njia ya malipo hapa chini:</blockquote>"
        )
    else:
        txt = (
            f"👛 <b>Top-Up Wallet: {amount_dec:.2f} USDT</b>{tzs_line}\n\n"
            "<blockquote>Choose your payment method below:</blockquote>"
        )
    return txt, _topup_methods_kb(cents, methods, lang)


async def topup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != "private":
        await query.answer()
        return

    db, settings, verifier = _deps(context)
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    is_admin = settings.is_operator(user.id)
    data = query.data or ""
    sw = lang == "sw"

    if not is_admin and (data == "m:wtop" or data.startswith(("wt:amt:", "wt:cust", "wt:new:"))):
        if (await db.get_setting("locked", "0")) == "1":
            await query.answer("🔒 Duka limefungwa kwa muda / Store temporarily locked.", show_alert=True)
            return

    if data == "m:wtop":
        methods = settings.enabled_payment_methods()
        if not methods:
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        clear_await(context)
        await query.answer()
        bal = await db.get_wallet_balance_usdt(user.id)
        txt = (
            f"➕ <b>Ongeza Salio la Wallet (Top-Up)</b>\n\n"
            f"<blockquote>💰 <b>Salio la Sasa:</b> <code>{bal:.2f} USDT</code>\n\n"
            "Chagua kiasi cha USDT unachotaka kuongeza kwenye Wallet yako:</blockquote>"
            if sw
            else f"➕ <b>Top-Up Bot Wallet</b>\n\n"
            f"<blockquote>💰 <b>Current Balance:</b> <code>{bal:.2f} USDT</code>\n\n"
            "Select the USDT amount to add to your Wallet:</blockquote>"
        )
        await _safe_edit(query, txt, _amount_picker_kb(lang))
        return

    if data == "wt:cust":
        await query.answer()
        set_await(context, "topup_amount")
        txt = (
            "✏️ <b>Weka Kiasi cha Top-Up (USDT)</b>\n\n"
            "<blockquote>Tuma kiasi kati ya <code>1</code> na <code>500</code> USDT (mfano <code>3.50</code> au <code>15</code>):</blockquote>"
            if sw
            else "✏️ <b>Enter Top-Up Amount (USDT)</b>\n\n"
            "<blockquote>Send an amount between <code>1</code> and <code>500</code> USDT (e.g. <code>3.50</code> or <code>15</code>):</blockquote>"
        )
        await _safe_edit(query, txt, cancel_await_kb(lang))
        return

    if data.startswith("wt:amt:"):
        cents = _arg_int(data, 2)
        if not cents or cents < 100 or cents > 50000:
            await query.answer()
            return
        await query.answer()
        amt = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
        txt, kb = await _render_method_step(db, settings, amt, lang)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("wt:new:"):
        parts = data.split(":")
        cents = _arg_int(data, 2)
        method = parts[3] if len(parts) > 3 else ""
        if not cents or cents < 100 or cents > 50000 or method not in settings.enabled_payment_methods():
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        amt = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
        chat_id = query.message.chat_id if query.message else user.id
        try:
            topup = await db.create_wallet_topup(
                user_id=user.id,
                chat_id=chat_id,
                amount_usdt=amt,
                payment_method=method,
                expire_minutes=settings.selcom_order_expire_minutes if method in (SELCOM, "DALIPAY") else settings.order_expire_minutes,
                grace_minutes=settings.late_payment_grace_minutes,
                max_unpaid=settings.max_unpaid_orders,
                unpaid_window_minutes=settings.unpaid_window_minutes,
                default_tzs_rate=settings.usdt_to_tzs_rate,
                max_awaiting=settings.max_awaiting_approval,
            )
        except ManualApprovalLimit:
            await query.answer(t("selcom_limit", lang), show_alert=True)
            return
        except OrderLimitReached:
            await query.answer(t("order_limit", lang), show_alert=True)
            return

        await query.answer()
        for old in topup.pop("superseded", []):
            mid = old.get("payment_message_id")
            if mid and (not query.message or query.message.message_id != mid):
                try:
                    await context.bot.edit_message_text(
                        chat_id=old["chat_id"],
                        message_id=int(mid),
                        text=t("order_superseded_closed", lang, order_code=esc(old["topup_code"])),
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass

        has_qr = method == SELCOM and bool(await db.get_setting("selcom_qr_file_id", ""))
        txt = _topup_payment_text(topup, settings, lang)
        kb = _topup_payment_kb(topup["id"], lang, method, has_selcom_qr=has_qr)
        await _safe_edit(query, txt, kb)
        if query.message:
            await db.set_topup_payment_message_id(topup["id"], query.message.message_id)
            untrack_ui_msg(context, chat_id, query.message.message_id)
        return

    if data.startswith(("wt:sub:", "wt:poid:")):
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        exp_grace_ok = (
            topup["status"] == "EXPIRED"
            and settings.late_payment_grace_minutes > 0
            and int(topup.get("expires_at") or 0) > int(time.time()) - settings.late_payment_grace_minutes * 60
        )
        if (topup["status"] != "PENDING" and not exp_grace_ok) or topup.get("tx_uid"):
            await query.answer(t("txid_closed", lang), show_alert=True)
            return
        is_txid = data.startswith("wt:sub:")
        if (is_txid and topup["payment_method"] != "BEP20") or (not is_txid and topup["payment_method"] != "BINANCE_PAY"):
            await query.answer(t("method_unavailable", lang), show_alert=True)
            return
        await query.answer()
        set_await(context, "topup_txid" if is_txid else "topup_pay_order_id", topup_id=tid)
        if query.message:
            await send_with_retry(
                context.bot.send_message,
                chat_id=query.message.chat_id,
                text=t("ask_txid" if is_txid else "ask_pay_order_id", lang),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(lang),
            )
        return

    if data.startswith("wt:dpnet:"):
        from app.dalipay import normalize_provider, normalize_tz_phone, provider_display_name
        parts_dp = data.split(":")
        tid = _arg_int(data, 2)
        prov = normalize_provider(parts_dp[3] if len(parts_dp) > 3 else "")
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id or topup["payment_method"] != "DALIPAY" or not prov:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if topup["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        await query.answer()
        set_await(context, "dalipay_topup_phone", topup_id=tid, provider=prov)
        sw_d = lang == "sw"
        rows_dp = []
        rows_dp.append([InlineKeyboardButton(text=("⬅️ Badili Mtandao" if sw_d else "⬅️ Change Network"), callback_data=f"wt:dpretry:{tid}")])
        rows_dp.append([InlineKeyboardButton(text=("❌ Ghairi Top-Up" if sw_d else "❌ Cancel Top-Up"), callback_data=f"wt:can:{tid}")])
        prov_lbl = provider_display_name(prov)
        tzs_s = fmt_tzs(topup.get("expected_amount_tzs"))
        await _safe_edit(
            query,
            (
                f"📱 <b>Weka Namba ya {esc(prov_lbl)} — Top-Up #{esc(topup['topup_code'])}</b>\n\n"
                f"<blockquote>🇹🇿 <b>Kiasi:</b> <code>{tzs_s}</code> <b>TZS</b></blockquote>\n\n"
                "✍️ Andika namba yako ya simu (mfano <code>0712345678</code>) kupokea menyu ya <b>PIN</b>:"
                if sw_d
                else f"📱 <b>Enter Your {esc(prov_lbl)} Number — Top-Up #{esc(topup['topup_code'])}</b>\n\n"
                f"<blockquote>🇹🇿 <b>Amount:</b> <code>{tzs_s}</code> <b>TZS</b></blockquote>\n\n"
                "✍️ Type your Tanzanian phone number (e.g. <code>0712345678</code>) to receive the <b>PIN prompt</b>:"
            ),
            InlineKeyboardMarkup(rows_dp),
        )
        return

    if data.startswith("wt:dppush:"):
        from app.dalipay import normalize_provider, normalize_tz_phone
        parts_dp = data.split(":")
        tid = _arg_int(data, 2)
        prov = normalize_provider(parts_dp[3] if len(parts_dp) > 3 else "")
        rec_u = await db.get_user(user.id)
        saved_phone = (
            normalize_tz_phone(context.user_data.get("last_dalipay_phone"))
            or normalize_tz_phone(rec_u.get("verified_phone") if rec_u else None)
        )
        if not tid or not prov or not saved_phone:
            await query.answer("⚠️ Andika namba yako ya simu kwenye chat.", show_alert=True)
            return
        await trigger_dalipay_topup_push(context, user, tid, prov, saved_phone, lang, query=query)
        return

    if data.startswith("wt:dpretry:"):
        from app.handlers.states import clear_await as _dp_clear_await
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id or topup["payment_method"] != "DALIPAY":
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if topup["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        _dp_clear_await(context)
        await query.answer()
        await _safe_edit(
            query,
            _topup_payment_text(topup, settings, lang),
            _topup_payment_kb(tid, lang, "DALIPAY", dalipay_pushed=False),
        )
        return

    if data.startswith("wt:prf:"):
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id or topup["payment_method"] != SELCOM:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        grace_ok = (
            topup["status"] == "EXPIRED"
            and settings.late_payment_grace_minutes > 0
            and int(time.time()) <= int(topup["expires_at"]) + settings.late_payment_grace_minutes * 60
        )
        if topup["status"] != "PENDING" and not grace_ok:
            await query.answer(t("proof_closed", lang), show_alert=True)
            return
        if await db.count_user_awaiting(user.id) >= settings.max_awaiting_approval:
            await query.answer(t("proof_limit", lang, max=settings.max_awaiting_approval), show_alert=True)
            return
        await query.answer()
        context.user_data.pop("admin_state", None)
        set_await(context, "topup_proof", topup_id=tid)
        if query.message:
            await send_with_retry(
                context.bot.send_message,
                chat_id=query.message.chat_id,
                text=t(
                    "ask_payment_proof",
                    lang,
                    order_code=esc(topup["topup_code"]),
                    amount_tzs=fmt_tzs(topup.get("expected_amount_tzs")),
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(lang),
            )
        return

    if data.startswith("wt:qr:"):
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        await query.answer()
        method = topup["payment_method"]
        try:
            if method == SELCOM:
                qr_fid = await db.get_setting("selcom_qr_file_id", "")
                if not qr_fid:
                    await context.bot.send_message(chat_id=topup["chat_id"], text=t("selcom_qr_missing", lang))
                    return
                await context.bot.send_photo(
                    chat_id=topup["chat_id"],
                    photo=qr_fid,
                    caption=t("selcom_qr_caption", lang, amount_tzs=fmt_tzs(topup.get("expected_amount_tzs")), lipa_number=esc(settings.selcom_lipa_number)),
                    parse_mode=ParseMode.HTML,
                )
                return
            target = settings.binance_pay_id if method == "BINANCE_PAY" else settings.usdt_bep20_address
            png = await asyncio.to_thread(generate_qr_png, target)
            bio = io.BytesIO(png)
            bio.name = f"topup_{topup['topup_code']}.png"
            await context.bot.send_photo(
                chat_id=topup["chat_id"],
                photo=bio,
                caption=t("pay_qr_caption", lang, method=esc(method_label(method, lang)), amount=esc(topup["expected_amount"]), target=esc(target)),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            logger.warning("Could not send topup QR #%s: %s", tid, exc)
        return

    if data.startswith("wt:chk:"):
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if topup["status"] != "PENDING":
            await query.answer(t("verify_already_done", lang), show_alert=True)
            return
        if topup["payment_method"] == "DALIPAY":
            dp = context.application.bot_data.get("dalipay")
            dp_uid = str(topup.get("dalipay_uuid") or "").strip()
            sw_c = lang == "sw"
            if not dp_uid:
                await query.answer(
                    "⚠️ Chagua mtandao na uweke namba yako kwanza." if sw_c else "⚠️ Select a network and enter your phone first.",
                    show_alert=True,
                )
                return
            if on_cooldown(context, "topup_dp_chk", 6):
                await query.answer(t("verify_cooldown", lang), show_alert=True)
                return
            await query.answer(t("verify_checking", lang))
            if dp is not None and getattr(dp, "is_configured", False):
                st_res = await dp.acheck_collection_status(dp_uid)
                if st_res.get("ok") and st_res.get("status") in ("success", "failed"):
                    await verifier.handle_dalipay_event(context.bot, st_res)
            fresh = await db.get_topup(tid) or topup
            if fresh["status"] == "PAID":
                await _safe_edit(query, f"✅ <b>#{esc(fresh['topup_code'])}</b> — Wallet credited!", wallet_kb(lang))
                return
            if fresh.get("dalipay_status") == "failed":
                await _safe_edit(
                    query,
                    _topup_payment_text(fresh, settings, lang),
                    _topup_payment_kb(tid, lang, "DALIPAY", dalipay_pushed=False),
                )
                return
            await context.bot.send_message(
                chat_id=topup["chat_id"],
                text=(
                    f"⏳ Top-Up <b>#{esc(topup['topup_code'])}</b> bado inasubiri PIN kwenye simu yako."
                    if sw_c else f"⏳ Top-Up <b>#{esc(topup['topup_code'])}</b> is still waiting for PIN confirmation."
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        if topup["payment_method"] == SELCOM:
            await query.answer(t("selcom_verify_manual", lang), show_alert=True)
            return
        if topup["payment_method"] == "BEP20" and not topup.get("submitted_tx_id"):
            await query.answer(t("verify_need_txid", lang), show_alert=True)
            return
        if on_cooldown(context, "topup_verify", 8):
            await query.answer(t("verify_cooldown", lang), show_alert=True)
            return
        await query.answer(t("verify_checking", lang))
        res = await verifier.refresh_for_customer(context.bot)
        fresh = await db.get_topup(tid) or topup
        if fresh["status"] == "PAID":
            await _safe_edit(query, f"✅ <b>#{esc(fresh['topup_code'])}</b> — Wallet credited!", wallet_kb(lang))
            return
        if fresh["status"] != "PENDING":
            await _safe_edit(query, f"🧾 <b>#{esc(fresh['topup_code'])}</b> — {esc(fresh['status'])}", wallet_kb(lang))
            return
        msg_txt = (
            t("verify_api_error", lang)
            if res.get("api_error")
            else t("verify_not_found", lang, order_code=esc(topup["topup_code"]), amount=esc(topup["expected_amount"]))
        )
        await context.bot.send_message(chat_id=topup["chat_id"], text=msg_txt, parse_mode=ParseMode.HTML)
        return

    if data.startswith("wt:can:"):
        tid = _arg_int(data, 2)
        topup = await db.get_topup(tid) if tid else None
        if not topup or topup["user_id"] != user.id:
            await query.answer(t("order_not_found", lang), show_alert=True)
            return
        if topup["status"] == "PENDING" and topup.get("submitted_tx_id"):
            await query.answer(t("cancel_blocked", lang), show_alert=True)
            return
        if (
            topup["status"] == "PENDING"
            and topup.get("payment_method") == "DALIPAY"
            and str(topup.get("dalipay_uuid") or "").strip()
            and str(topup.get("dalipay_status") or "").strip().lower() == "processing"
        ):
            await query.answer(
                "⏳ Ombi la PIN la Dalipay bado linachakatwa — subiri likamilike au lishindwe."
                if sw else "⏳ Dalipay USSD Push is still processing — wait for it to finish or fail.",
                show_alert=True,
            )
            return
        ok = await db.cancel_topup(tid, user.id)
        await query.answer()
        await _safe_edit(
            query,
            t("order_cancelled", lang, order_code=esc(topup["topup_code"])) if ok else t("verify_already_done", lang),
            wallet_kb(lang),
        )
        return

    await query.answer()


async def handle_topup_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    db, settings, verifier = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    raw = (msg.text or "").strip()
    kind = state.get("type")

    async def say(text: str, **kw) -> None:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **kw,
        )

    if kind == "topup_amount":
        try:
            amt = Decimal(raw.replace(",", ".").replace("$", "").strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            amt = Decimal("0")
        if not amt.is_finite() or amt < Decimal("1.00") or amt > Decimal("500.00"):
            err = (
                "⚠️ Weka namba sahihi kati ya <code>1</code> na <code>500</code> USDT (mfano <code>10</code>)."
                if lang == "sw"
                else "⚠️ Enter a valid amount between <code>1</code> and <code>500</code> USDT (e.g. <code>10</code>)."
            )
            await say(err, reply_markup=cancel_await_kb(lang))
            return
        clear_await(context)
        txt, kb = await _render_method_step(db, settings, amt, lang)
        await say(txt, reply_markup=kb)
        return

    if kind in ("topup_txid", "topup_pay_order_id"):
        tid = int(state["topup_id"])
        if kind == "topup_txid":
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
            await say("⏳ Subiri sekunde chache / Please wait a few seconds.", reply_markup=cancel_await_kb(lang))
            return

        outcome = await db.submit_tx_to_topup(
            tid, user.id, key, grace_minutes=settings.late_payment_grace_minutes
        )
        if outcome == "closed":
            clear_await(context)
            await say(t("txid_closed", lang))
            return
        if outcome == "duplicate":
            clear_await(context)
            await say(t("txid_duplicate", lang, support=esc(settings.support_contact)))
            return
        clear_await(context)
        await verifier.refresh_for_customer(context.bot)
        fresh = await db.get_topup(tid)
        if not fresh or fresh["status"] == "PAID":
            return
        await say(t("txid_received" if kind == "topup_txid" else "pay_order_id_received", lang))
        return


def _topup_review_kb(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text="✅ Kubali & Weka Salio Wallet", callback_data=f"a:wt:ok:{topup_id}")],
        [InlineKeyboardButton(text="❌ Kataa Top-Up", callback_data=f"a:wt:no:{topup_id}")],
    ])


async def _topup_review_caption(db: Database, topup: dict, status_line: str = "", warning_line: str = "") -> str:
    buyer = await db.get_user(topup["user_id"])
    bname = esc((buyer["full_name"] or "")[:64]) if buyer else str(topup["user_id"])
    bun = f"@{esc(buyer['username'])}" if buyer and buyer.get("username") else "No username"
    text = (
        "👛 <b>Wallet Top-Up — Selcom Lipa</b>\n\n"
        "<blockquote>"
        f"🆔 <b>Ref:</b> #{esc(topup['topup_code'])}\n"
        f"👤 <b>User:</b> {bname} ({bun}) [<code>{topup['user_id']}</code>]\n"
        f"💵 <b>Credit:</b> <b>+{esc(topup['amount_usdt'])} USDT</b>\n"
        f"🇹🇿 <b>Expected:</b> <code>{fmt_tzs(topup.get('expected_amount_tzs'))}</code> TZS"
        "</blockquote>"
    )
    if warning_line:
        text += f"\n\n{warning_line[:240]}"
    if status_line:
        text += f"\n\n{status_line}"
    return text


async def send_topup_proof_to_owner(bot, db: Database, topup: dict, owner_id: int, warning_line: str = "") -> bool:
    cap = await _topup_review_caption(db, topup, warning_line=warning_line)
    kb = _topup_review_kb(topup["id"])
    if not topup.get("proof_file_id"):
        sms_txt = (topup.get("customer_sms_text") or "").strip()
        full_txt = cap
        if sms_txt:
            full_txt += f"\n\n📩 <b>Customer SMS:</b>\n<blockquote><code>{esc(sms_txt[:900])}</code></blockquote>"
        try:
            sent = await bot.send_message(chat_id=owner_id, text=full_txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            if getattr(sent, "message_id", None):
                await db.record_review_message(-int(topup["id"]), owner_id, int(sent.message_id))
            return True
        except TelegramError as exc:
            logger.warning("Could not send topup SMS proof #%s to owner %s: %s", topup["id"], owner_id, exc)
            return False
    try:
        if topup.get("proof_is_doc"):
            sent = await bot.send_document(chat_id=owner_id, document=topup["proof_file_id"], caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            sent = await bot.send_photo(chat_id=owner_id, photo=topup["proof_file_id"], caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
        if getattr(sent, "message_id", None):
            await db.record_review_message(-int(topup["id"]), owner_id, int(sent.message_id))
        return True
    except TelegramError as exc:
        logger.warning("Could not send topup proof #%s to owner %s: %s", topup["id"], owner_id, exc)
        return False




async def process_topup_sms_proof(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    """Handle customer-pasted Selcom Pay SMS for a Selcom Wallet Top-Up with strict format & online guard."""
    import asyncio
    from app.handlers.customer import (
        _ONLINE_WAIT_INTERVAL,
        _ONLINE_WAIT_POLLS,
        _format_selcom_validation_error,
    )
    from app.sms_webhook import (
        get_macro_online_status,
        try_match_topup_with_customer_sms,
        validate_customer_selcom_sms,
    )

    db, settings, _ = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return

    raw_sms = (msg.text or "").strip()
    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]
    sw = lang == "sw"
    tid = int(state["topup_id"])

    async def say_raw(text: str, kb=None) -> None:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    topup = await db.get_topup(tid)
    if not topup or int(topup["user_id"]) != user.id or topup["payment_method"] != SELCOM:
        clear_await(context)
        await say_raw(t("proof_closed", lang))
        return
    grace_ok_tp = (
        topup["status"] == "EXPIRED"
        and settings.late_payment_grace_minutes > 0
        and int(time.time()) <= int(topup.get("expires_at") or 0) + settings.late_payment_grace_minutes * 60
    )
    if topup["status"] != "PENDING" and not grace_ok_tp:
        clear_await(context)
        await say_raw(t("proof_closed", lang))
        return

    exp_tzs = int(topup.get("expected_amount_tzs") or 0)
    parsed, err, info = validate_customer_selcom_sms(
        raw_sms,
        expected_merchant=settings.selcom_lipa_number,
        expected_amount_tzs=exp_tzs,
    )
    if err or not parsed:
        await say_raw(
            _format_selcom_validation_error(err or "not_selcom", info, topup["topup_code"], sw),
            kb=cancel_await_kb(lang),
        )
        return

    if await db.is_selcom_trans_id_used(parsed["trans_id"], exclude_topup_id=tid):
        clear_await(context)
        await say_raw(t("proof_duplicate", lang, support=esc(settings.support_contact)))
        return

    matched = await try_match_topup_with_customer_sms(context.bot, db, settings, topup, raw_sms)
    if matched:
        clear_await(context)
        return

    macro = await get_macro_online_status(db)
    auto_on = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
    try:
        auto_max_tzs = int((await db.get_setting("selcom_auto_max_tzs", "0")) or "0")
    except ValueError:
        auto_max_tzs = 0
    over_auto_cap = auto_max_tzs > 0 and exp_tzs > auto_max_tzs
    if macro.get("is_online") and auto_on and not over_auto_cap:
        await db.save_pending_topup_customer_sms(
            tid, user.id, raw_sms, grace_minutes=settings.late_payment_grace_minutes
        )
        await say_raw("⏳ <b>Inahakiki malipo yako kwenye mfumo...</b>" if sw else "⏳ <b>Checking your payment...</b>")
        for _ in range(min(2, _ONLINE_WAIT_POLLS)):
            await asyncio.sleep(min(1.0, _ONLINE_WAIT_INTERVAL))
            fresh = await db.get_topup(tid)
            if not fresh or fresh["status"] == "PAID":
                clear_await(context)
                return
            matched = await try_match_topup_with_customer_sms(context.bot, db, settings, fresh, raw_sms)
            if matched:
                clear_await(context)
                context.user_data.pop(f"topup_sms_fail_{tid}", None)
                return
        fail_key = f"topup_sms_fail_{tid}"
        fails = int(context.user_data.get(fail_key) or 0) + 1
        context.user_data[fail_key] = fails
        clear_await(context)
        if fails >= 3:
            from app.sms_webhook import _notify_operators
            await say_raw(
                f"🚫 Malipo yenye TransID <code>{esc(parsed['trans_id'])}</code> hayajapokelewa baada ya majaribio 3. "
                f"Kama kweli umelipa, wasiliana na {esc(settings.support_contact)}."
                if sw
                else f"🚫 Payment with TransID <code>{esc(parsed['trans_id'])}</code> was not received after 3 attempts. "
                f"If you genuinely paid, please contact {esc(settings.support_contact)}."
            )
            await _notify_operators(
                context.bot,
                settings,
                f"🚨 <b>Suspected Fake Selcom Top-Up SMS (Blocked)</b>\n\n"
                f"<blockquote>👤 <b>User:</b> <code>{user.id}</code> (@{esc(user.username or '-')})\n"
                f"👛 <b>Top-Up:</b> #{esc(topup['topup_code'])}\n"
                f"💰 <b>Claimed:</b> <code>{fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
                f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
                f"🔁 <b>Attempts:</b> {fails} (MacroDroid 🟢 ONLINE)</blockquote>",
            )
        else:
            await say_raw(
                f"⏳ Malipo yenye TransID <code>{esc(parsed['trans_id'])}</code> bado hayajafika kwenye mfumo. "
                "Subiri sekunde 30 kisha jaribu tena (yakiingia Wallet itaongezwa kiotomatiki)."
                if sw
                else f"⏳ Payment with TransID <code>{esc(parsed['trans_id'])}</code> has not arrived yet. "
                "Wait 30 seconds and try again (once received your Wallet will be credited automatically)."
            )
        return

    outcome = await db.save_topup_customer_sms(
        tid,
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

    topup = await db.get_topup(tid) or topup
    await say_raw(t("proof_received", lang, order_code=esc(topup["topup_code"])))
    mid_tp = topup.get("payment_message_id")
    if mid_tp and hasattr(context.bot, "edit_message_reply_markup"):
        try:
            await context.bot.edit_message_reply_markup(chat_id=topup["chat_id"], message_id=int(mid_tp), reply_markup=None)
        except TelegramError:
            pass
    warn = ""
    if macro.get("configured") and not macro.get("is_online"):
        mins = max(1, int(macro.get("age_sec") or 0) // 60)
        warn = f"⚠️ MacroDroid OFFLINE (dak {mins} zilizopita) — Hakiki kwa mkono"
    for owner_id in settings.admin_ids:
        await send_topup_proof_to_owner(context.bot, db, topup, owner_id, warning_line=warn)

async def process_topup_proof(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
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
    tid = int(state["topup_id"])
    fid = media.file_id
    uid = getattr(media, "file_unique_id", "") or ""

    async def say(key: str, **kw) -> None:
        await send_with_retry(
            context.bot.send_message,
            chat_id=chat.id,
            text=t(key, lang, **kw),
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    outcome = await db.submit_topup_proof(
        tid, user.id, fid, settings.max_awaiting_approval, unique_id=uid, is_doc=is_doc,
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
        await say("proof_duplicate", support=esc(settings.support_contact))
        await verifier.alert_admins(
            context.bot,
            f"🚨 <b>ONYO: Screenshot ya Top-Up Iliyorudiwa!</b>\nUser <code>{user.id}</code> amejaribu kurudia screenshot kwenye Top-Up #{tid}.",
        )
        return

    topup = await db.get_topup(tid)
    if not topup:
        return
    await say("proof_received", order_code=esc(topup["topup_code"]))
    mid = topup.get("payment_message_id")
    if mid:
        try:
            await context.bot.edit_message_reply_markup(chat_id=topup["chat_id"], message_id=int(mid), reply_markup=None)
        except TelegramError:
            pass

    warn = ""
    try:
        _fsize = getattr(media, "file_size", None)
        if isinstance(_fsize, int) and 0 < _fsize <= 5_000_000:
            tg_f = await media.get_file()
            raw_img = bytes(await tg_f.download_as_bytearray())
            from app.qr_utils import compute_safe_dhash
            dh = await asyncio.to_thread(compute_safe_dhash, raw_img)
            prev_vis = await db.check_and_record_proof_dhash(dh, -tid, topup["topup_code"])
            if prev_vis:
                warn = (
                    f"🚨 <b>ONYO (Picha Inafanana!):</b> Screenshot inayofanana ilishatumwa kwenye "
                    f"<code>#{esc(prev_vis['order_code'])}</code> ({esc(prev_vis['status'])}, user <code>{prev_vis['user_id']}</code>)!"
                )
    except Exception:
        pass

    for owner_id in settings.admin_ids:
        await send_topup_proof_to_owner(context.bot, db, topup, owner_id, warning_line=warn)


async def handle_admin_topup_callback(query, user, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only approval / rejection / view for Selcom Wallet Top-Ups (a:wt:*)."""
    db, settings, _ = _deps(context)
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return
    data = query.data or ""
    parts = data.split(":")
    action = parts[2] if len(parts) > 3 else ""
    tid = _arg_int(data, 3)
    if tid is None or action not in ("ok", "no", "v"):
        await query.answer()
        return

    topup = await db.get_topup(tid)
    if not topup:
        await query.answer("Top-Up not found.", show_alert=True)
        return

    if action == "v":
        if topup["status"] != "AWAITING_APPROVAL" or (not topup.get("proof_file_id") and not topup.get("customer_sms_text")):
            await query.answer(f"Already decided ({topup['status']}).", show_alert=True)
            return
        await query.answer()
        await send_topup_proof_to_owner(context.bot, db, topup, user.id)
        return

    if action == "ok":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        res = await db.approve_manual_topup_atomic(tid, user.id, allow_self=settings.is_owner(user.id))
        if not res:
            await query.answer(f"Already decided or duplicate SMS ({topup['status']}).", show_alert=True)
            return
        t_done = res["topup"]
        await record_audit(db, settings, user, "WALLET_TOPUP_APPROVE", t_done["topup_code"], f"+{res['credited_usdt']:.2f} USDT")
        await query.answer(f"✅ Credited +{res['credited_usdt']:.2f} USDT!")
        try:
            cap = await _topup_review_caption(db, t_done, status_line=f"✅ <b>APPROVED</b> by {admin_label(user)}")
            if t_done.get("proof_file_id"):
                await query.edit_message_caption(caption=cap, parse_mode=ParseMode.HTML, reply_markup=None)
            else:
                await query.edit_message_text(text=cap, parse_mode=ParseMode.HTML, reply_markup=None)
        except TelegramError:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
        cur_pair = (query.message.chat_id, query.message.message_id) if query.message else (None, None)
        for adm_id, mid_r in await db.get_review_messages(-tid):
            if (adm_id, mid_r) == cur_pair:
                continue
            try:
                if t_done.get("proof_file_id"):
                    await context.bot.edit_message_caption(chat_id=adm_id, message_id=mid_r, caption=cap, parse_mode=ParseMode.HTML, reply_markup=None)
                else:
                    await context.bot.edit_message_text(chat_id=adm_id, message_id=mid_r, text=cap, parse_mode=ParseMode.HTML, reply_markup=None)
            except TelegramError:
                pass
        await db.clear_review_messages(-tid)
        u_lang = await db.get_user_lang(t_done["user_id"])
        u_txt = (
            f"✅ <b>Wallet Imeongezwa Salio!</b>\n\n"
            f"<blockquote>🧾 <b>Ref:</b> #{esc(t_done['topup_code'])}\n"
            f"💵 <b>Kiasi:</b> <b>+{res['credited_usdt']:.2f} USDT</b>\n"
            f"💰 <b>Salio Jipya la Wallet:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>"
            if u_lang == "sw"
            else f"✅ <b>Wallet Top-Up Confirmed!</b>\n\n"
            f"<blockquote>🧾 <b>Ref:</b> #{esc(t_done['topup_code'])}\n"
            f"💵 <b>Added:</b> <b>+{res['credited_usdt']:.2f} USDT</b>\n"
            f"💰 <b>New Wallet Balance:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>"
        )
        try:
            await context.bot.send_message(chat_id=t_done["chat_id"], text=u_txt, parse_mode=ParseMode.HTML, reply_markup=wallet_kb(u_lang))
        except TelegramError:
            pass
        return

    rej = await db.reject_manual_topup(tid, user.id)
    if not rej:
        await query.answer(f"Already decided ({topup['status']}).", show_alert=True)
        return
    await record_audit(db, settings, user, "WALLET_TOPUP_REJECT", rej["topup_code"])
    await query.answer("❌ Top-Up rejected.")
    try:
        cap = await _topup_review_caption(db, rej, status_line=f"❌ <b>REJECTED</b> by {admin_label(user)}")
        if rej.get("proof_file_id"):
            await query.edit_message_caption(caption=cap, parse_mode=ParseMode.HTML, reply_markup=None)
        else:
            await query.edit_message_text(text=cap, parse_mode=ParseMode.HTML, reply_markup=None)
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    cur_pair_r = (query.message.chat_id, query.message.message_id) if query.message else (None, None)
    for adm_id, mid_r in await db.get_review_messages(-tid):
        if (adm_id, mid_r) == cur_pair_r:
            continue
        try:
            if rej.get("proof_file_id"):
                await context.bot.edit_message_caption(chat_id=adm_id, message_id=mid_r, caption=cap, parse_mode=ParseMode.HTML, reply_markup=None)
            else:
                await context.bot.edit_message_text(chat_id=adm_id, message_id=mid_r, text=cap, parse_mode=ParseMode.HTML, reply_markup=None)
        except TelegramError:
            pass
    await db.clear_review_messages(-tid)
    u_lang = await db.get_user_lang(rej["user_id"])
    try:
        await context.bot.send_message(
            chat_id=rej["chat_id"],
            text=t("manual_rejected", u_lang, order_code=esc(rej["topup_code"]), support=esc(settings.support_contact)),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass


async def trigger_dalipay_topup_push(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    topup_id: int,
    provider: str,
    raw_phone: str,
    lang: str,
    *,
    query=None,
    chat_id: int | None = None,
) -> bool:
    import time
    from app.dalipay import make_external_id, normalize_provider, normalize_tz_phone, provider_display_name
    from app.handlers.states import clear_await

    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    verifier = bd["verifier"]
    dp = bd.get("dalipay")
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
            )

    topup = await db.get_topup(topup_id)
    if not topup or int(topup["user_id"]) != int(user.id) or topup["payment_method"] != "DALIPAY":
        await _reply(t("order_not_found", lang), alert=True)
        return False
    if topup["status"] != "PENDING":
        await _reply(t("verify_already_done", lang), alert=True)
        return False
    if dp is None or not getattr(dp, "is_configured", False):
        await _reply("⚠️ Dalipay AutoPay haipatikani kwa sasa." if sw else "⚠️ Dalipay AutoPay is unavailable.", alert=True)
        return False

    canon_prov = normalize_provider(provider)
    phone = normalize_tz_phone(raw_phone)
    if not canon_prov or not phone:
        await _reply(
            "⚠️ Ingiza namba sahihi ya simu ya Tanzania (mfano <code>0712345678</code>)."
            if sw else "⚠️ Enter a valid Tanzanian mobile number (e.g. <code>0712345678</code>).",
            kb=cancel_await_kb(lang),
        )
        return False

    pushed_at = int(topup.get("dalipay_pushed_at") or 0)
    if topup.get("dalipay_status") == "processing" and pushed_at > 0 and (int(time.time()) - pushed_at) < 15:
        await _reply(
            "⏳ Ombi la PIN limeshatumwa — angalia simu yako au subiri sekunde 15."
            if sw else "⏳ USSD Push already sent — check your phone or wait 15s.",
            alert=True,
        )
        return False

    clear_await(context)
    if query:
        await query.answer("📲 Inatuma ombi la PIN..." if sw else "📲 Sending PIN prompt...")
    else:
        await send_with_retry(
            context.bot.send_message,
            chat_id=tgt_chat,
            text=(
                f"⏳ Inatuma ombi la malipo ({esc(provider_display_name(canon_prov))}) kwenda <code>{esc(phone)}</code>..."
                if sw else f"⏳ Sending USSD Push ({esc(provider_display_name(canon_prov))}) to <code>{esc(phone)}</code>..."
            ),
            parse_mode=ParseMode.HTML,
        )

    ext_id = make_external_id("TOP", topup["topup_code"])
    res = await dp.ainitiate_collection(
        account_number=phone,
        amount_tzs=int(topup.get("expected_amount_tzs") or 0),
        provider=canon_prov,
        external_id=ext_id,
        customer_name=getattr(user, "full_name", "") or "",
    )
    if not res.get("ok"):
        await db.mark_dalipay_topup_failed(topup_id, str(res.get("error") or "Gateway error"))
        fresh = await db.get_topup(topup_id) or topup
        await _reply(
            _topup_payment_text(fresh, settings, lang),
            _topup_payment_kb(topup_id, lang, "DALIPAY", dalipay_pushed=False),
        )
        return False

    updated = await db.record_dalipay_topup_push(
        topup_id,
        uuid=res["uuid"],
        reference=res.get("reference", ""),
        external_id=res.get("external_id", ext_id),
        provider=canon_prov,
        phone=phone,
        status=res.get("status", "processing"),
    ) or topup

    if res.get("status") == "success":
        await verifier.handle_dalipay_event(context.bot, res)
        fresh_paid = await db.get_topup(topup_id) or updated
        if fresh_paid.get("status") == "PAID":
            await _reply(f"✅ <b>#{esc(fresh_paid['topup_code'])}</b> — Wallet credited!", wallet_kb(lang))
            return True

    txt_p = _topup_payment_text(updated, settings, lang)
    kb_p = _topup_payment_kb(topup_id, lang, "DALIPAY", dalipay_pushed=True)
    if query:
        await _safe_edit(query, txt_p, kb_p)
    else:
        sent = await send_with_retry(
            context.bot.send_message,
            chat_id=tgt_chat,
            text=txt_p,
            parse_mode=ParseMode.HTML,
            reply_markup=kb_p,
        )
        if getattr(sent, "message_id", None):
            await db.set_topup_payment_message_id(topup_id, sent.message_id)
            untrack_ui_msg(context, tgt_chat, sent.message_id)
    return True


async def process_dalipay_topup_phone_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: dict[str, Any],
) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    db: Database = context.application.bot_data["db"]
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang = rec["lang"]
    tid = int(state.get("topup_id") or 0)
    prov = str(state.get("provider") or "")
    await trigger_dalipay_topup_push(
        context, user, tid, prov, (msg.text or "").strip(), lang, chat_id=msg.chat_id
    )
