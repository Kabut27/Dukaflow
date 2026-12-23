"""Selcom Lipa Namba: manual TZS payments (customer sends a screenshot, an admin approves it).

Pure helpers (amounts) live here together with the admin-side messaging, so database.py,
verifier.py and the handlers share one implementation."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError

from app.keyboards import admin_manual_review_kb
from app.locales import esc

if TYPE_CHECKING:  # pragma: no cover
    from app.config import Settings
    from app.database import Database

logger = logging.getLogger(__name__)

SELCOM = "SELCOM_LIPA"
DALIPAY = "DALIPAY"
TZS_METHODS = (SELCOM, DALIPAY)
TZS_ROUND_TO = 100            # prices are rounded to whole hundreds of TZS (27,000 and not 26,987)
MIN_TZS = 100
MAX_TZS = 100_000_000


def compute_tzs_amount(price_usdt: str | Decimal, rate: int | str | Decimal, override: int | None = None) -> int:
    """TZS amount to pay. A fixed per-product TZS price (override) always wins; otherwise
    price_usdt * rate, rounded to the nearest 100 TZS (never below 100)."""
    if override and int(override) > 0:
        return int(override)
    raw = Decimal(str(price_usdt)) * Decimal(str(rate))
    hundreds = (raw / TZS_ROUND_TO).to_integral_value(ROUND_HALF_UP)
    return max(MIN_TZS, int(hundreds) * TZS_ROUND_TO)


def fmt_tzs(amount: int | str | None) -> str:
    try:
        return f"{int(amount or 0):,}"
    except (TypeError, ValueError):
        return "0"


def is_selcom(order: dict[str, Any]) -> bool:
    return order.get("payment_method") == SELCOM


def is_dalipay(order: dict[str, Any]) -> bool:
    return order.get("payment_method") == DALIPAY


def is_tzs_method(order_or_method: dict[str, Any] | str | None) -> bool:
    m = order_or_method.get("payment_method") if isinstance(order_or_method, dict) else order_or_method
    return str(m or "") in TZS_METHODS


def order_amount_text(order: dict[str, Any]) -> str:
    """'27,000 TZS' for local TZS orders (Selcom / Dalipay), '4.00 USDT' for everything else."""
    if is_tzs_method(order):
        return f"{fmt_tzs(order.get('expected_amount_tzs'))} TZS"
    return f"{order.get('expected_amount')} USDT"


def _fmt_utc(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def admin_label(user) -> str:
    name = f"@{user.username}" if getattr(user, "username", None) else (getattr(user, "full_name", "") or "admin")
    return f"{esc(name)} (<code>{user.id}</code>)"


def decision_line(order: dict[str, Any], actor: str | None = None, reason: str = "") -> str:
    """One line describing what happened to a manual order (shown on every admin's copy)."""
    who = actor or (f"<code>{order['reviewed_by']}</code>" if order.get("reviewed_by") else "admin")
    status = order.get("status")
    if status in ("PAID", "PAID_NO_STOCK"):
        return f"✅ <b>APPROVED</b> by {who}"
    if status == "REJECTED":
        suffix = f" — <i>{esc(reason[:200])}</i>" if reason else ""
        return f"❌ <b>REJECTED</b> by {who}{suffix}"
    if status == "PENDING":
        suffix = f" — <i>{esc(reason[:200])}</i>" if reason else ""
        return f"📩 <b>NEW SELCOM SMS REQUESTED</b> by {who}{suffix}"
    return f"ℹ️ Order is <b>{esc(status)}</b> — nothing left to approve."


# ----------------------------------------------------------------------------- admin review messages
async def build_review_caption(
    db: "Database", order: dict[str, Any], status_line: str = "", warning_line: str = ""
) -> str:
    buyer = await db.get_user(order["user_id"])
    buyer_name = esc((buyer["full_name"] or "")[:64]) if buyer else str(order["user_id"])
    buyer_un = f"@{esc(buyer['username'])}" if buyer and buyer.get("username") else "No username"
    stock = await db.count_available_stock(order["product_id"])
    text = (
        "🧾 <b>Manual payment — Selcom Lipa</b>\n\n"
        "<blockquote>"
        f"🆔 <b>Order:</b> #{esc(order['order_code'])}\n"
        f"👤 <b>Buyer:</b> {buyer_name} ({buyer_un}) [<code>{order['user_id']}</code>]\n"
        f"📦 <b>Plan:</b> {esc((order.get('product_name_snapshot') or '')[:100])}\n"
        f"💰 <b>Expected:</b> <code>{fmt_tzs(order.get('expected_amount_tzs'))}</code> TZS\n"
        f"📦 <b>Stock left:</b> {stock}\n"
        f"🕒 <b>Proof sent:</b> {_fmt_utc(order.get('proof_submitted_at'))}"
        "</blockquote>"
    )
    if warning_line:
        text += f"\n\n{warning_line[:220]}"
    if status_line:
        text += f"\n\n{status_line}"
    return text


async def send_proof_to_admin(
    bot: Bot,
    db: "Database",
    order: dict[str, Any],
    admin_id: int,
    with_buttons: bool = True,
    warning_line: str = "",
) -> bool:
    """Send the screenshot (photo or image document) to ONE admin and remember the message."""
    caption = await build_review_caption(db, order, warning_line=warning_line)
    markup = admin_manual_review_kb(order["id"]) if with_buttons else None
    if not order.get("proof_file_id"):
        sms_txt = (order.get("customer_sms_text") or "").strip()
        full_txt = caption
        if sms_txt:
            from app.locales import esc as _esc
            full_txt += f"\n\n📩 <b>Customer SMS:</b>\n<blockquote><code>{_esc(sms_txt[:900])}</code></blockquote>"
        try:
            sent = await bot.send_message(
                chat_id=admin_id,
                text=full_txt,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except TelegramError as exc:
            logger.warning("Could not send SMS proof of order %s to admin %s: %s", order["id"], admin_id, exc)
            return False
        await db.record_review_message(order["id"], admin_id, sent.message_id)
        return True
    is_doc = bool(order.get("proof_is_doc"))
    try:
        if is_doc:
            sent = await bot.send_document(
                chat_id=admin_id,
                document=order["proof_file_id"],
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        else:
            try:
                sent = await bot.send_photo(
                    chat_id=admin_id,
                    photo=order["proof_file_id"],
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            except TelegramError:
                sent = await bot.send_document(
                    chat_id=admin_id,
                    document=order["proof_file_id"],
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
    except TelegramError as exc:
        logger.warning("Could not send payment proof of order %s to admin %s: %s", order["id"], admin_id, exc)
        return False
    await db.record_review_message(order["id"], admin_id, sent.message_id)
    return True


async def notify_admins_proof(
    bot: Bot, db: "Database", settings: "Settings", order: dict[str, Any], warning_line: str = ""
) -> int:
    sent = 0
    for admin_id in settings.operator_ids:
        if await send_proof_to_admin(bot, db, order, admin_id, warning_line=warning_line):
            sent += 1
    return sent


async def close_review_messages(bot: Bot, db: "Database", order: dict[str, Any], status_line: str) -> None:
    """Replace the caption/text of EVERY admin's copy with the result and remove the buttons, so a second
    admin can no longer tap Approve/Reject on an order that is already decided."""
    caption = await build_review_caption(db, order, status_line)
    is_media = bool(order.get("proof_file_id"))
    for admin_id, message_id in await db.get_review_messages(order["id"]):
        try:
            if is_media:
                await bot.edit_message_caption(
                    chat_id=admin_id,
                    message_id=message_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
            else:
                await bot.edit_message_text(
                    chat_id=admin_id,
                    message_id=message_id,
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
        except TelegramError:
            try:
                if is_media:
                    await bot.edit_message_text(
                        chat_id=admin_id,
                        message_id=message_id,
                        text=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
                else:
                    await bot.edit_message_caption(
                        chat_id=admin_id,
                        message_id=message_id,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
            except TelegramError as exc:
                logger.debug("Could not close review message %s/%s: %s", admin_id, message_id, exc)
