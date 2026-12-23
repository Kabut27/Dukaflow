"""Auto-Lipa Namba (Selcom Pay) SMS Webhook listener, parser, and admin controls (Wave 11)."""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import parse_qs, urlsplit

from telegram import Bot, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.handlers.totp_admin import check_tfa_gate
from app.locales import esc
from app.selcom import fmt_tzs

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 16 * 1024

_RE_MERCHANT = re.compile(r"(?i)\bMerchant#\s*([0-9]{4,16})\b")
_RE_AMOUNT_LINE = re.compile(r"(?im)^\s*TZS\s+([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*$")
_RE_TRANS_ID = re.compile(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b")
_RE_REF = re.compile(r"(?i)\bRef\s+([A-Za-z0-9_-]{4,64})\b")
_RE_CHANNEL = re.compile(r"(?im)^\s*Channel\s+(.+?)\s*$")
_RE_PAYER = re.compile(r"(?is)\b(?:Payer|From)\s+(.+?)(?=\n\s*\d{1,2}/\d{1,2}/\d{4}|\Z)")


__fmt_tzs = fmt_tzs


def _digits_only(val: str) -> str:
    return "".join(ch for ch in (val or "") if ch.isdigit())


def parse_selcom_sms(raw_text: str) -> dict[str, Any] | None:
    """Parse an incoming Selcom Pay merchant SMS.

    Returns dict(merchant, amount_tzs, trans_id, ref_id, channel, payer) or None
    if the SMS is not a valid Selcom Pay merchant receipt (e.g. LUKU/EWURA/VAT).
    """
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None
    head = "\n".join(text.splitlines()[:3]).lower()
    if "selcom pay" not in head:
        return None
    upper = text.upper()
    if any(tok in upper for tok in ("EWURA", "TRANS FEE", "VAT 18%", "LUKU")):
        return None

    m_merch = _RE_MERCHANT.search(text)
    m_amt = _RE_AMOUNT_LINE.search(text)
    m_tx = _RE_TRANS_ID.search(text)
    if not (m_merch and m_amt and m_tx):
        return None

    amt_raw = m_amt.group(1).replace(",", "")
    try:
        amt_dec = Decimal(amt_raw)
        if not amt_dec.is_finite() or amt_dec <= Decimal("0"):
            return None
        amount_tzs = int(amt_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None

    m_ref = _RE_REF.search(text)
    m_ch = _RE_CHANNEL.search(text)
    m_pay = _RE_PAYER.search(text)
    payer_clean = re.sub(r"\s+", " ", m_pay.group(1)).strip()[:120] if m_pay else ""

    return {
        "merchant": m_merch.group(1).strip(),
        "amount_tzs": amount_tzs,
        "trans_id": m_tx.group(1).strip(),
        "ref_id": m_ref.group(1).strip() if m_ref else "",
        "channel": m_ch.group(1).strip()[:80] if m_ch else "",
        "payer": payer_clean,
    }



# [SELCOM_CUSTOMER_SMS_MATCHER]
_MOBILE_CHANNEL_TOKENS = (
    "mpesa", "m-pesa", "tigo", "mixx", "yas", "airtel",
    "halo", "halopesa", "ezypesa", "t-pesa", "tpesa", "ttcl",
)
_KNOWN_BANK_NAMES = (
    "nmb", "crdb", "nbc", "absa", "dtb", "pbz", "equity", "exim",
    "stanbic", "kcb", "azania", "mkombozi", "tcb", "dcb", "akiba",
    "amana", "ncba", "uba", "gtbank", "maendeleo", "mwalimu", "access",
)
_RE_PAYER_MASKED = re.compile(r"\(([0-9]{2,6})[*xX]{2,8}([0-9]{3,4})\)")
_RE_PAYER_TAIL_FALLBACK = re.compile(r"\([^)]*?([0-9]{4})\)")
_RE_BANK_TAIL = re.compile(
    r"(?i)(?:inayoishia|ending(?:\s+in|\s+with)?|ends?\s+with|a/c|acc(?:ount)?|akaunti)"
    r"\s*(?:no\.?|namba|#|:)?\s*(?:[*xX]{2,8})?(\d{4})\b"
)
_RE_BANK_FULL_ACC = re.compile(
    r"(?i)(?:akaunti|account|a/c)\s*(?:no\.?|namba|#|:)?\s*(\d{6,18})\b"
)
_RE_MASKED_TAIL = re.compile(r"(?:\*{2,8}|[xX]{2,8})(\d{4})\b")
_RE_CUST_AMOUNT = re.compile(r"(?i)\b(?:TZS|TSH|TShs?)\.?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\b")
_SMS_SIGNAL_WORDS = (
    "selcom", "tzs", "tsh", "transid", "ref", "kumb", "akaunti", "account",
    "umelipa", "malipo", "paid", "payment", "merchant", "lipa", "tanqr",
    "mpesa", "m-pesa", "airtel", "halopesa", "mixx", "tigo", "nmb", "crdb", "nbc",
)




# [SELCOM_STRICT_AND_HEARTBEAT]
MACRO_ONLINE_WINDOW_SEC = 15 * 60
_RE_TIMESTAMP = re.compile(
    r"(?i)\b(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM))?)\b"
)
_RE_HEARTBEAT = re.compile(r"(?i)^\s*(?:DUKABOT_)?(?:HEARTBEAT_)?PING\b|^\s*DUKABOT_HEARTBEAT_PING\b")
_RE_HEARTBEAT_BATT = re.compile(r"(?i)\bbattery\s*[:=]\s*(\d{1,3})\b")


def validate_customer_selcom_sms(
    raw_text: str,
    expected_merchant: str = "",
    expected_amount_tzs: int = 0,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    """Strictly validate all 7 fields of a customer-pasted Selcom Pay SMS.

    Required:
      1) Starts with 'Selcom Pay'
      2) Merchant# <digits> (and matches expected_merchant if configured)
      3) TZS <amount> (and matches expected_amount_tzs if > 0)
      4) TransID <token>
      5) Ref <token>
      6) Channel <text> (Mobile Money ONLY; Bank channels blocked)
      7) Payer <text> + Timestamp (DD/MM/YYYY HH:MM:SS AM/PM)
    """
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None, "not_selcom", {}
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].lower().startswith("selcom pay"):
        return None, "not_selcom", {}
    upper = text.upper()
    if any(tok in upper for tok in ("EWURA", "TRANS FEE", "VAT 18%", "LUKU")):
        return None, "not_selcom", {}

    m_merch = _RE_MERCHANT.search(text)
    m_amt = _RE_AMOUNT_LINE.search(text)
    m_tx = _RE_TRANS_ID.search(text)
    m_ref = _RE_REF.search(text)
    m_ch = _RE_CHANNEL.search(text)
    m_pay = _RE_PAYER.search(text)
    m_ts = _RE_TIMESTAMP.search(text)

    missing: list[str] = []
    if not m_merch:
        missing.append("Merchant#")
    if not m_amt:
        missing.append("TZS")
    if not m_tx:
        missing.append("TransID")
    if not m_ref:
        missing.append("Ref")
    if not m_ch:
        missing.append("Channel")
    if not m_pay:
        missing.append("Payer")
    if not m_ts:
        missing.append("Tarehe/Muda")
    if missing:
        return None, "incomplete_format", {"missing": missing}

    amt_raw = m_amt.group(1).replace(",", "")
    try:
        amt_dec = Decimal(amt_raw)
        if not amt_dec.is_finite() or amt_dec <= Decimal("0"):
            return None, "incomplete_format", {"missing": ["TZS"]}
        amount_tzs = int(amt_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None, "incomplete_format", {"missing": ["TZS"]}

    merchant_val = m_merch.group(1).strip()
    channel_val = m_ch.group(1).strip()[:80]
    payer_val = re.sub(r"\s+", " ", m_pay.group(1)).strip()[:120]

    if _is_bank_channel(channel_val, payer_val):
        return None, "bank_not_allowed", {"channel": channel_val}

    exp_merch_digits = _digits_only(expected_merchant)
    got_merch_digits = _digits_only(merchant_val)
    if exp_merch_digits and got_merch_digits != exp_merch_digits:
        return None, "wrong_merchant", {"got": got_merch_digits, "expected": exp_merch_digits}

    if expected_amount_tzs > 0 and amount_tzs != int(expected_amount_tzs):
        return None, "wrong_amount", {"got": amount_tzs, "expected": int(expected_amount_tzs)}

    parsed = {
        "merchant": merchant_val,
        "amount_tzs": amount_tzs,
        "trans_id": m_tx.group(1).strip(),
        "ref_id": m_ref.group(1).strip(),
        "channel": channel_val,
        "payer": payer_val,
        "timestamp": m_ts.group(1).strip(),
    }
    return parsed, None, {}


def is_heartbeat_payload(raw_text: str) -> tuple[bool, str]:
    txt = (raw_text or "").strip()
    if not txt or not _RE_HEARTBEAT.search(txt):
        return False, ""
    m_b = _RE_HEARTBEAT_BATT.search(txt)
    batt = ""
    if m_b:
        try:
            b_int = int(m_b.group(1))
            if 0 <= b_int <= 100:
                batt = str(b_int)
        except ValueError:
            pass
    return True, batt


async def record_macro_heartbeat(db: Database, battery: str = "") -> int:
    now = int(time.time())
    await db.set_setting("selcom_macro_last_seen_ts", str(now))
    if battery:
        await db.set_setting("selcom_macro_last_battery", str(battery))
    return now


async def get_macro_online_status(db: Database) -> dict[str, Any]:
    raw_ts = await db.get_setting("selcom_macro_last_seen_ts", "0")
    batt = (await db.get_setting("selcom_macro_last_battery", "") or "").strip()
    try:
        last_ts = int(raw_ts or 0)
    except ValueError:
        last_ts = 0
    if last_ts <= 0:
        return {
            "configured": False,
            "is_online": False,
            "last_seen_ts": 0,
            "age_sec": None,
            "battery": batt,
        }
    age_sec = max(0, int(time.time()) - last_ts)
    return {
        "configured": True,
        "is_online": age_sec <= MACRO_ONLINE_WINDOW_SEC,
        "last_seen_ts": last_ts,
        "age_sec": age_sec,
        "battery": batt,
    }


def format_macro_status_line(status: dict[str, Any] | None) -> str:
    if not status or not status.get("configured"):
        return "⚪ <i>Haijawekwa Heartbeat</i>"
    age = int(status.get("age_sec") or 0)
    if age < 60:
        ago = "sasa hivi"
    elif age < 3600:
        ago = f"dak {age // 60} zilizopita"
    else:
        ago = f"saa {age // 3600} zilizopita"
    batt = status.get("battery") or ""
    batt_s = f" | 🔋 {esc(batt)}%" if batt else ""
    if status.get("is_online"):
        return f"🟢 <b>ONLINE</b> ({ago}{batt_s})"
    return f"🔴 <b>OFFLINE</b> ({ago}{batt_s})"


def is_selcom_customer_sms(raw_text: str) -> bool:
    """Return True only if the pasted text passes strict 7-field Selcom Pay Mobile Money validation."""
    _, err, _ = validate_customer_selcom_sms(raw_text)
    return err is None

def is_plausible_payment_sms(raw_text: str) -> bool:
    txt = (raw_text or "").strip()
    if len(txt) < 18:
        return False
    low = txt.lower()
    return any(w in low for w in _SMS_SIGNAL_WORDS)


def extract_sms_amounts_tzs(raw_text: str) -> list[int]:
    out: list[int] = []
    for m in _RE_CUST_AMOUNT.finditer(raw_text or ""):
        raw = m.group(1).replace(",", "")
        try:
            d = Decimal(raw)
            if d.is_finite() and d > 0:
                out.append(int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        except (InvalidOperation, ValueError):
            continue
    return out


def _is_bank_channel(channel: str, payer: str = "") -> bool:
    ch = (channel or "").lower()
    if "bank" in ch or "tips" in ch or "gepg" in ch or "tiss" in ch or "simbanking" in ch:
        return True
    if any(re.search(rf"\b{re.escape(bk)}\b", ch) for bk in _KNOWN_BANK_NAMES):
        return True
    if any(re.search(rf"\b{re.escape(tok)}\b", ch) for tok in _MOBILE_CHANNEL_TOKENS):
        return False
    m = _RE_PAYER_MASKED.search(payer or "")
    if m:
        head = m.group(1)
        if not head.startswith(("06", "07", "255")):
            return True
    return False


def _extract_payer_tail4(payer: str) -> str:
    m = _RE_PAYER_MASKED.search(payer or "")
    if m:
        return m.group(2)[-4:]
    m2 = _RE_PAYER_TAIL_FALLBACK.search(payer or "")
    return m2.group(1) if m2 else ""


def _extract_customer_account_tails(customer_sms: str) -> set[str]:
    tails: set[str] = set()
    for m in _RE_BANK_TAIL.finditer(customer_sms or ""):
        tails.add(m.group(1))
    for m in _RE_MASKED_TAIL.finditer(customer_sms or ""):
        tails.add(m.group(1))
    for m in _RE_BANK_FULL_ACC.finditer(customer_sms or ""):
        tails.add(m.group(1)[-4:])
    return tails


def _token_in_text(token: str, upper_text: str) -> bool:
    tok = (token or "").strip().upper()
    if len(tok) < 6:
        return False
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(tok)}(?![A-Z0-9])", upper_text))


def match_customer_sms_to_receipt(
    customer_sms: str,
    receipt: dict[str, Any],
    expected_amount_tzs: int,
) -> str | None:
    """Strictly match a customer-pasted Selcom Pay SMS against a merchant Mobile Money receipt.

    Bank channels are NEVER auto-matched (no shared TransID -> manual admin review only).
    Mobile money receipts must match exact TZS amount AND exact TransID (or suffix) / Ref.
    """
    text = (customer_sms or "").strip()
    if not text:
        return None
    if int(receipt.get("amount_tzs") or 0) != int(expected_amount_tzs):
        return None

    channel = str(receipt.get("channel") or "")
    payer = str(receipt.get("payer") or "")
    if _is_bank_channel(channel, payer):
        return None

    cust_amounts = extract_sms_amounts_tzs(text)
    if cust_amounts and int(expected_amount_tzs) not in cust_amounts:
        return None

    rcpt_merch = _digits_only(str(receipt.get("merchant_no") or receipt.get("merchant") or ""))
    m_cust_merch = _RE_MERCHANT.search(text)
    if rcpt_merch and m_cust_merch:
        if _digits_only(m_cust_merch.group(1)) != rcpt_merch:
            return None

    upper_text = text.upper()
    tx_id = str(receipt.get("trans_id") or "").strip().upper()
    if tx_id:
        if _token_in_text(tx_id, upper_text):
            return "trans_id"
        if "-" in tx_id:
            suffix = tx_id.split("-", 1)[1].strip()
            if _token_in_text(suffix, upper_text):
                return "trans_id"
    ref_id = str(receipt.get("ref_id") or "").strip().upper()
    if ref_id and _token_in_text(ref_id, upper_text):
        return "ref_id"

    return None

async def try_match_order_with_customer_sms(
    bot: Bot,
    db: Database,
    settings: Settings,
    verifier: Any,
    order: dict[str, Any],
    customer_sms: str,
) -> dict[str, Any] | None:
    """Try to immediately match a customer-pasted SMS against already-received Selcom receipts."""
    if (await db.get_setting("selcom_sms_auto_enabled", "1")) != "1":
        return None
    amount_tzs = int(order.get("expected_amount_tzs") or 0)
    if amount_tzs <= 0:
        return None
    try:
        auto_max_tzs = int((await db.get_setting("selcom_auto_max_tzs", "0")) or "0")
    except ValueError:
        auto_max_tzs = 0
    if auto_max_tzs > 0 and amount_tzs > auto_max_tzs:
        return None
    since_ts = max(0, int(order.get("created_at") or 0) - 900)
    receipts = await db.find_unmatched_selcom_sms_by_amount(amount_tzs, since_ts=since_ts)
    for rcpt in receipts:
        reason = match_customer_sms_to_receipt(customer_sms, rcpt, amount_tzs)
        if reason:
            lbl = "Auto-SMS (Bank Match)" if reason == "bank_account" else "Auto-SMS (Customer SMS)"
            res = await _finalize_sms_order(
                bot, db, settings, verifier, int(order["id"]), rcpt, int(rcpt["id"]), auto_label=lbl
            )
            if res:
                return res
    return None


async def try_match_topup_with_customer_sms(
    bot: Bot,
    db: Database,
    settings: Settings,
    topup: dict[str, Any],
    customer_sms: str,
) -> dict[str, Any] | None:
    """Try to immediately match a customer-pasted SMS for a Wallet Top-Up."""
    if (await db.get_setting("selcom_sms_auto_enabled", "1")) != "1":
        return None
    amount_tzs = int(topup.get("expected_amount_tzs") or 0)
    if amount_tzs <= 0:
        return None
    try:
        auto_max_tzs = int((await db.get_setting("selcom_auto_max_tzs", "0")) or "0")
    except ValueError:
        auto_max_tzs = 0
    if auto_max_tzs > 0 and amount_tzs > auto_max_tzs:
        return None
    since_ts = max(0, int(topup.get("created_at") or 0) - 900)
    receipts = await db.find_unmatched_selcom_sms_by_amount(amount_tzs, since_ts=since_ts)
    for rcpt in receipts:
        reason = match_customer_sms_to_receipt(customer_sms, rcpt, amount_tzs)
        if reason:
            res = await _finalize_sms_topup(
                bot, db, settings, int(topup["id"]), rcpt, int(rcpt["id"])
            )
            if res:
                return res
    return None


async def _notify_operators(
    bot: Bot,
    settings: Settings,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    for op_id in settings.operator_ids:
        try:
            await bot.send_message(
                chat_id=op_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.debug("SMS admin alert failed for %s: %s", op_id, exc)


async def _finalize_sms_order(
    bot: Bot,
    db: Database,
    settings: Settings,
    verifier: Any,
    order_id: int,
    parsed: dict[str, Any],
    receipt_id: int,
    auto_label: str = "Auto-SMS",
    admin_id: int = 0,
    allow_self: bool = True,
) -> dict[str, Any] | None:
    """Atomically claim SMS receipt & fulfill matching SELCOM_LIPA order via standard delivery pipeline (C3)."""
    if hasattr(verifier, "approve_selcom_sms_order"):
        res = await verifier.approve_selcom_sms_order(
            bot,
            order_id=order_id,
            receipt_id=receipt_id,
            trans_id=str(parsed["trans_id"]),
            admin_id=admin_id,
            allow_self=allow_self,
        )
        if not res:
            return None
    else:
        ok_prep = await db.prepare_selcom_order_for_sms_approval(
            order_id, grace_minutes=settings.late_payment_grace_minutes
        )
        if not ok_prep:
            return None
        res = await verifier.approve_manual(bot, order_id, admin_id=admin_id, allow_self=allow_self)
        if not res:
            return None
        await db.attach_selcom_sms_to_order(order_id, parsed["trans_id"])
        await db.update_selcom_sms_receipt(receipt_id, "MATCHED", matched_order_id=order_id)
    order = res["order"]
    deliv_tag = "✅ Delivered" if res.get("delivered") else ("⚠️ Paid (No Stock)" if res.get("out_of_stock") else "⏳ Delivery Queued")
    alert = (
        f"🤖 <b>Selcom {esc(auto_label)} — Order Approved!</b>\n\n"
        f"<blockquote>🧾 <b>Order:</b> <code>#{esc(order['order_code'])}</code>\n"
        f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
        f"💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
        f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
        f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
        f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}\n"
        f"📬 <b>Status:</b> {deliv_tag}</blockquote>"
    )
    await _notify_operators(bot, settings, alert)
    return res


async def _finalize_sms_topup(
    bot: Bot,
    db: Database,
    settings: Settings,
    topup_id: int,
    parsed: dict[str, Any],
    receipt_id: int,
    admin_id: int = 0,
) -> dict[str, Any] | None:
    if hasattr(db, "approve_selcom_sms_topup_atomic"):
        res = await db.approve_selcom_sms_topup_atomic(
            topup_id=topup_id,
            receipt_id=receipt_id,
            trans_id=str(parsed["trans_id"]),
            admin_id=admin_id,
            grace_minutes=settings.late_payment_grace_minutes,
        )
        if not res:
            return None
    else:
        ok_prep = await db.prepare_selcom_topup_for_sms_approval(
            topup_id, grace_minutes=settings.late_payment_grace_minutes
        )
        if not ok_prep:
            return None
        res = await db.approve_manual_topup_atomic(topup_id, admin_id=admin_id)
        if not res:
            return None
        await db.update_selcom_sms_receipt(receipt_id, "MATCHED", matched_topup_id=topup_id)
    t_done = res["topup"]
    u_lang = await db.get_user_lang(t_done["user_id"])
    u_txt = (
        f"✅ <b>Wallet Imeongezwa Salio Kiotomatiki!</b>\n\n"
        f"<blockquote>🧾 <b>Ref:</b> #{esc(t_done['topup_code'])}\n"
        f"💵 <b>Kiasi:</b> <b>+{res['credited_usdt']:.2f} USDT</b>\n"
        f"💰 <b>Salio Jipya la Wallet:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>"
        if u_lang == "sw"
        else f"✅ <b>Wallet Top-Up Auto-Confirmed!</b>\n\n"
        f"<blockquote>🧾 <b>Ref:</b> #{esc(t_done['topup_code'])}\n"
        f"💵 <b>Added:</b> <b>+{res['credited_usdt']:.2f} USDT</b>\n"
        f"💰 <b>New Wallet Balance:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>"
    )
    try:
        await bot.send_message(chat_id=t_done["chat_id"], text=u_txt, parse_mode=ParseMode.HTML)
    except TelegramError:
        pass
    mid = t_done.get("payment_message_id")
    if mid:
        try:
            await bot.edit_message_text(
                chat_id=t_done["chat_id"],
                message_id=int(mid),
                text=f"✅ <b>Top-Up #{esc(t_done['topup_code'])} — paid (+{res['credited_usdt']:.2f} USDT).</b>",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
    alert = (
        f"🤖 <b>Selcom Auto-SMS — Wallet Top-Up Credited!</b>\n\n"
        f"<blockquote>🧾 <b>Top-Up:</b> <code>#{esc(t_done['topup_code'])}</code>\n"
        f"💰 <b>Paid:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS (+{res['credited_usdt']:.2f} USDT)\n"
        f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
        f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>"
    )
    await _notify_operators(bot, settings, alert)
    return res


async def process_incoming_selcom_sms(
    bot: Bot,
    db: Database,
    settings: Settings,
    verifier: Any,
    raw_text: str,
    sender: str = "",
) -> dict[str, Any]:
    """Validate, deduplicate, match, and auto-fulfill an incoming Selcom Pay SMS."""
    # [MACRO_HEARTBEAT_INTERCEPT]
    is_hb, hb_batt = is_heartbeat_payload(raw_text)
    if is_hb:
        ts = await record_macro_heartbeat(db, battery=hb_batt)
        return {"ok": True, "status": "pong", "ts": ts, "battery": hb_batt}

    parsed = parse_selcom_sms(raw_text)
    if not parsed:
        return {"ok": True, "status": "ignored_format"}

    await record_macro_heartbeat(db)

    expected_merchant = _digits_only(settings.selcom_lipa_number)
    got_merchant = _digits_only(parsed["merchant"])
    if not expected_merchant or got_merchant != expected_merchant:
        logger.info("Ignoring Selcom SMS for unconfigured/different merchant %s (expected %s)", got_merchant, expected_merchant or "NONE")
        return {"ok": True, "status": "ignored_merchant", "merchant": got_merchant}

    receipt_id = await db.record_selcom_sms(parsed, raw_text[:1000])
    if receipt_id is None:
        return {"ok": True, "status": "duplicate", "trans_id": parsed["trans_id"]}

    auto_on = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
    if not auto_on:
        await db.update_selcom_sms_receipt(receipt_id, "LOGGED_AUTO_OFF")
        await _notify_operators(
            bot,
            settings,
            f"📩 <b>Selcom SMS Received (Auto-Approve OFF)</b>\n\n"
            f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
            f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
            f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
            f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
            "Tumia /sms kuwasha Auto-Approve.",
        )
        return {"ok": True, "status": "logged_auto_off", "receipt_id": receipt_id}

    orders = await db.find_matching_selcom_orders(
        parsed["amount_tzs"], grace_minutes=settings.late_payment_grace_minutes
    )
    topups = await db.find_matching_selcom_topups(
        parsed["amount_tzs"], grace_minutes=settings.late_payment_grace_minutes
    )
    # [BANK_MANUAL_ONLY_GUARD]
    if _is_bank_channel(parsed.get("channel") or "", parsed.get("payer") or ""):
        cand_total = len(orders) + len(topups)
        if cand_total > 0:
            await db.update_selcom_sms_receipt(receipt_id, "AMBIGUOUS")
            rows: list[list[InlineKeyboardButton]] = []
            for o in orders[:5]:
                rows.append([
                    make_button(
                        f"✅ Approve #{o['order_code']} ({o['product_name_snapshot'][:18]})",
                        f"sms:ok:{receipt_id}:{o['id']}",
                        "success",
                    )
                ])
            for tp in topups[:3]:
                rows.append([
                    make_button(
                        f"✅ Credit TopUp #{tp['topup_code']} (${tp['amount_usdt']})",
                        f"sms:tp:{receipt_id}:{tp['id']}",
                        "success",
                    )
                ])
            rows.append([InlineKeyboardButton(text="🙈 Ignore SMS", callback_data=f"sms:ign:{receipt_id}")])
            alert = (
                f"🏦 <b>Selcom SMS — Bank Payment (Manual Review Only)</b>\n\n"
                f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
                f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
                f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
                f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
                "Malipo ya Benki hayapitishwi kiotomatiki kwa usalama. Hakiki kwa mkono:"
            )
            await _notify_operators(bot, settings, alert, reply_markup=InlineKeyboardMarkup(rows))
        else:
            await db.update_selcom_sms_receipt(receipt_id, "UNMATCHED")
            alert = (
                f"🏦 <b>Selcom SMS — Bank Payment (No Open Order)</b>\n\n"
                f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
                f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
                f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
                f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
                "<i>Malipo ya Benki yamezuiwa auto-approve.</i>"
            )
            await _notify_operators(bot, settings, alert)
        return {"ok": True, "status": "bank_manual", "candidates": cand_total}

    # 1. Exact disambiguation via customer-pasted SMS (Mobile TransID/Ref OR Bank account tail4)
    sms_matched_orders = [
        o for o in orders
        if o.get("customer_sms_text")
        and match_customer_sms_to_receipt(o["customer_sms_text"], parsed, int(o.get("expected_amount_tzs") or 0))
    ]
    sms_matched_topups = [
        tp for tp in topups
        if tp.get("customer_sms_text")
        and match_customer_sms_to_receipt(tp["customer_sms_text"], parsed, int(tp.get("expected_amount_tzs") or 0))
    ]
    raw_open_count = len(orders) + len(topups)
    strict_mode = (await db.get_setting("selcom_require_customer_sms", "1")) == "1"
    has_exact_sms = (len(sms_matched_orders) + len(sms_matched_topups) == 1)
    if has_exact_sms:
        orders, topups = sms_matched_orders, sms_matched_topups
    elif strict_mode:
        orders, topups = [], []
    total_matches = len(orders) + len(topups)

    try:
        auto_max_tzs = int((await db.get_setting("selcom_auto_max_tzs", "0")) or "0")
    except ValueError:
        auto_max_tzs = 0
    over_auto_cap = auto_max_tzs > 0 and int(parsed["amount_tzs"]) > auto_max_tzs

    if not over_auto_cap and total_matches == 1 and len(orders) == 1:
        res = await _finalize_sms_order(bot, db, settings, verifier, int(orders[0]["id"]), parsed, receipt_id)
        if res:
            return {"ok": True, "status": "matched_order", "order_id": int(orders[0]["id"])}
        await db.update_selcom_sms_receipt(receipt_id, "UNMATCHED")
        await _notify_operators(
            bot,
            settings,
            f"⚠️ <b>Selcom SMS — Malipo Hayakukamilisha Oda</b>\n\n"
            f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
            f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
            f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
            f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
            "<i>Oda iliyolingana ilishafungwa au imeshapitishwa awali. Hakiki malipo haya (unaweza kuweka wallet).</i>",
        )
        return {"ok": True, "status": "already_decided"}

    if not over_auto_cap and total_matches == 1 and len(topups) == 1:
        res = await _finalize_sms_topup(bot, db, settings, int(topups[0]["id"]), parsed, receipt_id)
        if res:
            return {"ok": True, "status": "matched_topup", "topup_id": int(topups[0]["id"])}
        await db.update_selcom_sms_receipt(receipt_id, "UNMATCHED")
        await _notify_operators(
            bot,
            settings,
            f"⚠️ <b>Selcom SMS — Malipo Hayakukamilisha Top-Up</b>\n\n"
            f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
            f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
            f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
            "<i>Top-Up iliyolingana ilishafungwa au imeshapitishwa awali. Hakiki malipo haya!</i>",
        )
        return {"ok": True, "status": "already_decided"}

    if total_matches > 1 or (over_auto_cap and total_matches == 1):
        await db.update_selcom_sms_receipt(receipt_id, "AMBIGUOUS")
        rows: list[list[InlineKeyboardButton]] = []
        for o in orders[:5]:
            rows.append([
                make_button(
                    f"✅ Approve #{o['order_code']} ({o['product_name_snapshot'][:18]})",
                    f"sms:ok:{receipt_id}:{o['id']}",
                    "success",
                )
            ])
        for tp in topups[:3]:
            rows.append([
                make_button(
                    f"✅ Credit TopUp #{tp['topup_code']} (${tp['amount_usdt']})",
                    f"sms:tp:{receipt_id}:{tp['id']}",
                    "success",
                )
            ])
        rows.append([InlineKeyboardButton(text="🙈 Ignore SMS", callback_data=f"sms:ign:{receipt_id}")])
        alert = (
            f"⚠️ <b>Selcom SMS — Multiple Matching Orders ({total_matches})</b>\n\n"
            f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
            f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
            f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
            f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
            "Chagua oda sahihi hapa chini (bot haikubahatisha ili kuzuia makosa):"
        )
        await _notify_operators(bot, settings, alert, reply_markup=InlineKeyboardMarkup(rows))
        return {"ok": True, "status": "ambiguous", "candidates": total_matches}

    if strict_mode and raw_open_count > 0:
        # Leave in RECEIVED so customer pasting SMS within 90s auto-matches quietly;
        # verifier housekeeping promotes unclaimed receipts to UNMATCHED & alerts after 90s.
        return {"ok": True, "status": "awaiting_customer_sms", "receipt_id": receipt_id}

    await db.update_selcom_sms_receipt(receipt_id, "UNMATCHED")
    alert = (
        f"📩 <b>Selcom SMS — No Open Matching Order</b>\n\n"
        f"<blockquote>💰 <b>Amount:</b> <code>{__fmt_tzs(parsed['amount_tzs'])}</code> TZS\n"
        f"🔑 <b>TransID:</b> <code>{esc(parsed['trans_id'])}</code>\n"
        f"📡 <b>Channel:</b> {esc(parsed.get('channel') or '-')}\n"
        f"👤 <b>Payer:</b> {esc(parsed.get('payer') or '-')}</blockquote>\n"
        "<i>Hakuna oda ya wazi yenye kiasi hiki (huenda ni malipo binafsi au oda imekwisha muda).</i>"
    )
    await _notify_operators(bot, settings, alert)
    return {"ok": True, "status": "unmatched"}


class SmsWebhookServer:
    """Lightweight stdlib asyncio HTTP listener for Android SMS Forwarder."""

    def __init__(self, bot: Bot, db: Database, settings: Settings, verifier: Any) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.verifier = verifier
        self._server: asyncio.AbstractServer | None = None
        self._conn_sem = asyncio.Semaphore(40)
        self._auth_fails: dict[str, list[float]] = {}
        self._auth_locks: dict[str, float] = {}
        self._global_auth_fails: list[float] = []
        self._last_global_alert: float = 0.0
        self._bg_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        host = self.settings.selcom_sms_webhook_host
        port = self.settings.selcom_sms_webhook_port
        self._server = await asyncio.start_server(self._handle_client, host, port)
        logger.info("Selcom SMS webhook listening on %s:%s", host, port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("Selcom SMS webhook stopped.")
        if self._bg_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*list(self._bg_tasks), return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        payload: dict[str, Any],
        *,
        accept_encoding: str = "",
    ) -> None:
        import gzip as _gzip
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        enc_hdr = ""
        if "gzip" in accept_encoding.lower() and len(body) >= 512:
            if len(body) >= 4096:
                body = await asyncio.to_thread(_gzip.compress, body, 5)
            else:
                body = _gzip.compress(body, compresslevel=5)
            enc_hdr = "Content-Encoding: gzip\r\nVary: Accept-Encoding\r\n"
        resp = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"{enc_hdr}"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()

    _TRUSTED_NETS = (
        ipaddress.ip_network("127.0.0.0/8"),
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("::1/128"),
        ipaddress.ip_network("fc00::/7"),
    )

    @classmethod
    def _is_trusted_proxy_ip(cls, ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str.split("%", 1)[0])
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            return any(addr in net for net in cls._TRUSTED_NETS)
        except ValueError:
            return False

    def _client_key(self, headers: dict[str, str], writer: asyncio.StreamWriter) -> str:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else "unknown"
        is_trusted_proxy = self._is_trusted_proxy_ip(peer_ip)
        if is_trusted_proxy:
            xff_parts = [p.strip() for p in (headers.get("x-forwarded-for") or "").split(",") if p.strip()]
            if xff_parts:
                return xff_parts[-1][:64]
            real_ip = (headers.get("x-real-ip") or "").strip()
            if real_ip:
                return real_ip[:64]
        return peer_ip[:64]

    def _is_auth_locked(self, key: str) -> bool:
        return time.monotonic() < self._auth_locks.get(key, 0.0)

    def _record_auth_fail(self, key: str) -> bool:
        """Record bad auth attempt per IP & globally. Returns True if distributed spike alert should fire."""
        now = time.monotonic()
        stamps = [t for t in self._auth_fails.get(key, []) if now - t < 300.0]
        stamps.append(now)
        self._auth_fails[key] = stamps
        if len(stamps) >= 10:
            self._auth_locks[key] = now + 300.0
            self._auth_fails[key] = []
        if len(self._auth_fails) > 256:
            self._auth_fails = {k: v for k, v in self._auth_fails.items() if v and now - v[-1] < 300.0}
        if len(self._auth_locks) > 256:
            self._auth_locks = {k: v for k, v in self._auth_locks.items() if v > now}
        self._global_auth_fails = [t for t in self._global_auth_fails if now - t < 300.0]
        self._global_auth_fails.append(now)
        if len(self._global_auth_fails) >= 30 and (now - self._last_global_alert) >= 600.0:
            self._last_global_alert = now
            return True
        return False

    async def _read_http_body(self, reader: asyncio.StreamReader, headers: dict[str, str], *, max_bytes: int = _MAX_BODY_BYTES) -> tuple[bytes | None, tuple[int, str, str] | None]:
        if "chunked" in headers.get("transfer-encoding", "").lower():
            buf = bytearray()
            while True:
                sz_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=10.0)
                try:
                    chunk_sz = int(sz_line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    return None, (400, "Bad Request", "bad_chunk")
                if chunk_sz < 0:
                    return None, (400, "Bad Request", "bad_chunk")
                if chunk_sz == 0:
                    try:
                        await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=2.0)
                    except Exception:
                        pass
                    break
                if len(buf) + chunk_sz > max_bytes:
                    return None, (413, "Payload Too Large", "too_large")
                buf.extend(await asyncio.wait_for(reader.readexactly(chunk_sz), timeout=10.0))
                await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
            return bytes(buf), None
        try:
            content_len = int(headers.get("content-length", "0"))
        except ValueError:
            content_len = 0
        if content_len <= 0 or content_len > max_bytes:
            return None, (400, "Bad Request", "invalid_length")
        return await asyncio.wait_for(reader.readexactly(content_len), timeout=(30.0 if max_bytes > _MAX_BODY_BYTES else 10.0)), None

    async def _handle_dalipay_webhook(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
    ) -> None:
        from app.dalipay import parse_webhook_payload, verify_webhook_signature

        ckey = self._client_key(headers, writer)
        if self._is_auth_locked(ckey):
            await self._send_json(writer, 429, "Too Many Requests", {"ok": False, "error": "rate_limited"})
            return

        cb_secret = (getattr(self.settings, "dalipay_callback_secret", "") or "").strip()
        if not cb_secret:
            await self._send_json(writer, 403, "Forbidden", {"ok": False, "error": "invalid_signature"})
            return

        body_bytes, err = await self._read_http_body(reader, headers)
        if err is not None or body_bytes is None:
            code, reason, err_code = err or (400, "Bad Request", "bad_body")
            await self._send_json(writer, code, reason, {"ok": False, "error": err_code})
            return

        sig = headers.get("x-signature") or headers.get("x-dalipay-signature") or ""
        if not verify_webhook_signature(body_bytes, sig, cb_secret):
            if self._record_auth_fail(ckey):
                logger.warning("Dalipay webhook distributed auth failure spike (>=30 fails / 5m); last=%s", ckey)
                t_al = asyncio.create_task(
                    _notify_operators(
                        self.bot,
                        self.settings,
                        f"🚨 <b>Dalipay Webhook Brute-Force Spike</b>\n"
                        f"<blockquote>30+ failed signature attempts in 5 min (latest IP: <code>{esc(ckey)}</code>). "
                        "Per-IP lockout active.</blockquote>",
                    )
                )
                self._bg_tasks.add(t_al)
                t_al.add_done_callback(self._bg_tasks.discard)
            logger.warning("Dalipay webhook rejected: invalid X-Signature from %s", ckey)
            await self._send_json(writer, 403, "Forbidden", {"ok": False, "error": "invalid_signature"})
            return

        evt = parse_webhook_payload(body_bytes)
        if not evt:
            await self._send_json(writer, 400, "Bad Request", {"ok": False, "error": "invalid_payload"})
            return

        task = asyncio.create_task(self.verifier.handle_dalipay_event(self.bot, evt))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=15.0)
            await self._send_json(writer, 200, "OK", result)
        except asyncio.TimeoutError:
            logger.warning("Dalipay webhook processing exceeded 15s; continuing in background")
            await self._send_json(writer, 200, "OK", {"ok": True, "status": "processing_async"})

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with self._conn_sem:
            try:
                await asyncio.wait_for(self._handle_client_inner(reader, writer), timeout=25.0)
            except asyncio.TimeoutError:
                try:
                    await self._send_json(writer, 408, "Request Timeout", {"ok": False, "error": "timeout"})
                except Exception:
                    pass
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _handle_client_inner(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            return
        try:
            head_text = raw_head.decode("iso-8859-1", errors="replace")
            lines = head_text.split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                await self._send_json(writer, 400, "Bad Request", {"ok": False, "error": "bad_request"})
                return
            method, target = req_parts[0].upper(), req_parts[1]
            parsed_url = urlsplit(target)
            path = parsed_url.path.rstrip("/") or "/"
            qparams = parse_qs(parsed_url.query)

            headers: dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "GET" and path == "/health":
                await self._send_json(writer, 200, "OK", {"ok": True, "service": "selcom-sms-webhook"})
                return

            if method == "GET" and path == "/favicon.ico":
                writer.write(b"HTTP/1.1 204 No Content\r\nCache-Control: public, max-age=86400\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return

            if method == "GET" and path == "/app":
                try:
                    from app.webapp_api import load_webapp_html_cached
                    raw_html, gz_html, etag = load_webapp_html_cached()
                    ua_s = (headers.get("user-agent") or "-")[:50]
                    if (headers.get("if-none-match") or "").strip() == etag:
                        logger.info("Mini App GET /app -> 304 (ua=%s)", ua_s)
                        writer.write(
                            f"HTTP/1.1 304 Not Modified\r\nETag: {etag}\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n".encode("ascii")
                        )
                        await writer.drain()
                        return
                    use_gz = "gzip" in (headers.get("accept-encoding") or "").lower()
                    body_h = gz_html if use_gz else raw_html
                    enc_h = "Content-Encoding: gzip\r\nVary: Accept-Encoding\r\n" if use_gz else ""
                    logger.info("Mini App GET /app -> 200 (gz=%s len=%d ua=%s)", use_gz, len(body_h), ua_s)
                    hdr = (
                        "HTTP/1.1 200 OK\r\n"
                        "Content-Type: text/html; charset=utf-8\r\n"
                        f"{enc_h}"
                        f"ETag: {etag}\r\n"
                        "X-Content-Type-Options: nosniff\r\n"
                        "Referrer-Policy: no-referrer\r\n"
                        "Permissions-Policy: camera=(), microphone=(), geolocation=()\r\n"
                        "Cache-Control: no-cache\r\n"
                        "Content-Security-Policy: default-src 'self' https://telegram.org; script-src 'self' 'unsafe-inline' https://telegram.org https://challenges.cloudflare.com; frame-src 'self' https://challenges.cloudflare.com; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; media-src 'self' blob: data:; connect-src 'self' https://challenges.cloudflare.com; img-src 'self' data: blob: https:; frame-ancestors https://web.telegram.org https://*.telegram.org;\r\n"
                        f"Content-Length: {len(body_h)}\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("ascii")
                    writer.write(hdr + body_h)
                    await writer.drain()
                except OSError:
                    await self._send_json(writer, 404, "Not Found", {"ok": False, "error": "webapp_missing"})
                return

            if path.startswith("/api/shop/") and method in ("GET", "POST"):
                from app.webapp_api import handle_webapp_api
                req_body: bytes | None = None
                if method == "POST":
                    _has_auth_hdr = bool(
                        (headers.get("authorization") or "").strip()
                        or (headers.get("x-telegram-init-data") or "").strip()
                    )
                    _lim_b = (16 * 1024 * 1024) if (path == "/api/shop/support-media" and _has_auth_hdr) else _MAX_BODY_BYTES
                    req_body, body_err = await self._read_http_body(reader, headers, max_bytes=_lim_b)
                    if body_err is not None or req_body is None:
                        code, reason, err_code = body_err or (400, "Bad Request", "bad_body")
                        await self._send_json(writer, code, reason, {"ok": False, "error": err_code})
                        return
                _t0 = time.monotonic()
                try:
                    code, reason, out_obj = await handle_webapp_api(
                        method=method,
                        path=path,
                        qparams=qparams,
                        headers=headers,
                        body_bytes=req_body,
                        bot=self.bot,
                        db=self.db,
                        settings=self.settings,
                        verifier=self.verifier,
                        bg_tasks=self._bg_tasks,
                    )
                except Exception as _wexc:  # noqa: BLE001
                    logger.exception("Mini App API error on %s %s", method, path)
                    code, reason, out_obj = 500, "Internal Server Error", {
                        "ok": False,
                        "error": f"server_error:{type(_wexc).__name__}",
                    }
                _ms = int((time.monotonic() - _t0) * 1000)
                logger.info("Mini App %s %s -> %s (%dms)", method, path, code, _ms)
                await self._send_json(
                    writer, code, reason, out_obj,
                    accept_encoding=headers.get("accept-encoding") or "",
                )
                return

            if method == "POST" and path in ("/webhook/dalipay", "/dalipay/webhook"):
                await self._handle_dalipay_webhook(reader, writer, headers)
                return

            if method != "POST" or path not in ("/webhook/selcom-sms", "/dukabot-sms"):
                await self._send_json(writer, 404, "Not Found", {"ok": False, "error": "not_found"})
                return

            ckey = self._client_key(headers, writer)
            if self._is_auth_locked(ckey):
                await self._send_json(writer, 429, "Too Many Requests", {"ok": False, "error": "rate_limited"})
                return

            from app.services.webhook_security_service import summarize_webhook_auth_decision

            expected_secret = (self.settings.selcom_sms_webhook_secret or "").strip()
            auth_dec = summarize_webhook_auth_decision(expected_secret, headers, qparams)
            if auth_dec["via_legacy_query"]:
                logger.warning("SMS webhook secret passed via URL query string; migrate MacroDroid to X-Webhook-Secret header and unset ALLOW_LEGACY_QUERY_SECRET.")
            if not auth_dec["authorized"]:
                spike = self._record_auth_fail(ckey)
                if spike:
                    logger.warning("SMS webhook distributed auth failure spike (>=30 fails / 5m); last=%s", ckey)
                    t_al = asyncio.create_task(
                        _notify_operators(
                            self.bot,
                            self.settings,
                            f"🚨 <b>SMS Webhook Brute-Force Spike</b>\n"
                            f"<blockquote>30+ failed auth attempts in 5 min (latest IP: <code>{esc(ckey)}</code>). "
                            "Per-IP lockout active; legitimate MacroDroid requests remain unaffected.</blockquote>",
                        )
                    )
                    self._bg_tasks.add(t_al)
                    t_al.add_done_callback(self._bg_tasks.discard)
                await self._send_json(writer, 403, "Forbidden", {"ok": False, "error": "unauthorized"})
                return

            body_bytes, body_err = await self._read_http_body(reader, headers)
            if body_err is not None or body_bytes is None:
                code, reason, err_code = body_err or (400, "Bad Request", "bad_body")
                await self._send_json(writer, code, reason, {"ok": False, "error": err_code})
                return
            body_str = body_bytes.decode("utf-8", errors="replace").strip()
            ctype = headers.get("content-type", "").lower()

            sms_text = ""
            sender = ""
            if "application/json" in ctype or body_str.startswith("{"):
                try:
                    data = json.loads(body_str)
                    if isinstance(data, dict):
                        sms_text = str(
                            data.get("text")
                            or data.get("message")
                            or data.get("msg")
                            or data.get("body")
                            or data.get("content")
                            or data.get("sms")
                            or ""
                        )
                        sender = str(data.get("from") or data.get("sender") or data.get("address") or "")
                except json.JSONDecodeError:
                    sms_text = body_str
            elif "application/x-www-form-urlencoded" in ctype:
                form = parse_qs(body_str)
                for k in ("text", "message", "msg", "body", "content", "sms"):
                    if form.get(k):
                        sms_text = form[k][0]
                        break
                for k in ("from", "sender", "address"):
                    if form.get(k):
                        sender = form[k][0]
                        break
            else:
                sms_text = body_str

            task = asyncio.create_task(
                process_incoming_selcom_sms(
                    self.bot, self.db, self.settings, self.verifier, sms_text, sender=sender
                )
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            try:
                result = await asyncio.wait_for(asyncio.shield(task), timeout=18.0)
                await self._send_json(writer, 200, "OK", result)
            except asyncio.TimeoutError:
                logger.warning("SMS webhook processing exceeded 18s; continuing delivery in background")
                await self._send_json(writer, 202, "Accepted", {"ok": True, "status": "processing_async"})
        except Exception as exc:  # noqa: BLE001
            logger.exception("SMS webhook error: %s", exc)
            try:
                await self._send_json(writer, 500, "Internal Server Error", {"ok": False, "error": "server_error"})
            except Exception:
                pass


def _sms_panel_text(
    auto_on: bool,
    webhook_active: bool,
    merchant: str,
    recent: list[dict[str, Any]],
    macro_status: dict[str, Any] | None = None,
    strict_sms: bool = False,
    webhook_url: str = "",
) -> str:
    url_line = f"\n🪝 <b>Webhook URL:</b> <code>{esc(webhook_url)}</code>" if webhook_url else ""
    lines = [
        "📲 <b>Auto-Lipa Namba SMS Monitor</b>\n",
        "<blockquote>"
        f"🤖 <b>Auto-Approve:</b> {'🟢 ON' if auto_on else '🔴 OFF'}\n"
        f"🛡️ <b>Strict TransID Only:</b> {'🟢 ON (Anti-Hijack)' if strict_sms else '⚪ OFF (Amount + TransID)'}\n"
        f"🌐 <b>Webhook Listener:</b> {'🟢 ACTIVE' if webhook_active else '🔴 OFF (set Secret in Setup)'}\n"
        f"📱 <b>MacroDroid:</b> {format_macro_status_line(macro_status)}\n"
        f"🏪 <b>Lipa Namba Filter:</b> <code>{esc(merchant or 'NOT SET')}</code>"
        f"{url_line}"
        "</blockquote>\n",
    ]
    if recent:
        lines.append("<b>SMS 6 za Mwisho:</b>")
        for r in recent[:6]:
            lines.append(
                f"• <code>{__fmt_tzs(r['amount_tzs'])} TZS</code> | <code>{esc(r['trans_id'])}</code> — <b>{esc(r['status'])}</b>"
            )
    else:
        lines.append("<i>Bado hakuna SMS ya Selcom Pay iliyopokelewa.</i>")
    return "\n".join(lines)


def _sms_panel_kb(auto_on: bool, strict_sms: bool = False, is_owner: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [make_button("🔴 Zima Auto-SMS" if auto_on else "🟢 Washa Auto-SMS", "sms:toggle", "danger" if auto_on else "success")],
        [InlineKeyboardButton(
            text="🛡️ Strict TransID Mode: ON → Zima" if strict_sms else "🛡️ Strict TransID Mode: OFF → Washa",
            callback_data="sms:strict",
        )],
    ]
    if is_owner:
        rows.append([InlineKeyboardButton(text="🔧 Edit Domain / SMS Secret", callback_data="cfg:sec:selcom")])
    rows.append([InlineKeyboardButton(text="🔄 Onyesha Upya", callback_data="sms:refresh")])
    rows.append([InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


async def sms_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    bd = context.application.bot_data
    settings: Settings = bd["settings"]
    db: Database = bd["db"]
    if not settings.is_operator(user.id):
        return
    auto_on = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
    strict_sms = (await db.get_setting("selcom_require_customer_sms", "1")) == "1"
    recent = await db.list_recent_selcom_sms(6)
    active = bool(bd.get("sms_server"))
    from app.handlers.setup import _resolve_webhook_domain
    _s_dom = _resolve_webhook_domain(settings)
    _s_url = f"https://{_s_dom}/webhook/selcom-sms" if _s_dom else ""
    await update.effective_message.reply_text(
        _sms_panel_text(auto_on, active, settings.selcom_lipa_number, recent, await get_macro_online_status(db), strict_sms=strict_sms, webhook_url=_s_url),
        parse_mode=ParseMode.HTML,
        reply_markup=_sms_panel_kb(auto_on, strict_sms=strict_sms, is_owner=settings.is_owner(user.id)),
    )


async def sms_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    settings: Settings = bd["settings"]
    db: Database = bd["db"]
    verifier = bd["verifier"]
    if not settings.is_operator(user.id):
        await query.answer("Unauthorized.", show_alert=True)
        return
    if query.message and query.message.chat.type != "private":
        await query.answer("Use SMS monitor in private chat.", show_alert=True)
        return

    data = query.data or ""
    is_owner = settings.is_owner(user.id)
    if data in ("sms:toggle", "sms:strict", "sms:refresh"):
        if data in ("sms:toggle", "sms:strict"):
            if not is_owner:
                await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
                return
            if not await check_tfa_gate(query, user, context):
                return
            if data == "sms:toggle":
                cur = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
                new_val = "0" if cur else "1"
                await db.set_setting("selcom_sms_auto_enabled", new_val)
                await record_audit(db, settings, user, "SMS_AUTO_TOGGLE", f"enabled={new_val}")
                await query.answer("Auto-SMS OFF" if cur else "Auto-SMS ON")
            else:
                cur_s = (await db.get_setting("selcom_require_customer_sms", "1")) == "1"
                new_s = "0" if cur_s else "1"
                await db.set_setting("selcom_require_customer_sms", new_s)
                await record_audit(db, settings, user, "SMS_STRICT_TOGGLE", f"strict={new_s}")
                await query.answer("Strict TransID Mode OFF" if cur_s else "Strict TransID Mode ON")
        else:
            await query.answer("Refreshed")
        auto_on = (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
        strict_sms = (await db.get_setting("selcom_require_customer_sms", "1")) == "1"
        recent = await db.list_recent_selcom_sms(6)
        active = bool(bd.get("sms_server"))
        try:
            from app.handlers.setup import _resolve_webhook_domain
            _s_dom = _resolve_webhook_domain(settings)
            _s_url = f"https://{_s_dom}/webhook/selcom-sms" if _s_dom else ""
            await query.edit_message_text(
                _sms_panel_text(auto_on, active, settings.selcom_lipa_number, recent, await get_macro_online_status(db), strict_sms=strict_sms, webhook_url=_s_url),
                parse_mode=ParseMode.HTML,
                reply_markup=_sms_panel_kb(auto_on, strict_sms=strict_sms, is_owner=is_owner),
            )
        except TelegramError:
            pass
        return

    parts = data.split(":")
    action = parts[1] if len(parts) > 2 else ""
    try:
        receipt_id = int(parts[2])
    except (IndexError, ValueError):
        await query.answer()
        return

    receipt = await db.get_selcom_sms_receipt(receipt_id)
    if not receipt:
        await query.answer("Receipt not found.", show_alert=True)
        return

    if receipt["status"] not in ("AMBIGUOUS", "UNMATCHED", "LOGGED_AUTO_OFF"):
        await query.answer(f"Already processed ({receipt['status']}).", show_alert=True)
        return

    if action == "ign":
        if not is_owner:
            await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
            return
        ok_ign = await db.update_selcom_sms_receipt(receipt_id, "IGNORED")
        if not ok_ign:
            await query.answer("Already processed.", show_alert=True)
            return
        await record_audit(db, settings, user, "SMS_IGNORE", f"receipt={receipt_id}", f"tx={receipt['trans_id']}")
        await query.answer("SMS ignored.")
        try:
            await query.edit_message_text(
                f"🙈 <b>Selcom SMS Ignored</b> (TransID: <code>{esc(receipt['trans_id'])}</code>)",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    if action == "ok" and len(parts) > 3:
        try:
            order_id = int(parts[3])
        except ValueError:
            await query.answer("Invalid order ID.", show_alert=True)
            return
        if not is_owner:
            ord_row = await db.get_order(order_id)
            if ord_row and int(ord_row["user_id"]) == int(user.id):
                await query.answer("⛔ Huwezi kujipitishia oda yako mwenyewe.", show_alert=True)
                return
            import os as _os
            raw_cap = (await db.get_setting("staff_max_approve_tzs", "")).strip() or _os.getenv("STAFF_MAX_APPROVE_TZS", "50000")
            try:
                staff_cap = max(0, int(raw_cap))
            except ValueError:
                staff_cap = 50000
            if staff_cap > 0 and ord_row and int(ord_row.get("expected_amount_tzs") or 0) > staff_cap:
                await query.answer(
                    f"⛔ Kiasi kinazidi kikomo cha Staff ({__fmt_tzs(staff_cap)} TZS). Mmiliki athibitishe.",
                    show_alert=True,
                )
                return
        res = await _finalize_sms_order(
            context.bot, db, settings, verifier, order_id, receipt, receipt_id,
            auto_label="SMS Confirmed", admin_id=user.id, allow_self=is_owner,
        )
        if not res:
            await query.answer("Order already decided or unavailable.", show_alert=True)
            return
        await record_audit(
            db, settings, user, "SMS_APPROVE_ORDER", f"#{res['order']['order_code']}", f"tx={receipt['trans_id']}"
        )
        await query.answer("✅ Approved & delivered!")
        try:
            await query.edit_message_text(
                f"✅ <b>Approved Order #{esc(res['order']['order_code'])}</b> via Selcom SMS "
                f"(<code>{esc(receipt['trans_id'])}</code>)",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    if action == "tp" and len(parts) > 3:
        if not is_owner:
            await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
            return
        if not await check_tfa_gate(query, user, context):
            return
        try:
            topup_id = int(parts[3])
        except ValueError:
            await query.answer("Invalid top-up ID.", show_alert=True)
            return
        res = await _finalize_sms_topup(
            context.bot, db, settings, topup_id, receipt, receipt_id, admin_id=user.id
        )
        if not res:
            await query.answer("Top-up already decided.", show_alert=True)
            return
        await record_audit(
            db, settings, user, "SMS_APPROVE_TOPUP", f"#{res['topup']['topup_code']}", f"tx={receipt['trans_id']}"
        )
        await query.answer("✅ Top-up credited!")
        try:
            await query.edit_message_text(
                f"✅ <b>Credited Top-Up #{esc(res['topup']['topup_code'])}</b> via Selcom SMS "
                f"(<code>{esc(receipt['trans_id'])}</code>)",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    await query.answer()
