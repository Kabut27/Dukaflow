from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

from telegram import Bot, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from app.binance_api import BinanceAPIError, BinanceClient, BinanceRateLimited, IncomingTx
from app.config import Settings
from app.database import Database
from app.keyboards import esim_install_kb, restock_alert_kb, reupload_proof_kb
from app.locales import esc, method_label, reject_reason_label, t
from app.product_types import is_esim, send_generic_delivery
from app.qr_utils import generate_qr_png, parse_lpa
from app.product_types import extract_ssh_user_from_filename, extract_uuid_from_filename, is_ssh_file_product, is_xui_file_product, is_xui_product
from app.selcom import SELCOM, fmt_tzs, is_selcom, order_amount_text

logger = logging.getLogger(__name__)

# Small clock-skew cushion: a payment may be stamped a few seconds before the order row was written
TIME_SKEW_BUFFER_MS = 30_000
# Tighter clock-skew window for BEP20 on-chain deposits (C1)
BEP20_TIME_SKEW_BUFFER_MS = 5_000
# After this many failed Telegram sends, stop auto-retrying and alert the admin
MAX_DELIVERY_ATTEMPTS = 8
# Global minimum gap between scans triggered by a customer's "Verify" tap (the 15 s job is unaffected)
GLOBAL_SCAN_GAP_SECONDS = 4
# Binance deposit statuses that mean "something is wrong with this deposit"
BAD_DEPOSIT_STATUSES = (2, 7, 8)


def _same_address(configured: str, seen: str) -> bool:
    if not configured or not seen:
        return True  # Binance did not report an address -> cannot compare, rely on txid+amount
    return configured.lower() == seen.lower()  # EVM addresses are case-insensitive


def _money(value: Decimal) -> str:
    """4 -> '4.00', 4.123 -> '4.123' (never scientific notation)."""
    cents = value.quantize(Decimal("0.01"))
    return f"{(cents if cents == value else value):f}"


def _fmt_utc(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def send_qr_delivery(
    bot: Bot,
    chat_id: int,
    order: dict[str, Any],
    qr_item: dict[str, Any],
    lang: str,
    tz_name: str = "Africa/Dar_es_Salaam",
    part_label: str = "",
    product_type: str = "ESIM",
    delivery_note: str = "",
) -> str | None:
    """Send the purchased QR photo + clean HTML receipt to the customer.
    Returns the Telegram file_unique_id of the picture that was sent (used by admin QR lookup).
    Non-eSIM product types are delivered by product_types.send_generic_delivery."""
    if not is_esim(product_type) or qr_item.get("doc_file_id"):
        return await send_generic_delivery(bot, chat_id, order, qr_item, lang, part_label=part_label, delivery_note=delivery_note)
    extra_code = ""
    main_code = ""
    note = ""
    if qr_item["item_type"] == "TEXT" and qr_item.get("qr_text"):
        main_code = qr_item["qr_text"]
    elif qr_item.get("caption"):
        cap = qr_item["caption"].strip()
        if cap.upper().startswith("LPA:"):
            main_code = cap  # LPA typed as the photo caption
        else:
            note = cap
    act = (qr_item.get("activation_code") or "").strip()
    # NOTE: qr_item["admin_note"] is admin-only and must never be sent to customers.
    parsed_lpa = parse_lpa(main_code) or parse_lpa(act)
    install_kb = None
    if parsed_lpa:
        lpa_full, smdp, matching_id = parsed_lpa
        install_kb = esim_install_kb(lpa_full, lang)
        extra_code = (
            f"\n📡 <b>SM-DP+ Address:</b>\n<code>{esc(smdp)}</code>\n"
            f"\n🔑 <b>Activation Code:</b>\n<code>{esc(matching_id)}</code>\n"
        )
        if act and act != lpa_full and act != matching_id:
            extra_code += f"\n🧩 <b>Extra Code:</b>\n<code>{esc(act)}</code>\n"
    elif main_code and act:
        extra_code = (
            f"\n📲 <b>LPA:</b>\n<code>{esc(main_code)}</code>\n"
            f"\n🔑 <b>Activation Code:</b>\n<code>{esc(act)}</code>\n"
        )
    elif main_code:
        extra_code = f"\n🔑 <b>Activation Code:</b>\n<code>{esc(main_code)}</code>\n"
    elif act:
        extra_code = f"\n🔑 <b>Activation Code:</b>\n<code>{esc(act)}</code>\n"
    if note:
        extra_code += f"\n📝 <b>Note:</b> {esc(note)}\n"

    if order.get("payment_method") == "REDEEM":
        receipt_key = "delivery_receipt_redeem"
    elif is_selcom(order) or order.get("payment_method") == "DALIPAY":
        receipt_key = "delivery_receipt_tzs"
    else:
        receipt_key = "delivery_receipt"
    caption = t(
        receipt_key,
        lang,
        order_code=esc(order["order_code"]),
        product_name=esc(order["product_name_snapshot"]),
        amount=esc(order["expected_amount"]),
        amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
        method=esc(method_label(order["payment_method"], lang)),
        tx_id=esc(order.get("tx_id") or "-"),
        paid_at=_fmt_utc(order.get("paid_at")),
        extra_code=extra_code,
    )

    if (delivery_note or "").strip():
        lines_c = caption.splitlines()
        if lines_c and ("Scan" in lines_c[-1] or "Add eSIM" in lines_c[-1]):
            lines_c[-1] = f"📝 <i>{esc(delivery_note.strip()[:400])}</i>"
            caption = "\n".join(lines_c)
        else:
            caption += f"\n\n📝 <i>{esc(delivery_note.strip()[:400])}</i>"
    if part_label:
        caption = f"📦 <b>eSIM {esc(part_label)}</b>\n\n" + caption

    send_extra_followup = len(caption) > 1024
    if send_extra_followup:
        photo_caption = t(
            receipt_key,
            lang,
            order_code=esc(order["order_code"]),
            product_name=esc((order.get("product_name_snapshot") or "")[:120]),
            amount=esc(order["expected_amount"]),
            amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
            method=esc(method_label(order["payment_method"], lang)),
            tx_id=esc((order.get("tx_id") or "-")[:80]),
            paid_at=_fmt_utc(order.get("paid_at")),
            extra_code="",
        )
        if part_label:
            photo_caption = f"📦 <b>eSIM {esc(part_label)}</b>\n\n" + photo_caption
    else:
        photo_caption = caption

    if qr_item["item_type"] == "PHOTO" and qr_item.get("photo_file_id"):
        sent = await bot.send_photo(
            chat_id=chat_id,
            photo=qr_item["photo_file_id"],
            caption=photo_caption,
            parse_mode=ParseMode.HTML,
            reply_markup=install_kb,
        )
    else:
        png_bytes = await asyncio.to_thread(generate_qr_png, qr_item["qr_text"])
        bio = io.BytesIO(png_bytes)
        bio.name = f"{order['order_code']}.png"
        sent = await bot.send_photo(
            chat_id=chat_id,
            photo=bio,
            caption=photo_caption,
            parse_mode=ParseMode.HTML,
            reply_markup=install_kb,
        )
    if send_extra_followup:
        fu_parts = [p for p in (extra_code.strip(), (f"📝 <i>{esc(delivery_note.strip()[:400])}</i>" if (delivery_note or "").strip() else "")) if p]
        if fu_parts:
            await bot.send_message(
                chat_id=chat_id,
                text="\n\n".join(fu_parts),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    photos = getattr(sent, "photo", None)
    return photos[-1].file_unique_id if photos else None


async def notify_admins_sale(
    bot: Bot,
    settings: Settings,
    db: Database,
    order: dict[str, Any],
    remaining_stock: int,
    out_of_stock: bool,
    qr_item: dict[str, Any] | None = None,
) -> None:
    """Notify all admins of a confirmed sale and trigger low-stock alert if needed."""
    buyer = await db.get_user(order["user_id"])
    buyer_name = esc(buyer["full_name"]) if buyer else str(order["user_id"])
    buyer_un = f"@{esc(buyer['username'])}" if buyer and buyer.get("username") else "No username"

    if out_of_stock:
        text = (
            "🚨 <b>PAID ORDER — OUT OF STOCK!</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Order:</b> #{esc(order['order_code'])}\n"
            f"👤 <b>Buyer:</b> {buyer_name} ({buyer_un}) [<code>{order['user_id']}</code>]\n"
            f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
            f"💰 <b>Paid:</b> {esc(order_amount_text(order))} ({esc(order['payment_method'])})\n"
            f"🔑 <b>TX ID:</b> <code>{esc(order.get('tx_id') or '-')}</code>"
            "</blockquote>\n\n"
            "⚠️ Upload QR stock for this product and tap <b>Deliver Now</b> under /admin → Pending / Queue!"
        )
    else:
        manual = is_selcom(order)
        title = "💰 <b>New Manual Sale (Selcom Lipa)!</b>\n\n" if manual else "💰 <b>New Automated Sale!</b>\n\n"
        ref_line = (
            f"👮 <b>Approved by:</b> <code>{order.get('reviewed_by')}</code>\n"
            if manual
            else f"🔑 <b>TX ID:</b> <code>{esc(order.get('tx_id'))}</code>\n"
        )
        text = (
            title
            + "<blockquote>"
            f"🧾 <b>Order:</b> #{esc(order['order_code'])}\n"
            f"👤 <b>Buyer:</b> {buyer_name} ({buyer_un}) [<code>{order['user_id']}</code>]\n"
            f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
            f"💵 <b>Amount:</b> {esc(order_amount_text(order))}\n"
            f"💳 <b>Method:</b> {esc(order['payment_method'])}\n"
            + ref_line
            + f"📦 <b>Stock Left:</b> {remaining_stock} QR"
            + (f"\n🎟️ <b>eSIM:</b> #{qr_item['id']}" if qr_item else "")
            + (f"\n🔒 <b>Admin note:</b> {esc(qr_item['admin_note'])}" if qr_item and qr_item.get("admin_note") else "")
            + "</blockquote>"
        )

    low_stock_text = None
    if (
        remaining_stock < settings.low_stock_threshold
        and remaining_stock < 999
        and order.get("fulfillment_mode") != "MANUAL"
        and order.get("vendor_id") is None
    ):
        low_stock_text = (
            "⚠️ <b>LOW STOCK ALERT!</b>\n\n"
            "<blockquote>"
            f"📦 <b>Product:</b> {esc(order['product_name_snapshot'])}\n"
            f"🎟️ <b>Remaining QR Codes:</b> <b>{remaining_stock}</b>\n"
            f"📉 <b>Threshold:</b> &lt; {settings.low_stock_threshold}"
            "</blockquote>\n"
            "Use /admin → 🎟️ QR Stock to restock."
        )

    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            if low_stock_text:
                await bot.send_message(
                    chat_id=admin_id,
                    text=low_stock_text,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
        except TelegramError as exc:
            logger.warning("Could not notify admin %s: %s", admin_id, exc)


class PaymentVerifier:
    """Coordinates Binance polling, matching, expiration, and instant delivery."""

    def __init__(self, db: Database, binance: BinanceClient, settings: Settings, xui: Any = None, dalipay: Any = None) -> None:
        self.db = db
        self.binance = binance
        self.settings = settings
        self.xui = xui
        self.dalipay = dalipay
        self._scan_lock = asyncio.Lock()
        self._last_scan_end = 0.0
        self._last_api_error: str | None = None
        self._api_fail_streak = 0
        self._api_alert_sent = False
        self._last_api_alert_ts = 0.0
        self._last_api_success_ts: int | None = None
        self._last_unmatched_sweep = time.monotonic()
        self._boot_ts_ms = int(time.time() * 1000)
        self._housekeeping_lock = asyncio.Lock()
        self._delivering_orders: set[int] = set()
        self._sweep_watermark_ms: int | None = None
        self._sweep_wm_pay_ms: int | None = None
        self._sweep_wm_bep_ms: int | None = None

    def get_binance_status(self) -> dict[str, Any]:
        return {
            "last_success_ts": self._last_api_success_ts,
            "last_error": self._last_api_error,
            "fail_streak": self._api_fail_streak,
        }

    async def _record_api_health(self, bot: Bot, had_calls: bool, api_error: str | None) -> None:
        if not had_calls:
            return
        if api_error is None:
            self._last_api_success_ts = int(time.time())
            if self._api_alert_sent:
                await self._alert_admins(
                    bot,
                    "✅ <b>Binance API Recovered</b>\n\n"
                    "Automatic payment verification is working normally again.",
                )
            self._api_fail_streak = 0
            self._api_alert_sent = False
            return

        self._api_fail_streak += 1
        now_m = time.monotonic()
        if self._api_fail_streak >= 3 and (not self._api_alert_sent or (now_m - self._last_api_alert_ts) >= 1800):
            self._api_alert_sent = True
            self._last_api_alert_ts = now_m
            await self._alert_admins(
                bot,
                f"🚨 <b>Binance API Failing ({self._api_fail_streak}x consecutive)</b>\n\n"
                f"<blockquote><code>{esc(api_error[:300])}</code></blockquote>\n"
                "Check API key/secret, VPS IP whitelist, or Binance status (/admin → Setup → Test Binance API).",
            )

    async def _report_unmatched_txs(self, bot: Bot, txs: list[IncomingTx]) -> None:
        if not txs:
            return
        used_set = await self.db.get_used_tx_uids([tx.tx_uid for tx in txs])
        for tx in txs:
            if tx.tx_uid in used_set:
                continue
            if tx.source == "BEP20" and tx.status != 1:
                continue
            min_age = 120 if tx.source == "BINANCE_PAY" else 300
            should_alert = await self.db.record_and_claim_unmatched_alert(
                tx_uid=tx.tx_uid,
                raw_tx_id=tx.raw_tx_id,
                source=tx.source,
                amount=_money(tx.amount),
                sender_info=tx.sender_info,
                tx_ts=tx.timestamp_ms,
                min_age_seconds=min_age,
            )
            if not should_alert:
                continue
            owner_line = ""
            if tx.source == "BINANCE_PAY" and tx.payer_ids:
                u = await self.db.find_user_by_binance_ids(tx.payer_ids)
                if u:
                    uname = f" (@{u['username']})" if u.get("username") else ""
                    owner_line = (
                        f"\n👤 <b>Known User:</b> {esc(u.get('full_name') or str(u['user_id']))}{esc(uname)} "
                        f"[<code>{u['user_id']}</code>]\n"
                        f"⚡ <b>Quick Wallet Credit:</b> <code>{u['user_id']} | {_money(tx.amount)} | Unmatched {tx.source}</code>"
                    )
            sender_txt = f"\n🏷️ <b>Sender:</b> <code>{esc(tx.sender_info)}</code>" if tx.sender_info else ""
            await self._alert_admins(
                bot,
                f"📥 <b>Unmatched {esc(tx.source)} Deposit Detected</b>\n\n"
                "<blockquote>"
                f"💵 <b>Amount:</b> <b>{_money(tx.amount)} USDT</b>\n"
                f"🔑 <b>TX ID:</b> <code>{esc(tx.raw_tx_id)}</code>"
                f"{sender_txt}"
                f"{owner_line}"
                "</blockquote>\n"
                "<i>No open order matched this payment (e.g. cancelled order or missing TxID). "
                "Verify and credit the buyer's wallet if needed (/admin → Users → Wallet).</i>",
            )

    # ------------------------------------------------------------------ small helpers
    async def _alert_admins(self, bot: Bot, text: str) -> None:
        for admin_id in self.settings.admin_ids:
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except TelegramError as exc:
                logger.warning("Could not alert admin %s: %s", admin_id, exc)

    async def alert_admins(self, bot: Bot, text: str) -> None:
        await self._alert_admins(bot, text)

    async def _close_payment_message(self, bot: Bot, order: dict[str, Any], key: str) -> None:
        """Replace the payment instructions (address / buttons) so nobody pays a closed order."""
        message_id = order.get("payment_message_id")
        if not message_id:
            return
        lang = await self.db.get_user_lang(order["user_id"])
        try:
            await bot.edit_message_text(
                chat_id=order["chat_id"],
                message_id=int(message_id),
                text=t(
                    key,
                    lang,
                    order_code=esc(order["order_code"]),
                    grace=self.settings.late_payment_grace_minutes,
                ),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.debug("Could not close payment message of order %s: %s", order["id"], exc)

    async def _problem(
        self, bot: Bot, order: dict[str, Any], flag: str, user_key: str, admin_text: str, **fmt: Any
    ) -> None:
        """Tell customer AND admin about a problem with a submitted TxID - exactly once per distinct flag."""
        if (order.get("submit_flag") or "") == flag:
            return
        await self.db.set_order_submit_flag(order["id"], flag)
        order["submit_flag"] = flag
        lang = await self.db.get_user_lang(order["user_id"])
        try:
            await bot.send_message(
                chat_id=order["chat_id"],
                text=t(
                    user_key,
                    lang,
                    order_code=esc(order["order_code"]),
                    amount=esc(order["expected_amount"]),
                    support=esc(self.settings.support_contact),
                    **fmt,
                ),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.warning("Could not send TxID problem notice for order %s: %s", order["id"], exc)
        await self._alert_admins(
            bot,
            f"⚠️ <b>TxID problem</b> — order <code>#{esc(order['order_code'])}</code> "
            f"(user <code>{order['user_id']}</code>)\n{admin_text}\n"
            f"Submitted: <code>{esc(order.get('submitted_tx_id'))}</code>",
        )

    async def provision_and_deliver_xui(self, bot: Bot, order: dict[str, Any], lang: str) -> bool:
        """Provision direct-URI client(s) on 3x-ui using per-product Host/SNI & Global_eSIM_<OrderCode>."""
        oid = int(order["id"])
        fresh = await self.db.get_order(oid) or order
        if fresh.get("delivered_at") and fresh.get("xui_config_uri"):
            return True
        if self.xui is None or not getattr(self.xui, "configured", False):
            await self.db.bump_delivery_attempt(oid)
            await self._alert_admins(bot, f"⚠️ <b>3x-ui Not Configured</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        prod = await self.db.get_product(int(fresh["product_id"])) or {}
        ib_id = int(prod.get("xui_inbound_id") or getattr(self.settings, "xui_inbound_id", 0) or 0)
        gb_lim = float(prod.get("xui_gb_limit") or 0)
        v_days = int(prod.get("validity_days") or 0)
        proto = str(prod.get("xui_protocol") or getattr(self.settings, "xui_protocol", "vless") or "vless")
        host_v = str(prod.get("xui_host") or getattr(self.settings, "xui_host", "") or "").strip()
        sni_v = str(prod.get("xui_sni") or "").strip()
        port_v = int(prod.get("xui_port") or getattr(self.settings, "xui_port", 443) or 443)
        qty = max(1, int(fresh.get("quantity") or 1))

        existing_uri = str(fresh.get("xui_config_uri") or "").strip()
        existing_email = str(fresh.get("xui_client_email") or "").strip()
        if not existing_uri and (ib_id <= 0 or not host_v):
            await self.db.bump_delivery_attempt(oid)
            await self._alert_admins(bot, f"⚠️ <b>3x-ui Inbound/Host Missing</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        try:
            uris = [u.strip() for u in existing_uri.splitlines() if u.strip()]
            emails = [e.strip() for e in existing_email.split(",") if e.strip()]
            uuids = [u.strip() for u in str(fresh.get("xui_client_uuid") or "").split(",") if u.strip()]
            if len(uris) < qty:
                prod_tag = str(fresh.get("product_name_snapshot") or "Global_eSIM").strip()[:28]
                for idx in range(len(uris) + 1, qty + 1):
                    em_exact = f"Global_eSIM_{fresh['order_code']}" + (f"_{idx}" if qty > 1 else "")
                    rmk = f"{prod_tag} #{fresh['order_code']}"
                    prov = await asyncio.to_thread(
                        self.xui.add_client,
                        inbound_id=ib_id,
                        email_tag=em_exact,
                        exact_email=em_exact,
                        total_gb=gb_lim,
                        validity_days=v_days,
                        protocol=proto,
                        host=host_v,
                        sni=sni_v,
                        port=port_v,
                        remark=rmk,
                    )
                    uris.append(str(prov["uri"]))
                    emails.append(str(prov["email"]))
                    uuids.append(str(prov["client_id"]))
                    await self.db.save_order_xui_meta(oid, ",".join(emails), ",".join(uuids), ib_id, "\n".join(uris))
            joined_email = ",".join(emails)

            sw = lang == "sw"
            gb_lbl = f"{gb_lim:g} GB" if gb_lim > 0 else ("Bila kikomo" if sw else "Unlimited")
            d_lbl = f"{v_days} " + ("siku" if sw else "days") if v_days > 0 else ("Bila kikomo" if sw else "Unlimited")
            blocks = "\n".join(f"<code>{esc(u)}</code>" for u in uris)
            head = "🚀 <b>VPN Yako Tayari — Oda #" if sw else "🚀 <b>Your VPN is Ready — Order #"
            txt = (
                f"{head}{esc(fresh['order_code'])}</b>\n\n<blockquote>"
                f"📦 {esc(fresh['product_name_snapshot'])}\n"
                f"📊 Data: <b>{esc(gb_lbl)}</b>\n"
                f"⏳ {'Muda' if sw else 'Validity'}: <b>{esc(d_lbl)}</b>\n"
                f"🏷️ ID: <code>{esc(joined_email)}</code></blockquote>\n\n"
                f"🔗 <b>Config (Copy &amp; Import):</b>\n{blocks}"
            )
            await bot.send_message(
                chat_id=fresh["chat_id"],
                text=txt,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            await self.db.mark_xui_order_delivered(oid)
            return True
        except Exception as exc:  # noqa: BLE001
            attempts = await self.db.bump_delivery_attempt(oid)
            logger.exception("3x-ui provision failed order %s: %s", fresh["order_code"], exc)
            if attempts in (1, MAX_DELIVERY_ATTEMPTS):
                await self._alert_admins(
                    bot,
                    f"🚨 <b>3x-ui Error</b> — <code>#{esc(fresh['order_code'])}</code>: <code>{esc(str(exc)[:180])}</code>",
                )
            return False

    async def provision_and_deliver_xui_file(
        self, bot: Bot, order: dict[str, Any], items: list[dict[str, Any]], lang: str
    ) -> bool:
        """Activate pre-built locked .npvt/.npv4 file UUID(s) on 3x-ui & send file(s) to buyer."""
        oid = int(order["id"])
        fresh = await self.db.get_order(oid) or order
        if fresh.get("delivered_at"):
            return True
        if self.xui is None or not getattr(self.xui, "configured", False):
            await self.db.bump_delivery_attempt(oid)
            await self._alert_admins(bot, f"⚠️ <b>3x-ui Not Configured</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False
        if not items:
            items = await self.db.get_order_qr_items(oid)
        if not items:
            return False

        prod = await self.db.get_product(int(fresh["product_id"])) or {}
        ib_id = int(prod.get("xui_inbound_id") or getattr(self.settings, "xui_inbound_id", 0) or 0)
        gb_lim = float(prod.get("xui_gb_limit") or 0)
        v_days = int(prod.get("validity_days") or 0)
        proto = str(prod.get("xui_protocol") or getattr(self.settings, "xui_protocol", "vmess") or "vmess")
        host_v = str(prod.get("xui_host") or getattr(self.settings, "xui_host", "") or "").strip()
        sni_v = str(prod.get("xui_sni") or "").strip()
        port_v = int(prod.get("xui_port") or getattr(self.settings, "xui_port", 443) or 443)
        if ib_id <= 0:
            await self.db.bump_delivery_attempt(oid)
            await self._alert_admins(bot, f"⚠️ <b>3x-ui Inbound ID Missing</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        try:
            emails = [e.strip() for e in str(fresh.get("xui_client_email") or "").split(",") if e.strip()]
            uuids = [u.strip() for u in str(fresh.get("xui_client_uuid") or "").split(",") if u.strip()]
            total_it = len(items)
            if len(uuids) < total_it:
                for idx, it in enumerate(items, start=1):
                    if idx <= len(uuids):
                        continue
                    u_val = (it.get("xui_uuid") or extract_uuid_from_filename(it.get("doc_file_name")) or "").strip().lower()
                    if not u_val:
                        raise RuntimeError(f"Stock item #{it.get('id')} ({it.get('doc_file_name')}) haina UUID kwenye jina lake")
                    em_exact = f"Global_eSIM_{fresh['order_code']}" + (f"_{idx}" if total_it > 1 else "")
                    prov = await asyncio.to_thread(
                        self.xui.add_client,
                        inbound_id=ib_id,
                        email_tag=em_exact,
                        exact_email=em_exact,
                        client_uuid=u_val,
                        total_gb=gb_lim,
                        validity_days=v_days,
                        protocol=proto,
                        host=host_v,
                        sni=sni_v,
                        port=port_v,
                    )
                    emails.append(str(prov["email"]))
                    uuids.append(str(prov["client_id"]))
                    await self.db.save_order_xui_meta(oid, ",".join(emails), ",".join(uuids), ib_id)
            existing_email = ",".join(emails)
            existing_uuid = ",".join(uuids)

            sw = lang == "sw"
            gb_lbl = f"{gb_lim:g} GB" if gb_lim > 0 else ("Bila kikomo" if sw else "Unlimited")
            d_lbl = f"{v_days} " + ("siku" if sw else "days") if v_days > 0 else ("Bila kikomo" if sw else "Unlimited")
            _, base_dnote = await self.db.get_product_delivery_info(int(fresh["product_id"]))
            xui_note = (
                f"🚀 Faili limewashwa kiotomatiki! Data: {gb_lbl} | Muda: {d_lbl} | ID: {existing_email}. "
                "Import kwenye app yako na uwashe mara moja — muda ukiisha uta-Renew faili hilihili kupitia Oda Zangu."
                if sw
                else f"🚀 File auto-activated! Data: {gb_lbl} | Validity: {d_lbl} | ID: {existing_email}. "
                "Import into your VPN app & connect right away — renew the same file anytime via My Orders."
            )
            full_note = f"{xui_note}\n{base_dnote}".strip() if base_dnote else xui_note

            total = len(items)
            for idx, it in enumerate(items, start=1):
                if it.get("delivered_at"):
                    continue
                part = f"{idx}/{total}" if total > 1 else ""
                uid = await send_generic_delivery(
                    bot, fresh["chat_id"], fresh, it, lang, part_label=part, delivery_note=full_note
                )
                await self.db.mark_stock_item_delivered(int(it["id"]))
                if uid:
                    await self.db.record_sent_qr(uid, int(it["id"]))
                if total > 1 and idx < total:
                    await asyncio.sleep(0.35)
            await self.db.mark_order_delivered(oid)
            return True
        except Exception as exc:  # noqa: BLE001
            attempts = await self.db.bump_delivery_attempt(oid)
            logger.exception("3x-ui locked-file delivery failed order %s: %s", fresh["order_code"], exc)
            if attempts in (1, MAX_DELIVERY_ATTEMPTS):
                await self._alert_admins(
                    bot,
                    f"🚨 <b>3x-ui File Error</b> — <code>#{esc(fresh['order_code'])}</code>: <code>{esc(str(exc)[:180])}</code>",
                )
            return False

    async def deliver_ssh_file(
        self, bot: Bot, order: dict[str, Any], items: list[dict[str, Any]], lang: str
    ) -> bool:
        """Deliver SSH WS NPV file (.npvt/.npv4/.npvs) by file/user name & alert admin with buyer + ssh_user."""
        oid = int(order["id"])
        fresh = await self.db.get_order(oid) or order
        if fresh.get("delivered_at"):
            return True
        if not items:
            items = await self.db.get_order_qr_items(oid)
        if not items:
            return False

        try:
            ssh_users = []
            file_names = []
            for it in items:
                fname = str(it.get("doc_file_name") or "").strip()
                if fname:
                    file_names.append(fname)
                u_s = extract_ssh_user_from_filename(fname) or fname or f"order_{fresh['order_code']}"
                ssh_users.append(u_s)
            joined_users = ", ".join(dict.fromkeys(ssh_users))
            joined_files = ", ".join(dict.fromkeys(file_names))
            await self.db.save_order_ssh_user(oid, joined_users)

            sw = lang == "sw"
            _, base_dnote = await self.db.get_product_delivery_info(int(fresh["product_id"]))
            ssh_note = (
                f"🔐 <b>SSH WS File Ready!</b>\n👤 User / File: <code>{esc(joined_users)}</code>\n"
                "Import faili hili kwenye app yako na uunganishe."
                if sw
                else f"🔐 <b>SSH WS File Ready!</b>\n👤 User / File: <code>{esc(joined_users)}</code>\n"
                "Import this file into your app & connect."
            )
            full_note = f"{ssh_note}\n{base_dnote}".strip() if base_dnote else ssh_note

            total = len(items)
            for idx, it in enumerate(items, start=1):
                if it.get("delivered_at"):
                    continue
                part = f"{idx}/{total}" if total > 1 else ""
                uid = await send_generic_delivery(
                    bot, fresh["chat_id"], fresh, it, lang, part_label=part, delivery_note=full_note
                )
                await self.db.mark_stock_item_delivered(int(it["id"]))
                if uid:
                    await self.db.record_sent_qr(uid, int(it["id"]))
                if total > 1 and idx < total:
                    await asyncio.sleep(0.35)
            await self.db.mark_order_delivered(oid)

            b_rec = await self.db.get_user(int(fresh["user_id"])) or {}
            b_uname = f"@{b_rec['username']}" if b_rec.get("username") else f"ID {fresh['user_id']}"
            b_name = str(b_rec.get("full_name") or fresh["user_id"])
            f_line = f"\n📄 <b>Faili:</b> <code>{esc(joined_files)}</code>" if joined_files else ""
            await self._alert_admins(
                bot,
                "🔐 <b>SSH WS Sale — Edit User on VPS</b>\n\n"
                "<blockquote>"
                f"👤 <b>Mteja:</b> {esc(b_name)} ({esc(b_uname)}) · <code>{fresh['user_id']}</code>\n"
                f"🆔 <b>SSH User:</b> <code>{esc(joined_users)}</code>{f_line}\n"
                f"📦 <b>Bidhaa:</b> {esc(fresh['product_name_snapshot'])}\n"
                f"🧾 <b>Oda:</b> <code>#{esc(fresh['order_code'])}</code> · <b>{esc(order_amount_text(fresh))}</b>"
                "</blockquote>",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            attempts = await self.db.bump_delivery_attempt(oid)
            logger.exception("SSH_FILE delivery failed order %s: %s", fresh["order_code"], exc)
            if attempts in (1, MAX_DELIVERY_ATTEMPTS):
                await self._alert_admins(
                    bot,
                    f"🚨 <b>SSH File Error</b> — <code>#{esc(fresh['order_code'])}</code>: <code>{esc(str(exc)[:180])}</code>",
                )
            return False

    async def renew_and_deliver_xui(self, bot: Bot, order: dict[str, Any], lang: str) -> bool:
        """Renew existing 3x-ui client(s) on the parent order's exact UUID (idempotent per UUID)."""
        from telegram.error import Forbidden as _TgForbidden

        oid = int(order["id"])
        fresh = await self.db.get_order(oid) or order
        if fresh.get("delivered_at"):
            return True
        if self.xui is None or not getattr(self.xui, "configured", False):
            att = await self.db.bump_delivery_attempt(oid)
            if att in (1, MAX_DELIVERY_ATTEMPTS):
                await self._alert_admins(bot, f"⚠️ <b>3x-ui Not Configured</b> — Renewal <code>#{esc(fresh['order_code'])}</code>.")
            return False

        parent_id = int(fresh.get("renew_target_order_id") or 0)
        parent = await self.db.get_order(parent_id) if parent_id > 0 else None
        if not parent or not parent.get("xui_client_uuid"):
            att = await self.db.bump_delivery_attempt(oid)
            if att == 1:
                await self._alert_admins(bot, f"⚠️ <b>Renewal Parent UUID Missing</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        parent_owner = int(parent.get("user_id") or 0)
        if parent_owner and int(fresh.get("user_id") or 0) != parent_owner:
            att = await self.db.bump_delivery_attempt(oid)
            if att == 1:
                await self._alert_admins(bot, f"⛔ <b>Renewal Owner Mismatch</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        parent_status = str(parent.get("status") or "").upper()
        if (
            parent_status != "PAID"
            or parent.get("refunded_at")
            or int(parent.get("user_id") or 0) != int(fresh.get("user_id") or 0)
            or int(parent.get("product_id") or 0) != int(fresh.get("product_id") or 0)
        ):
            att = await self.db.bump_delivery_attempt(oid)
            if att == 1:
                await self._alert_admins(bot, f"⚠️ <b>Invalid Renewal Target</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False

        prod = await self.db.get_product(int(fresh["product_id"])) or {}
        if str(prod.get("product_type") or "").upper() not in ("XUI", "XUI_FILE"):
            att = await self.db.bump_delivery_attempt(oid)
            if att == 1:
                await self._alert_admins(bot, f"⚠️ <b>Renewal Non-XUI Product</b> — Order <code>#{esc(fresh['order_code'])}</code>.")
            return False
        ib_id = int(parent.get("xui_inbound_id") or prod.get("xui_inbound_id") or getattr(self.settings, "xui_inbound_id", 0) or 0)
        gb_lim = float(prod.get("xui_gb_limit") or 0)
        v_days = int(prod.get("validity_days") or 0)
        proto = str(prod.get("xui_protocol") or getattr(self.settings, "xui_protocol", "vmess") or "vmess")
        uuids = [u.strip() for u in str(parent.get("xui_client_uuid") or "").split(",") if u.strip()]
        emails = [e.strip() for e in str(parent.get("xui_client_email") or "").split(",") if e.strip()]
        if not uuids or ib_id <= 0:
            att = await self.db.bump_delivery_attempt(oid)
            if att == 1:
                await self._alert_admins(bot, f"⚠️ <b>Renewal Missing UUID/Inbound</b> — Order <code>#{esc(fresh['order_code'])}</code> (ib={ib_id}).")
            return False

        try:
            done_uuids = {u.strip() for u in str(fresh.get("xui_client_uuid") or "").split(",") if u.strip()}
            done_emails = [e.strip() for e in str(fresh.get("xui_client_email") or "").split(",") if e.strip()]
            for idx, u_val in enumerate(uuids):
                if u_val in done_uuids:
                    continue
                em_val = emails[idx] if idx < len(emails) else f"Global_eSIM_{parent['order_code']}"
                await asyncio.to_thread(
                    self.xui.renew_client,
                    inbound_id=ib_id,
                    client_uuid=u_val,
                    email=em_val,
                    total_gb=gb_lim,
                    validity_days=v_days,
                    protocol=proto,
                )
                done_uuids.add(u_val)
                if em_val and em_val not in done_emails:
                    done_emails.append(em_val)
                ordered_u = [u for u in uuids if u in done_uuids]
                ordered_e = [e for e in emails if e in done_emails] or done_emails
                await self.db.save_order_xui_meta(oid, ",".join(ordered_e), ",".join(ordered_u), ib_id)

            sw = lang == "sw"
            gb_lbl = f"{gb_lim:g} GB" if gb_lim > 0 else ("Bila kikomo" if sw else "Unlimited")
            d_lbl = f"{v_days} " + ("siku" if sw else "days") if v_days > 0 else ("Bila kikomo" if sw else "Unlimited")
            txt = (
                f"🔄✅ <b>Kifurushi Kimehuishwa (Renewed) — #{esc(fresh['order_code'])}</b>\n\n"
                "<blockquote>"
                f"📦 <b>Bidhaa:</b> {esc(fresh['product_name_snapshot'])}\n"
                f"🏷️ <b>Akaunti/ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
                f"📊 <b>Data Mpya:</b> <b>{esc(gb_lbl)}</b>\n"
                f"⏳ <b>Muda Mpya:</b> <b>+{esc(d_lbl)}</b>"
                "</blockquote>\n\n"
                "⚡ <b>Huhitaji kudownload faili jipya!</b> Fungua tu app yako na uwashe faili lako lilelile la zamani — limewaka sasa hivi."
                if sw
                else f"🔄✅ <b>Plan Renewed Successfully — #{esc(fresh['order_code'])}</b>\n\n"
                "<blockquote>"
                f"📦 <b>Plan:</b> {esc(fresh['product_name_snapshot'])}\n"
                f"🏷️ <b>Client ID:</b> <code>{esc(parent.get('xui_client_email') or '')}</code>\n"
                f"📊 <b>Refreshed Quota:</b> <b>{esc(gb_lbl)}</b>\n"
                f"⏳ <b>Extended By:</b> <b>+{esc(d_lbl)}</b>"
                "</blockquote>\n\n"
                "⚡ <b>No new file needed!</b> Simply reconnect using your existing VPN file — it is active now."
            )
            try:
                await bot.send_message(
                    chat_id=fresh["chat_id"],
                    text=txt,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except _TgForbidden:
                logger.warning("User %s blocked bot after 3x-ui renewal #%s; marking delivered.", fresh.get("user_id"), fresh.get("order_code"))
                if hasattr(self.db, "mark_user_blocked"):
                    try:
                        await self.db.mark_user_blocked(int(fresh["user_id"]), True)
                    except Exception:
                        pass
            await self.db.mark_xui_order_delivered(oid)
            return True
        except Exception as exc:  # noqa: BLE001
            attempts = await self.db.bump_delivery_attempt(oid)
            logger.exception("3x-ui renewal failed order %s: %s", fresh["order_code"], exc)
            if attempts in (1, MAX_DELIVERY_ATTEMPTS):
                await self._alert_admins(
                    bot,
                    f"🚨 <b>3x-ui Renew Error</b> — <code>#{esc(fresh['order_code'])}</code>: <code>{esc(str(exc)[:180])}</code>",
                )
            return False

    # ------------------------------------------------------------------ delivery
    async def deliver_and_mark(
        self, bot: Bot, order: dict[str, Any], qr_item: dict[str, Any] | list[dict[str, Any]]
    ) -> bool:
        """Send 1 or more QR eSIMs to the customer. Only marks delivered when Telegram accepts all."""
        _orig_real_bot = bot
        if int(order.get('user_id') or 0) < 0:  # WebDeliveryProxyBot (full pipeline + capture)
            from app.web_auth import WebDeliveryProxyBot
            bot = WebDeliveryProxyBot(bot, self.db, int(order['id']), int(order.get('chat_id') or order['user_id']))
        oid = int(order["id"])
        if oid in self._delivering_orders:
            return False
        self._delivering_orders.add(oid)
        try:
            fresh = await self.db.get_order(oid)
            if fresh and fresh.get("delivered_at"):
                return True
            if fresh and (fresh.get("refunded_at") or str(fresh.get("status") or "").upper() != "PAID"):
                return False
            lang = await self.db.get_user_lang(order["user_id"])
            ptype_chk, _ = await self.db.get_product_delivery_info(int(order["product_id"]))
            eff_ord = fresh or order
            if eff_ord.get("renew_target_order_id"):
                return await self.renew_and_deliver_xui(bot, eff_ord, lang)
            if is_xui_product(ptype_chk) and int(eff_ord.get("is_gift") or 0) != 1:
                return await self.provision_and_deliver_xui(bot, eff_ord, lang)
            if is_xui_file_product(ptype_chk) and int(eff_ord.get("is_gift") or 0) != 1:
                xf_items = qr_item if isinstance(qr_item, list) else ([qr_item] if qr_item else await self.db.get_order_qr_items(oid))
                return await self.provision_and_deliver_xui_file(bot, eff_ord, xf_items, lang)
            if is_ssh_file_product(ptype_chk) and int(eff_ord.get("is_gift") or 0) != 1:
                sf_items = qr_item if isinstance(qr_item, list) else ([qr_item] if qr_item else await self.db.get_order_qr_items(oid))
                return await self.deliver_ssh_file(bot, eff_ord, sf_items, lang)
            if int((fresh or order).get("is_gift") or 0) == 1 and hasattr(self.db, "get_gift_order_items"):
                g_items = await self.db.get_gift_order_items(oid)
                codes_g = [it["plain_code"] for it in g_items if it.get("plain_code")]
                if not codes_g:
                    attempts = await self.db.bump_delivery_attempt(oid)
                    logger.error("Gift code missing/undecryptable for order %s (attempt %s)", order["order_code"], attempts)
                    if attempts in (1, MAX_DELIVERY_ATTEMPTS):
                        await self._alert_admins(
                            bot,
                            f"🚨 <b>Gift Code Decrypt/Missing Error</b> — Order <code>#{esc(order['order_code'])}</code> "
                            "(refused fallback to raw QR for security). Check REDEEM_SECRET / gift stock.",
                        )
                    return False
                sw_g = lang == "sw"
                bot_u = getattr(bot, "username", "") or ""
                redeem_hint = f"@{esc(bot_u)} → /redeem" if bot_u else "/redeem"
                code_lines = "\n".join(f"🎟️ <code>{esc(c)}</code>" for c in codes_g)
                g_txt = (
                    f"🎁 <b>Gift Redeem Code Tayari — Oda #{esc(order['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Bidhaa:</b> {esc(order['product_name_snapshot'])}\n"
                    f"{code_lines}</blockquote>\n\n"
                    f"📤 Mtumie rafiki yako kodi hii ili akomboe kupitia <b>{redeem_hint}</b>."
                    if sw_g
                    else f"🎁 <b>Your Gift Redeem Code(s) — Order #{esc(order['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Item:</b> {esc(order['product_name_snapshot'])}\n"
                    f"{code_lines}</blockquote>\n\n"
                    f"📤 Share this code with your recipient to claim via <b>{redeem_hint}</b>."
                )
                try:
                    await bot.send_message(
                        chat_id=order["chat_id"], text=g_txt, parse_mode=ParseMode.HTML,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                    for it in g_items:
                        await self.db.mark_stock_item_delivered(int(it["id"]))
                    await self.db.mark_order_delivered(oid)
                    return True
                except RetryAfter as exc:
                    logger.warning("Gift delivery rate-limited for %s (retry_after=%ss)", order["order_code"], getattr(exc, "retry_after", "?"))
                    return False
                except Exception as exc:  # noqa: BLE001
                    attempts = await self.db.bump_delivery_attempt(oid)
                    logger.warning("Gift code delivery failed for order %s (attempt %s/%s): %s", order["order_code"], attempts, MAX_DELIVERY_ATTEMPTS, exc)
                    if attempts == MAX_DELIVERY_ATTEMPTS:
                        await self._alert_admins(
                            bot,
                            f"🚨 <b>Gift Delivery Stuck</b> — Order <code>#{esc(order['order_code'])}</code> "
                            f"failed after {MAX_DELIVERY_ATTEMPTS} tries (<code>{esc(type(exc).__name__)}</code>).",
                        )
                    return False
            if isinstance(qr_item, list):
                items = qr_item
            elif int(order.get("quantity") or 1) > 1:
                items = await self.db.get_order_qr_items(oid) or [qr_item]
            else:
                items = [qr_item]
            total = len(items)
            ptype, dnote = await self.db.get_product_delivery_info(order["product_id"])
            try:
                for idx, it in enumerate(items, start=1):
                    if it.get("delivered_at"):
                        continue
                    part = f"{idx}/{total}" if total > 1 else ""
                    uid = await send_qr_delivery(
                        bot, order["chat_id"], order, it, lang, tz_name=self.settings.display_timezone, part_label=part,
                        product_type=ptype, delivery_note=dnote,
                    )
                    await self.db.mark_stock_item_delivered(int(it["id"]))
                    if uid:
                        await self.db.record_sent_qr(uid, int(it["id"]))
                    if total > 1 and idx < total:
                        await asyncio.sleep(0.35)
            except RetryAfter as exc:
                logger.warning(
                    "Delivery rate-limited for order %s (retry_after=%ss); will retry next cycle",
                    order["order_code"], getattr(exc, "retry_after", "?"),
                )
                return False
            except Exception as exc:  # noqa: BLE001 - catch QR/PIL/IO errors as well as TelegramError
                attempts = await self.db.bump_delivery_attempt(oid)
                logger.exception(
                    "Delivery failed for order %s (attempt %s/%s): %s",
                    order["order_code"], attempts, MAX_DELIVERY_ATTEMPTS, exc,
                )
                if attempts == MAX_DELIVERY_ATTEMPTS:
                    await self._alert_admins(
                        bot,
                        "🚨 <b>Delivery stuck</b>\n\n"
                        f"Order <code>#{esc(order['order_code'])}</code> is PAID but the item could not be sent "
                        f"to user <code>{order['user_id']}</code> after {MAX_DELIVERY_ATTEMPTS} tries "
                        f"(<code>{esc(type(exc).__name__)}</code>).\n"
                        "Contact the customer directly. The stock item stays reserved for this order.",
                    )
                return False
            await self.db.mark_order_delivered(oid)
            return True
        finally:
            try:
                if int(order.get('user_id') or 0) < 0 or str(order.get('payment_method') or '').upper() == 'WALLET':
                    from app.web_auth import notify_admins_web_or_wallet_order
                    _ord_done = await self.db.get_order(oid)
                    if _ord_done and str(_ord_done.get('status') or '').upper() in ('PAID', 'PAID_NO_STOCK'):
                        await notify_admins_web_or_wallet_order(_orig_real_bot, self.db, self.settings, _ord_done)
            except Exception:
                pass
            self._delivering_orders.discard(oid)

    # ------------------------------------------------------------------ manual (Selcom Lipa) decisions
    async def _finish_manual_approval(self, bot: Bot, res: dict[str, Any]) -> dict[str, Any]:
        order = res["order"]
        lang = await self.db.get_user_lang(order["user_id"])
        res["delivered"] = False
        if res["out_of_stock"]:
            try:
                await bot.send_message(
                    chat_id=order["chat_id"],
                    text=t(
                        "manual_paid_no_stock",
                        lang,
                        order_code=esc(order["order_code"]),
                        amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
                        support=esc(self.settings.support_contact),
                    ),
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except TelegramError as exc:
                logger.error("Could not send no-stock notice for order %s: %s", order["id"], exc)
        elif order.get("fulfillment_mode") == "MANUAL":
            await self._notify_buyer_manual_pending(bot, order, lang)
            res["delivered"] = True
        else:
            res["delivered"] = await self.deliver_and_mark(bot, order, res.get("qr_items") or res.get("qr_item") or [])
        await self._close_payment_message(bot, order, "order_paid_closed")
        await self._reward_referrer(bot, order)
        await self._reward_loyalty(bot, order)
        await self._credit_vendor(bot, order)
        await notify_admins_sale(
            bot=bot,
            settings=self.settings,
            db=self.db,
            order=order,
            remaining_stock=res["remaining_stock"],
            out_of_stock=res["out_of_stock"],
            qr_item=res.get("qr_item"),
        )
        if not res["out_of_stock"]:
            from app.channel_board import maybe_notify_channel_on_sale
            await maybe_notify_channel_on_sale(bot, self.db, self.settings, order, res["remaining_stock"])
        return res

    async def approve_manual(self, bot: Bot, order_id: int, admin_id: int, allow_self: bool = False) -> dict[str, Any] | None:
        """Admin approved a Selcom screenshot. None = the order was already decided (double tap / other admin).
        Otherwise returns the atomic result plus `delivered` (False when the stock was empty or Telegram failed)."""
        res = await self.db.approve_manual_order_atomic(order_id, admin_id, allow_self=allow_self)
        if not res:
            return None
        return await self._finish_manual_approval(bot, res)

    async def force_approve_order(self, bot: Bot, order_id: int, admin_id: int) -> dict[str, Any] | None:
        """Owner emergency manual approval for PENDING, AWAITING_APPROVAL, or EXPIRED orders."""
        res = await self.db.force_approve_order_atomic(order_id, admin_id)
        if not res:
            return None
        return await self._finish_manual_approval(bot, res)

    async def approve_dalipay_order(
        self,
        bot: Bot,
        order_id: int,
        dalipay_uuid: str,
        *,
        reference: str = "",
        amount_tzs: int = 0,
        grace_minutes: int = 120,
    ) -> dict[str, Any] | None:
        """Atomically fulfill a DALIPAY order and run the standard delivery pipeline."""
        res = await self.db.approve_dalipay_order_atomic(
            order_id,
            dalipay_uuid,
            reference=reference,
            amount_tzs=amount_tzs,
            grace_minutes=grace_minutes,
        )
        if not res:
            return None
        return await self._finish_manual_approval(bot, res)

    async def handle_dalipay_event(self, bot: Bot, evt: dict[str, Any]) -> dict[str, Any]:
        """Idempotently process a verified Dalipay webhook or polling status update for orders & top-ups."""
        status = str(evt.get("status") or "").strip().lower()
        uid = str(evt.get("uuid") or "").strip()
        ref = str(evt.get("reference") or "").strip()
        ext = str(evt.get("external_id") or "").strip()
        amt = int(evt.get("amount_tzs") or 0)
        currency = str(evt.get("currency") or "TZS").strip().upper()
        reason = str(evt.get("reason") or "").strip()

        if status == "success" and currency != "TZS":
            logger.warning("Dalipay event ignored: unexpected currency=%s uuid=%s ext=%s", currency, uid, ext)
            return {"ok": True, "action": "ignored_currency", "currency": currency}

        order = await self.db.get_order_by_dalipay_ref(uuid=uid, external_id=ext)
        if order:
            oid = int(order["id"])
            if order.get("status") in ("PAID", "PAID_NO_STOCK"):
                return {"ok": True, "action": "already_paid", "kind": "order", "order_code": order["order_code"]}
            if status == "success":
                res = await self.approve_dalipay_order(
                    bot, oid, uid or str(order.get("dalipay_uuid") or ext),
                    reference=ref, amount_tzs=amt,
                )
                if not res:
                    return {"ok": True, "action": "ignored_or_duplicate", "kind": "order", "order_code": order["order_code"]}
                return {"ok": True, "action": "paid", "kind": "order", "order_code": order["order_code"], "delivered": bool(res.get("delivered"))}
            if status == "failed":
                await self.db.mark_dalipay_order_failed(oid, reason or "Payment declined or cancelled")
                try:
                    u_row = await self.db.get_user(int(order["user_id"]))
                    lg = u_row["lang"] if u_row else "sw"
                    fail_msg = (
                        f"❌ <b>Malipo ya Dalipay Yameshindikana — #{esc(order['order_code'])}</b>\n\n"
                        f"<blockquote>{esc(reason or 'Muamala umekataliwa au haujakamilika.')}\n"
                        "Unaweza kubonyeza <b>📲 Tuma USSD Push Tena</b> au ubadili namba ya simu kujaribu tena.</blockquote>"
                        if lg == "sw"
                        else f"❌ <b>Dalipay Payment Failed — #{esc(order['order_code'])}</b>\n\n"
                        f"<blockquote>{esc(reason or 'Transaction was declined or cancelled.')}\n"
                        "You can tap <b>📲 Retry USSD Push</b> to try again.</blockquote>"
                    )
                    from app.button_style import InlineKeyboardButton as _DPB, InlineKeyboardMarkup as _DPM, make_button as _dpmb
                    fail_kb = _DPM([
                        [_dpmb("📲 Jaribu USSD Push Tena" if lg == "sw" else "📲 Retry USSD Push", f"o:dpretry:{oid}", "success")],
                        [_DPB(text=("🔄 Badili Njia ya Malipo" if lg == "sw" else "🔄 Switch Payment Method"), callback_data=f"o:swpay:{oid}")],
                    ])
                    edited_live = False
                    pm_id = order.get("payment_message_id")
                    if pm_id:
                        try:
                            await bot.edit_message_text(
                                chat_id=int(order["chat_id"]),
                                message_id=int(pm_id),
                                text=fail_msg,
                                parse_mode=ParseMode.HTML,
                                reply_markup=fail_kb,
                            )
                            edited_live = True
                        except TelegramError:
                            edited_live = False
                    if not edited_live:
                        await bot.send_message(
                            chat_id=int(order["chat_id"]),
                            text=fail_msg,
                            parse_mode=ParseMode.HTML,
                            reply_markup=fail_kb,
                        )
                except TelegramError:
                    pass
                return {"ok": True, "action": "failed", "kind": "order", "order_code": order["order_code"]}
            return {"ok": True, "action": "processing", "kind": "order", "order_code": order["order_code"]}

        topup = await self.db.get_topup_by_dalipay_ref(uuid=uid, external_id=ext)
        if topup:
            tid = int(topup["id"])
            if topup.get("status") == "PAID":
                return {"ok": True, "action": "already_paid", "kind": "topup", "topup_code": topup["topup_code"]}
            if status == "success":
                tres = await self.db.approve_dalipay_topup_atomic(
                    tid, uid or str(topup.get("dalipay_uuid") or ext),
                    reference=ref, amount_tzs=amt,
                )
                if not tres:
                    return {"ok": True, "action": "ignored_or_duplicate", "kind": "topup", "topup_code": topup["topup_code"]}
                await self._notify_topup_completed(bot, tres)
                return {"ok": True, "action": "paid", "kind": "topup", "topup_code": topup["topup_code"]}
            if status == "failed":
                await self.db.mark_dalipay_topup_failed(tid, reason or "Payment declined or cancelled")
                try:
                    u_row = await self.db.get_user(int(topup["user_id"]))
                    lg = u_row["lang"] if u_row else "sw"
                    fail_msg = (
                        f"❌ <b>Malipo ya Top-Up Yameshindikana — #{esc(topup['topup_code'])}</b>\n\n"
                        f"<blockquote>{esc(reason or 'Muamala umekataliwa au haujakamilika.')}\n"
                        "Unaweza kujaribu tena kwa kubonyeza kitufe cha USSD Push.</blockquote>"
                        if lg == "sw"
                        else f"❌ <b>Wallet Top-Up Failed — #{esc(topup['topup_code'])}</b>\n\n"
                        f"<blockquote>{esc(reason or 'Transaction was declined or cancelled.')}\n"
                        "You can retry the USSD Push anytime.</blockquote>"
                    )
                    await bot.send_message(chat_id=int(topup["chat_id"]), text=fail_msg, parse_mode=ParseMode.HTML)
                except TelegramError:
                    pass
                return {"ok": True, "action": "failed", "kind": "topup", "topup_code": topup["topup_code"]}
            return {"ok": True, "action": "processing", "kind": "topup", "topup_code": topup["topup_code"]}

        logger.info("Dalipay event unmatched: uuid=%s ext=%s status=%s", uid, ext, status)
        return {"ok": True, "action": "unmatched"}

    async def poll_dalipay_pending(self, bot: Bot) -> int:
        """Backup status polling for open Dalipay orders & top-ups (since Dalipay does not retry webhooks)."""
        dp = self.dalipay
        if dp is None or not getattr(dp, "is_configured", False):
            return 0
        settled = 0
        try:
            open_orders = await self.db.get_open_dalipay_orders(grace_minutes=120)
            for o in open_orders[:15]:
                uid = str(o.get("dalipay_uuid") or "").strip()
                if not uid:
                    continue
                st_res = await dp.acheck_collection_status(uid)
                if not st_res.get("ok"):
                    continue
                st = st_res.get("status", "")
                if st in ("success", "failed"):
                    ev = await self.handle_dalipay_event(bot, st_res)
                    if ev.get("action") == "paid":
                        settled += 1
            open_topups = await self.db.get_open_dalipay_topups(grace_minutes=120)
            for tp in open_topups[:15]:
                uid = str(tp.get("dalipay_uuid") or "").strip()
                if not uid:
                    continue
                st_res = await dp.acheck_collection_status(uid)
                if not st_res.get("ok"):
                    continue
                st = st_res.get("status", "")
                if st in ("success", "failed"):
                    ev = await self.handle_dalipay_event(bot, st_res)
                    if ev.get("action") == "paid":
                        settled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dalipay status polling error: %s", exc)
        return settled

    async def approve_selcom_sms_order(
        self,
        bot: Bot,
        order_id: int,
        receipt_id: int,
        trans_id: str,
        admin_id: int = 0,
        allow_self: bool = True,
    ) -> dict[str, Any] | None:
        """Atomically claim Selcom SMS receipt + fulfill order, then run standard delivery pipeline (C3)."""
        res = await self.db.approve_selcom_sms_order_atomic(
            order_id=order_id,
            receipt_id=receipt_id,
            trans_id=trans_id,
            admin_id=admin_id,
            allow_self=allow_self,
            grace_minutes=getattr(self.settings, "late_payment_grace_minutes", 120),
        )
        if not res:
            return None
        return await self._finish_manual_approval(bot, res)

    async def _reward_referrer(self, bot: Bot, order: dict[str, Any]) -> None:
        info = await self.db.credit_referral_commission(
            int(order["id"]), default_tzs_rate=getattr(self.settings, "usdt_to_tzs_rate", 2700)
        )
        if not info:
            return
        ref_id = info["referrer_id"]
        ref_lang = await self.db.get_user_lang(ref_id)
        try:
            await bot.send_message(
                chat_id=ref_id,
                text=t(
                    "referral_earned_notice",
                    ref_lang,
                    order_code=esc(info["order_code"]),
                    pct=info["pct"],
                    comm=f"{info['commission_usdt']:.2f}",
                    balance=f"{info['new_balance_usdt']:.2f}",
                ),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.debug("Could not notify referrer %s: %s", ref_id, exc)
        if hasattr(self.db, "check_and_award_referral_milestones"):
            try:
                unlocked = await self.db.check_and_award_referral_milestones(ref_id)
                for ms in unlocked:
                    ms_txt = (
                        f"🏆 <b>Hongera! Umevuka Lengo la Referral!</b>\n\n"
                        f"<blockquote>👥 Wanunuzi waliokamilika: <b>{ms['paid_buyers']}</b> (Lengo: {ms['milestone']})\n"
                        f"🎁 Bonus ya Wallet: <b>+{ms['bonus_usdt']:.2f} USDT</b></blockquote>"
                        if ref_lang == "sw"
                        else f"🏆 <b>Referral Milestone Unlocked!</b>\n\n"
                        f"<blockquote>Paid referred buyers: <b>{ms['paid_buyers']}</b> (Milestone: {ms['milestone']})\n"
                        f"🎁 Wallet Bonus: <b>+{ms['bonus_usdt']:.2f} USDT</b></blockquote>"
                    )
                    await bot.send_message(chat_id=ref_id, text=ms_txt, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.debug("Referral milestone check failed for %s: %s", ref_id, exc)

    async def _reward_loyalty(self, bot: Bot, order: dict[str, Any]) -> None:
        if not hasattr(self.db, "credit_loyalty_cashback"):
            return
        info = await self.db.credit_loyalty_cashback(
            int(order["id"]), default_tzs_rate=getattr(self.settings, "usdt_to_tzs_rate", 2700)
        )
        if not info:
            return
        u_lang = await self.db.get_user_lang(info["user_id"])
        txt = (
            f"{info['badge']} <b>Zawadi ya Uaminifu (Loyalty Cashback)!</b>\n\n"
            f"<blockquote>Ngazi yako: <b>{esc(info['tier_name'])} ({info['pct']}%)</b>\n"
            f"🧾 Oda: <code>#{esc(info['order_code'])}</code>\n"
            f"💵 Cashback: <b>+{info['cashback_usdt']:.2f} USDT</b>\n"
            f"👛 Salio Jipya la Wallet: <b>{info['new_balance_usdt']:.2f} USDT</b></blockquote>"
            if u_lang == "sw"
            else f"{info['badge']} <b>Loyalty Cashback Reward!</b>\n\n"
            f"<blockquote>Your Tier: <b>{esc(info['tier_name'])} ({info['pct']}%)</b>\n"
            f"🧾 Order: <code>#{esc(info['order_code'])}</code>\n"
            f"💵 Cashback: <b>+{info['cashback_usdt']:.2f} USDT</b>\n"
            f"👛 New Wallet Balance: <b>{info['new_balance_usdt']:.2f} USDT</b></blockquote>"
        )
        try:
            await bot.send_message(
                chat_id=info["chat_id"],
                text=txt,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.debug("Could not notify loyalty cashback for user %s: %s", info["user_id"], exc)

    async def _notify_buyer_manual_pending(self, bot: Bot, order: dict[str, Any], lang: str) -> None:
        try:
            from app.button_style import InlineKeyboardMarkup as _IKM, make_button as _mb
            chat_kb = _IKM([[_mb("💬 Wasiliana na Muuzaji" if lang == "sw" else "💬 Chat with Seller", f"och:open:{order['id']}", "primary")]])
            await bot.send_message(
                chat_id=int(order["chat_id"]),
                text=(
                    f"✅ <b>Malipo Yamethibitishwa — Oda #{esc(order['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Bidhaa:</b> {esc(order['product_name_snapshot'])}\n"
                    "Muuzaji amepokea oda yako na atakuwasilishia bidhaa hapa hapa kwenye chat.</blockquote>"
                    if lang == "sw"
                    else f"✅ <b>Payment Confirmed — Order #{esc(order['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Item:</b> {esc(order['product_name_snapshot'])}\n"
                    "The seller has been notified and will deliver your item right here in chat.</blockquote>"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=chat_kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.debug("Could not notify manual buyer for order %s: %s", order.get("id"), exc)
        # If this MANUAL product belongs to the Admin store (not a vendor), send Admin direct Deliver/Chat buttons
        try:
            prod = await self.db.get_product(int(order["product_id"])) if order.get("product_id") else None
            if prod and prod.get("vendor_id") is None:
                from app.button_style import InlineKeyboardButton as _IB, InlineKeyboardMarkup as _IKM2
                oid = int(order["id"])
                adm_kb = _IKM2([[
                    _IB(text="📦 Tuma Bidhaa", callback_data=f"och:dlv:{oid}"),
                    _IB(text="💬 Chat na Mteja", callback_data=f"och:open:{oid}"),
                ]])
                adm_txt = (
                    f"📦 <b>Oda Mpya ya MANUAL (Admin) — #{esc(order['order_code'])}</b>\n\n"
                    f"<blockquote>🏷️ <b>Bidhaa:</b> {esc(order['product_name_snapshot'])}\n"
                    f"👤 <b>Mteja:</b> <code>{order['user_id']}</code></blockquote>\n"
                    "Bonyeza <b>📦 Tuma Bidhaa</b> hapa chini kumkabidhi mteja:"
                )
                for aid in getattr(self.settings, "admin_ids", ()):
                    try:
                        await bot.send_message(chat_id=int(aid), text=adm_txt, parse_mode=ParseMode.HTML, reply_markup=adm_kb)
                    except TelegramError:
                        pass
        except Exception as exc:
            logger.debug("Could not alert admins for admin manual order %s: %s", order.get("id"), exc)

    async def _credit_vendor(self, bot: Bot, order: dict[str, Any]) -> None:
        if not hasattr(self.db, "credit_vendor_sale"):
            return
        info = await self.db.credit_vendor_sale(
            int(order["id"]), default_tzs_rate=getattr(self.settings, "usdt_to_tzs_rate", 2700)
        )
        if not info:
            return
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            if info.get("fulfillment_mode") == "MANUAL":
                v_txt = (
                    f"📦 <b>Oda Mpya ya Kufanyia Delivery — {esc(info['shop_name'])}!</b>\n\n"
                    f"<blockquote>🧾 <b>Oda:</b> <code>#{esc(info['order_code'])}</code>\n"
                    f"📦 <b>Bidhaa:</b> {esc(info['product_name'])}\n"
                    f"💵 <b>Kiasi Chako ({100 - info['commission_pct']}%):</b> <b>+${info['net_usdt']:.2f} USDT</b> (Escrow)\n"
                    f"⏳ <b>Pending Escrow:</b> ${info['new_pending_usdt']:.2f} USDT</blockquote>\n"
                    "Bonyeza <b>📦 Tuma Bidhaa</b> hapa chini kumfikishia mteja bidhaa/huduma yake kupitia bot:"
                )
                v_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(text="📦 Tuma Bidhaa", callback_data=f"v:dlv:{info['order_id']}"),
                        InlineKeyboardButton(text="💬 Chat na Mteja", callback_data=f"och:open:{info['order_id']}"),
                    ]
                ])
            else:
                v_txt = (
                    f"💰 <b>Mauzo Mapya — {esc(info['shop_name'])}!</b>\n\n"
                    f"<blockquote>🧾 <b>Oda:</b> <code>#{esc(info['order_code'])}</code>\n"
                    f"📦 <b>Bidhaa:</b> {esc(info['product_name'])}\n"
                    f"💵 <b>Jumla:</b> ${info['gross_usdt']:.2f} USDT\n"
                    f"🤝 <b>Kamisheni ({info['commission_pct']}%):</b> -${info['commission_usdt']:.2f} USDT\n"
                    f"✅ <b>Umeingiza:</b> <b>+${info['net_usdt']:.2f} USDT</b>\n"
                    f"🏦 <b>Salio Jipya:</b> <b>${info['new_balance_usdt']:.2f} USDT</b></blockquote>"
                )
                v_kb = None
            await bot.send_message(
                chat_id=info["vendor_user_id"],
                text=v_txt,
                parse_mode=ParseMode.HTML,
                reply_markup=v_kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            if info.get("fulfillment_mode") != "MANUAL":
                rem_v = await self.db.count_available_stock(int(order["product_id"]))
                if rem_v < 3:
                    await bot.send_message(
                        chat_id=info["vendor_user_id"],
                        text=(
                            f"⚠️ <b>Stoo Inakaribia Kuisha — {esc(info['product_name'])}</b>\n"
                            f"Imebaki: <b>{rem_v}</b> tu. Tumia /vendor → Bidhaa &amp; Stoo kuongeza stoo mpya."
                        ),
                        parse_mode=ParseMode.HTML,
                    )
        except TelegramError as exc:
            logger.debug("Could not notify vendor %s: %s", info["vendor_user_id"], exc)

    async def reject_manual(
        self, bot: Bot, order_id: int, admin_id: int, reason_code: str = "", custom_reason: str = ""
    ) -> dict[str, Any] | None:
        order = await self.db.reject_manual_order(order_id, admin_id)
        if not order:
            return None
        lang = await self.db.get_user_lang(order["user_id"])
        reason_text = (custom_reason or "").strip() or reject_reason_label(reason_code, lang)
        msg_text = (
            t(
                "manual_rejected_reason",
                lang,
                order_code=esc(order["order_code"]),
                reason=esc(reason_text),
                support=esc(self.settings.support_contact),
            )
            if reason_text
            else t(
                "manual_rejected",
                lang,
                order_code=esc(order["order_code"]),
                support=esc(self.settings.support_contact),
            )
        )
        try:
            await bot.send_message(
                chat_id=order["chat_id"],
                text=msg_text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.warning("Could not tell user about the rejected order %s: %s", order["id"], exc)
        return order

    async def request_new_proof(
        self, bot: Bot, order_id: int, admin_id: int, custom_note: str = ""
    ) -> dict[str, Any] | None:
        order = await self.db.request_new_proof(
            order_id, admin_id, extra_minutes=self.settings.selcom_order_expire_minutes
        )
        if not order:
            return None
        lang = await self.db.get_user_lang(order["user_id"])
        note = (custom_note or "").strip()
        msg_text = (
            t(
                "manual_request_new_proof_note",
                lang,
                order_code=esc(order["order_code"]),
                amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
                note=esc(note),
            )
            if note
            else t(
                "manual_request_new_proof",
                lang,
                order_code=esc(order["order_code"]),
                amount_tzs=fmt_tzs(order.get("expected_amount_tzs")),
            )
        )
        try:
            sent = await bot.send_message(
                chat_id=order["chat_id"],
                text=msg_text,
                parse_mode=ParseMode.HTML,
                reply_markup=reupload_proof_kb(order["id"], lang),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            if sent and sent.message_id:
                await self.db.set_order_payment_message_id(order["id"], sent.message_id)
        except TelegramError as exc:
            logger.warning("Could not ask user for new proof on order %s: %s", order["id"], exc)
        return order

    async def retry_undelivered(self, bot: Bot) -> int:
        """Re-send QR codes that were paid for but never reached the customer."""
        sent = 0
        for order in await self.db.get_undelivered_paid_orders(MAX_DELIVERY_ATTEMPTS):
            try:
                ptype_r, _ = await self.db.get_product_delivery_info(int(order["product_id"]))
                if order.get("renew_target_order_id") or is_xui_product(ptype_r):
                    if await self.deliver_and_mark(bot, order, []):
                        sent += 1
                    continue
                qr_items = await self.db.get_order_qr_items(order["id"])
                if not qr_items:
                    continue
                if await self.deliver_and_mark(bot, order, qr_items):
                    sent += 1
            except Exception:
                logger.exception("Unhandled error retrying delivery for order %s", order.get("id"))
        return sent

    async def auto_fulfill_waiting(self, bot: Bot) -> int:
        """If the admin restocked, automatically serve customers who paid while stock was empty."""
        done = 0
        for order in await self.db.get_paid_no_stock_orders():
            try:
                need = max(1, int(order.get("quantity") or 1))
                if await self.db.count_available_stock(order["product_id"]) < need:
                    continue
                res = await self.db.fulfill_pending_no_stock_order(order["id"])
                if not res:
                    continue
                delivered = await self.deliver_and_mark(bot, res["order"], res.get("qr_items") or res["qr_item"])
                if delivered:
                    done += 1
                    await self._alert_admins(
                        bot,
                        f"✅ Order <code>#{esc(order['order_code'])}</code> was auto-delivered after restock. "
                        f"Stock left: <b>{res['remaining_stock']}</b>.",
                    )
                else:
                    await self._alert_admins(
                        bot,
                        f"⚠️ Order <code>#{esc(order['order_code'])}</code> got a new eSIM after restock but "
                        "<b>delivery FAILED</b> (user may have blocked the bot). The eSIM stays reserved and the "
                        "bot keeps retrying.",
                    )
            except Exception:
                logger.exception("Unhandled error auto-fulfilling order %s", order.get("id"))

        # F2: Also alert any waitlisted users whose product now has sellable stock
        try:
            for pid in await self.db.get_restocked_waitlist_product_ids():
                await self.notify_waitlist_for_product(bot, pid)
        except Exception:
            logger.exception("Waitlist restock notification sweep failed")
        return done

    async def notify_waitlist_for_product(self, bot: Bot, product_id: int) -> int:
        """Notify all users waiting for a restocked product and clear its waitlist."""
        prod = await self.db.get_product(product_id)
        if not prod or not prod["is_active"] or int(prod["stock_count"]) <= 0:
            return 0
        waiters = await self.db.pop_waitlist_users(product_id)
        if not waiters:
            return 0
        stock = int(prod["stock_count"])
        sent = 0
        for w in waiters:
            uid = int(w["user_id"])
            if self.db.is_user_banned_fast(uid):
                continue
            lang = w.get("lang") or "en"
            pname = prod["name_sw"] if lang == "sw" else prod["name_en"]
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=t("waitlist_restocked", lang, name=esc(pname), stock=stock),
                    parse_mode=ParseMode.HTML,
                    reply_markup=restock_alert_kb(product_id, lang),
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                sent += 1
            except Forbidden:
                await self.db.mark_user_blocked(uid, True)
            except TelegramError as exc:
                logger.debug("Waitlist alert failed for user %s: %s", uid, exc)
            await asyncio.sleep(0.05)
        if sent > 0:
            logger.info("Sent restock alert for product %s to %d waitlisted user(s)", product_id, sent)
        return sent

    # ------------------------------------------------------------------ customer-triggered refresh
    async def refresh_for_customer(self, bot: Bot) -> dict[str, Any]:
        """Used by the customer's Verify button.

        * a scan is running right now -> WAIT for it to finish (the caller then reads the fresh order
          state from the DB) instead of answering "not found" without having looked at anything;
        * a scan finished a moment ago -> do not hammer Binance, the caller reads the DB;
        * otherwise run a scan."""
        if self._scan_lock.locked():
            async with self._scan_lock:
                pass
            return {"matched_ids": set(), "expired_count": 0, "api_error": self._last_api_error, "scanned": False}
        if time.monotonic() - self._last_scan_end < GLOBAL_SCAN_GAP_SECONDS:
            return {"matched_ids": set(), "expired_count": 0, "api_error": self._last_api_error, "scanned": False}
        # Customer Verify tap runs Binance scan only (never waits behind slow housekeeping)
        result = await self.process_pending_orders(bot, include_housekeeping=False)
        result["scanned"] = True
        return result

    async def run_housekeeping(self, bot: Bot) -> None:
        """Retry failed deliveries, serve restocked orders, notify waitlists, reconcile referrals.
        Guarded by its own lock so it never blocks Binance scans or customer Verify taps (M8)."""
        if self._housekeeping_lock.locked():
            return
        async with self._housekeeping_lock:
            try:
                await self.retry_undelivered(bot)
                await self.auto_fulfill_waiting(bot)
                for ref_ord in await self.db.get_uncredited_referral_orders():
                    await self._reward_referrer(bot, ref_ord)
                if hasattr(self.db, "get_uncredited_cashback_orders"):
                    for cb_ord in await self.db.get_uncredited_cashback_orders():
                        await self._reward_loyalty(bot, cb_ord)
                if hasattr(self.db, "get_uncredited_vendor_orders"):
                    for v_ord in await self.db.get_uncredited_vendor_orders():
                        await self._credit_vendor(bot, v_ord)
                if hasattr(self.db, "claim_stuck_selcom_sms_receipts"):
                    for st_rcpt in await self.db.claim_stuck_selcom_sms_receipts(90):
                        await self._alert_admins(
                            bot,
                            "🚨 <b>Selcom SMS Receipt Iliyokwama (Recovery)</b>\n\n"
                            f"<blockquote>💰 <b>Amount:</b> <code>{fmt_tzs(st_rcpt.get('amount_tzs'))}</code> TZS\n"
                            f"🔑 <b>TransID:</b> <code>{esc(st_rcpt.get('trans_id') or '-')}</code>\n"
                            f"👤 <b>Payer:</b> {esc(st_rcpt.get('payer') or '-')}</blockquote>\n"
                            "<i>Bot ilizimika katikati ya uchakataji wa SMS hii. Hakiki na pitisha kupitia /sms au /admin.</i>",
                        )
            except Exception:
                logger.exception("Housekeeping step failed")

    # ------------------------------------------------------------------ main loop
    async def process_pending_orders(self, bot: Bot, *, include_housekeeping: bool = True) -> dict[str, Any]:
        """Expire overdue orders, query Binance for what is needed, and fulfill matches."""
        async with self._scan_lock:
            try:
                result = await self._scan(bot)
            finally:
                self._last_scan_end = time.monotonic()
            self._last_api_error = result.get("api_error")
        if include_housekeeping:
            try:
                await self.run_housekeeping(bot)
            except Exception:
                logger.exception("Housekeeping failed")
        # Poll Dalipay outside _scan_lock so slow/down Dalipay API cannot stall Binance scans
        dp_lock = getattr(self, "_dalipay_poll_lock", None)
        if dp_lock is None:
            dp_lock = asyncio.Lock()
            self._dalipay_poll_lock = dp_lock
        if not dp_lock.locked():
            async with dp_lock:
                try:
                    dp_paid = await self.poll_dalipay_pending(bot)
                    if dp_paid:
                        logger.info("Dalipay polling settled %s payment(s)", dp_paid)
                except Exception:
                    logger.exception("Dalipay backup polling failed")
        return result

    async def _credit_underpayment_to_wallet(self, bot: Bot, order: dict[str, Any], tx: IncomingTx, exp_amt: Decimal) -> bool:
        """Credit underpaid Binance deposit directly into the buyer's Wallet instead of leaving funds stuck."""
        if tx.amount < Decimal("0.01"):
            return False
        wres = await self.db.credit_wallet_from_underpaid_tx(
            order_id=order["id"],
            tx_uid=tx.tx_uid,
            raw_tx_id=tx.raw_tx_id,
            payment_method=order["payment_method"],
            received_usdt=tx.amount,
        )
        if not wres:
            return False
        short = max(Decimal("0.01"), (exp_amt - tx.amount).quantize(Decimal("0.01")))
        lang = await self.db.get_user_lang(order["user_id"])
        try:
            await bot.send_message(
                chat_id=order["chat_id"],
                text=t(
                    "wallet_underpay_notice",
                    lang,
                    order_code=esc(order["order_code"]),
                    received=_money(tx.amount),
                    expected=esc(order["expected_amount"]),
                    balance=f"{wres['new_balance_usdt']:.2f}",
                    short=f"{short:.2f}",
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        await self._close_payment_message(bot, order, "order_expired_closed")
        await self.alert_admins(
            bot,
            f"👛 <b>Underpayment auto-credited to Wallet</b>\n"
            f"Order: <code>#{esc(order['order_code'])}</code> | User: <code>{order['user_id']}</code>\n"
            f"Received: <b>{_money(tx.amount)} USDT</b> (expected {esc(order['expected_amount'])} USDT)\n"
            f"New Wallet Balance: <b>{wres['new_balance_usdt']:.2f} USDT</b>",
        )
        return True

    async def _complete_order(
        self, bot: Bot, order: dict[str, Any], tx: IncomingTx, *, credit_overpay: bool = True
    ) -> bool:
        result = await self.db.fulfill_order_atomic(
            order_id=order["id"],
            tx_uid=tx.tx_uid,
            raw_tx_id=tx.raw_tx_id,
            payment_method=order["payment_method"],
            paid_amount=_money(tx.amount),
            credit_overpay=credit_overpay,
        )
        if not result:
            return False

        updated_order = result["order"]
        lang = await self.db.get_user_lang(updated_order["user_id"])

        if result["out_of_stock"]:
            try:
                await bot.send_message(
                    chat_id=updated_order["chat_id"],
                    text=t(
                        "paid_no_stock_notice",
                        lang,
                        order_code=esc(updated_order["order_code"]),
                        amount=esc(updated_order["expected_amount"]),
                        tx_id=esc(updated_order["tx_id"]),
                        support=esc(self.settings.support_contact),
                    ),
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except TelegramError as exc:
                logger.error("Could not send no-stock notice for order %s: %s", updated_order["id"], exc)
        elif updated_order.get("fulfillment_mode") == "MANUAL":
            await self._notify_buyer_manual_pending(bot, updated_order, lang)
        else:
            await self.deliver_and_mark(bot, updated_order, result.get("qr_items") or result.get("qr_item") or [])

        await self._close_payment_message(bot, order, "order_paid_closed")
        # M2: Overpayment change for BINANCE_PAY was already credited atomically inside fulfill_order_atomic()
        try:
            excess = result.get("overpay_excess") or Decimal("0.00")
            credited = result.get("overpay_credited") or Decimal("0.00")
            new_bal = result.get("overpay_new_balance")
            if credited >= Decimal("0.01") and new_bal is not None:
                try:
                    await bot.send_message(
                        chat_id=updated_order["chat_id"],
                        text=t(
                            "wallet_overpay_notice",
                            lang,
                            order_code=esc(updated_order["order_code"]),
                            paid=_money(tx.amount),
                            expected=esc(updated_order["expected_amount"]),
                            excess=f"{credited:.2f}",
                            balance=f"{new_bal:.2f}",
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass
                await self.alert_admins(
                    bot,
                    f"💰 <b>Overpayment credited to Wallet</b>\n"
                    f"Order: <code>#{esc(updated_order['order_code'])}</code> | User: <code>{updated_order['user_id']}</code>\n"
                    f"Added: <b>+{credited:.2f} USDT</b> (New wallet: <b>{new_bal:.2f} USDT</b>)",
                )
            elif excess >= Decimal("0.01"):
                await self.alert_admins(
                    bot,
                    f"⚠️ <b>Overpayment on {esc(updated_order.get('payment_method'))} (Manual Review)</b>\n"
                    f"Order: <code>#{esc(updated_order['order_code'])}</code> | User: <code>{updated_order['user_id']}</code>\n"
                    f"Paid: <b>{_money(tx.amount)} USDT</b> (expected {esc(updated_order['expected_amount'])} USDT, excess +{excess:.2f} USDT).\n"
                    "<i>Not auto-credited to wallet for security.</i>",
                )
        except Exception:
            logger.exception("Overpayment notification failed for order %s", updated_order["id"])
        await self._reward_referrer(bot, updated_order)
        await self._reward_loyalty(bot, updated_order)
        await self._credit_vendor(bot, updated_order)
        await notify_admins_sale(
            bot=bot,
            settings=self.settings,
            db=self.db,
            order=updated_order,
            remaining_stock=result["remaining_stock"],
            out_of_stock=result["out_of_stock"],
            qr_item=result.get("qr_item"),
        )
        if not result["out_of_stock"]:
            from app.channel_board import maybe_notify_channel_on_sale
            await maybe_notify_channel_on_sale(bot, self.db, self.settings, updated_order, result["remaining_stock"])
        return True

    async def _scan(self, bot: Bot) -> dict[str, Any]:
        matched_ids: set[int] = set()
        api_error: str | None = None
        grace = self.settings.late_payment_grace_minutes

        # 1. Expire overdue PENDING orders (and close their payment messages)
        expired_orders = await self.db.expire_overdue_orders()
        for exp in expired_orders:
            manual = is_selcom(exp)
            is_dp = exp.get("payment_method") == "DALIPAY"
            is_tzs_exp = manual or is_dp
            exp_key = "selcom_order_expired" if manual else ("dalipay_order_expired" if is_dp else "order_expired")
            try:
                lang = await self.db.get_user_lang(exp["user_id"])
                exp_text = t(
                    exp_key,
                    lang,
                    order_code=esc(exp["order_code"]),
                    amount=esc(exp["expected_amount"]),
                    amount_tzs=fmt_tzs(exp.get("expected_amount_tzs")),
                    minutes=self.settings.selcom_order_expire_minutes if is_tzs_exp else self.settings.order_expire_minutes,
                    grace=grace,
                    support=esc(self.settings.support_contact),
                )
                exp_kb = None
                if manual and grace > 0:
                    late_hint = (
                        f"\n\n📩 <i>Umeshalipa tayari? Bado unaweza kutuma SMS ya Selcom ndani ya dakika {grace} kupitia kitufe hapa chini.</i>"
                        if lang == "sw"
                        else f"\n\n📩 <i>Already paid? You can still paste your Selcom SMS within {grace} min using the button below.</i>"
                    )
                    exp_text += late_hint
                    exp_kb = reupload_proof_kb(exp["id"], lang)
                await bot.send_message(
                    chat_id=exp["chat_id"],
                    text=exp_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=exp_kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except TelegramError as exc:
                logger.debug("Could not send expiry message for order %s: %s", exp["id"], exc)
            await self._close_payment_message(
                bot, exp, "selcom_expired_closed" if is_tzs_exp else "order_expired_closed"
            )

        # 1a. Expire overdue PENDING Wallet Top-Ups
        for exp_tp in await self.db.expire_overdue_topups():
            is_m = exp_tp["payment_method"] == SELCOM
            try:
                lang = await self.db.get_user_lang(exp_tp["user_id"])
                tp_txt = (
                    f"⌛ <b>Top-Up #{esc(exp_tp['topup_code'])} imeisha muda.</b>"
                    if lang == "sw"
                    else f"⌛ <b>Top-Up #{esc(exp_tp['topup_code'])} expired.</b>"
                )
                tp_kb = None
                if is_m and grace > 0:
                    from app.button_style import InlineKeyboardButton as _IB, InlineKeyboardMarkup as _IM
                    tp_txt += (
                        f"\n\n📩 <i>Umeshalipa? Bado unaweza kutuma SMS ya Selcom ndani ya dakika {grace}:</i>"
                        if lang == "sw"
                        else f"\n\n📩 <i>Already paid? You can still paste your Selcom SMS within {grace} min:</i>"
                    )
                    tp_kb = _IM([[_IB(text=t("btn_send_proof", lang), callback_data=f"wt:prf:{exp_tp['id']}")]])
                await bot.send_message(chat_id=exp_tp["chat_id"], text=tp_txt, parse_mode=ParseMode.HTML, reply_markup=tp_kb)
            except TelegramError:
                pass
            mid = exp_tp.get("payment_message_id")
            if mid:
                try:
                    await bot.edit_message_text(
                        chat_id=exp_tp["chat_id"],
                        message_id=int(mid),
                        text=f"⌛ <b>Top-Up #{esc(exp_tp['topup_code'])} expired.</b>",
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass

        # 1b. A TxID that never showed up on Binance and is now past the grace window
        for old in await self.db.get_abandoned_submitted_orders(grace):
            await self._problem(
                bot, old, "ABANDONED", "txid_abandoned",
                "The TxID never appeared in Binance deposit history within the grace window.",
            )

        # 2. Orders that can still be paid. CANCELLED orders are never polled again.
        pending = await self.db.get_pending_orders()
        late = await self.db.get_late_candidate_orders(grace)
        submitted = await self.db.get_orders_with_submitted_tx(grace)
        merged: dict[int, dict[str, Any]] = {}
        for o in pending + late + submitted:
            if o["payment_method"] in (SELCOM, "DALIPAY"):
                continue  # TZS local payment: never checked by the Binance API
            merged[o["id"]] = o
        candidates = sorted(merged.values(), key=lambda o: o["created_at"])

        open_topups = await self.db.get_open_binance_topups(grace)
        pay_topups = [tp for tp in open_topups if tp["payment_method"] == "BINANCE_PAY"]
        bep_topups = [tp for tp in open_topups if tp["payment_method"] == "BEP20" and tp.get("submitted_tx_id")]

        pay_orders = [o for o in candidates if o["payment_method"] == "BINANCE_PAY"]
        bep_orders = [o for o in candidates if o["payment_method"] == "BEP20" and o.get("submitted_tx_id")]
        all_active = pay_orders + bep_orders + pay_topups + bep_topups
        now_m = time.monotonic()
        do_unmatched_sweep = (
            getattr(self.settings, "has_binance", False)
            and (now_m - self._last_unmatched_sweep) >= 300
        )
        if not all_active and not do_unmatched_sweep:
            return {"matched_ids": matched_ids, "expired_count": len(expired_orders), "api_error": None}

        now_ms_cur = int(time.time() * 1000)
        six_h_ago = now_ms_cur - 6 * 3600 * 1000
        async def _resolve_wm(attr: str, db_key: str) -> int:
            cur_v = getattr(self, attr)
            if cur_v is not None:
                return max(six_h_ago, cur_v)
            raw_v = await self.db.get_setting(db_key, "") or await self.db.get_setting("last_unmatched_sweep_ms", "")
            try:
                saved_v = int(raw_v) if raw_v else self._boot_ts_ms
            except ValueError:
                saved_v = self._boot_ts_ms
            return max(six_h_ago, min(saved_v, self._boot_ts_ms))

        wm_pay = await _resolve_wm("_sweep_wm_pay_ms", "last_unmatched_sweep_pay_ms")
        wm_bep = await _resolve_wm("_sweep_wm_bep_ms", "last_unmatched_sweep_bep_ms")

        if do_unmatched_sweep:
            self._last_unmatched_sweep = now_m
        if all_active:
            active_min_ms = min(x["created_at"] for x in all_active) * 1000 - TIME_SKEW_BUFFER_MS
            oldest_created_ms = min(active_min_ms, wm_pay, wm_bep) if do_unmatched_sweep else active_min_ms
        else:
            oldest_created_ms = min(wm_pay, wm_bep)

        pay_txs: list[IncomingTx] = []
        chain_txs: list[IncomingTx] = []
        chain_ok = False

        enabled_methods = self.settings.enabled_payment_methods() if hasattr(self.settings, "enabled_payment_methods") else []
        fetch_pay = bool(pay_orders or pay_topups) or (do_unmatched_sweep and "BINANCE_PAY" in enabled_methods)
        fetch_bep = bool(bep_orders or bep_topups) or (do_unmatched_sweep and "BEP20" in enabled_methods)

        if fetch_pay:
            try:
                pay_txs = await asyncio.to_thread(self.binance.fetch_binance_pay_incoming_usdt, oldest_created_ms)
            except BinanceRateLimited as exc:
                logger.warning("Binance Pay: %s", exc)
                api_error = str(exc)
            except BinanceAPIError as exc:
                logger.error("Binance Pay API error: %s", exc)
                api_error = str(exc)
            except Exception as exc:
                logger.exception("Unexpected error fetching Binance Pay transactions: %s", type(exc).__name__)
                api_error = "unexpected error"

        if fetch_bep:
            try:
                chain_txs = await asyncio.to_thread(self.binance.fetch_onchain_usdt_deposits, oldest_created_ms)
                chain_ok = True
            except BinanceRateLimited as exc:
                logger.warning("Binance Deposits: %s", exc)
                api_error = str(exc)
            except BinanceAPIError as exc:
                logger.error("Binance Deposit API error: %s", exc)
                api_error = str(exc)
            except Exception as exc:
                logger.exception("Unexpected error fetching Binance deposits: %s", type(exc).__name__)
                api_error = "unexpected error"

        # Batch-load already-used tx_uids once per scan to avoid N*M DB calls
        _all_scan_uids = [tx.tx_uid for tx in pay_txs] + [tx.tx_uid for tx in chain_txs]
        used_tx_uids: set[str] = (
            await self.db.get_used_tx_uids(_all_scan_uids) if _all_scan_uids else set()
        )

        # 3a. Binance Pay (C1 hardened): match ONLY via Payment Note (order_code) OR pasted Pay Order/Tx ID.
        # Unverified sender-ID matching is disabled so no attacker can hijack another user's payment.
        pay_orders.sort(
            key=lambda o: (
                0 if o["status"] == "PENDING" else 1,
                -int(o["created_at"]) if o["status"] == "PENDING" else int(o["created_at"]),
            )
        )

        def _alnum_up(val: str) -> str:
            return "".join(ch for ch in (val or "").upper() if ch.isalnum())

        _code_rx = re.compile(r"(?:ES|TP)\d{6}[A-Z0-9]{4,}")
        order_codes_all = {_alnum_up(o["order_code"]) for o in pay_orders if len(_alnum_up(o["order_code"])) >= 8}

        # Pass 1: exact note matches (order_code inside payment note) ALWAYS win over pasted order_id.
        # Pass 2: by_order_id fallback refuses notes carrying another order/top-up code and never auto-credits under/overpay.
        for pass_mode in ("note", "order_id"):
            for order in pay_orders:
                if order["id"] in matched_ids:
                    continue
                exp_amt = Decimal(order["expected_amount"])
                order_min_ms = order["created_at"] * 1000 - TIME_SKEW_BUFFER_MS
                order_code_norm = _alnum_up(order["order_code"])
                sub_key = order.get("submitted_tx_id") or ""
                sub_id = sub_key[4:] if sub_key.startswith("pay:") else ""

                matching_txs: list[tuple[IncomingTx, bool, bool]] = []
                for tx in pay_txs:
                    if not tx.timestamp_ms or tx.timestamp_ms < order_min_ms:
                        continue
                    note_norm = _alnum_up(getattr(tx, "note", ""))
                    by_note = bool(order_code_norm and len(order_code_norm) >= 8 and order_code_norm in note_norm)
                    if pass_mode == "note":
                        if not by_note:
                            continue
                        by_order_id = False
                    else:
                        by_order_id = bool(sub_id) and (sub_id == tx.raw_tx_id or sub_id in tx.alt_ids)
                        if not by_order_id or by_note:
                            continue
                        # Refuse cross-order hijacking when note references any other order/top-up code
                        note_codes = set(_code_rx.findall(note_norm))
                        if any(nc != order_code_norm for nc in note_codes):
                            continue
                        if any(oc != order_code_norm and oc in note_norm for oc in order_codes_all):
                            continue
                    if tx.tx_uid in used_tx_uids:
                        if pass_mode == "order_id" and by_order_id:
                            await self._problem(
                                bot,
                                order,
                                "USED",
                                "txid_problem",
                                "This Binance Pay Order ID was already used to pay another order.",
                            )
                        continue
                    matching_txs.append((tx, by_note, by_order_id))

                # Prefer sufficient payments first (exact match before overpay), then oldest first
                matching_txs.sort(
                    key=lambda item: (
                        0 if item[0].amount >= exp_amt else 1,
                        0 if item[0].amount == exp_amt else 1,
                        item[0].timestamp_ms or 0,
                    )
                )
                for tx, by_note, by_order_id in matching_txs:
                    if tx.amount < exp_amt:
                        if by_note and await self._credit_underpayment_to_wallet(bot, order, tx, exp_amt):
                            used_tx_uids.add(tx.tx_uid)
                            break
                        await self._problem(
                            bot, order, f"UNDERPAID:{_money(tx.amount)}", "txid_underpaid",
                            f"Binance Pay received <b>{_money(tx.amount)}</b> USDT, expected <b>{esc(order['expected_amount'])}</b> USDT.",
                            received=_money(tx.amount),
                        )
                        break
                    if await self._complete_order(bot, order, tx, credit_overpay=by_note):
                        used_tx_uids.add(tx.tx_uid)
                        matched_ids.add(order["id"])
                        break

        # 3b. BEP20: the TxID the customer submitted must appear in deposit history and be fully valid
        if chain_ok:
            by_key = {tx.canonical_id: tx for tx in chain_txs if tx.canonical_id}
            for order in bep_orders:
                tx = by_key.get(order["submitted_tx_id"])
                if tx is None:
                    continue  # not visible yet: keep waiting, re-checked every scan
                exp_amt = Decimal(order["expected_amount"])
                order_min_ms = order["created_at"] * 1000 - BEP20_TIME_SKEW_BUFFER_MS

                if tx.status in BAD_DEPOSIT_STATUSES:
                    await self._problem(
                        bot, order, f"STATUS{tx.status}", "txid_problem",
                        f"Binance reports deposit status <b>{tx.status}</b> (not a normal successful deposit).",
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue
                if tx.status != 1:
                    continue  # 0 = pending, 6 = credited but locked -> still confirming
                if tx.transfer_type != 1 and not _same_address(self.settings.usdt_bep20_address, tx.address):
                    await self._problem(
                        bot, order, "WRONG_ADDR", "txid_wrong_address",
                        f"Deposit arrived at <code>{esc(tx.address)}</code>, not the configured address.",
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue
                if not tx.timestamp_ms or tx.timestamp_ms < order_min_ms:
                    await self._problem(
                        bot, order, "OLD_TX", "txid_old",
                        "The deposit is older than the order (possible reuse of an old transaction).",
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue
                if tx.transfer_type == 1:
                    tol_amt = Decimal("0.00")
                else:
                    try:
                        tol_amt = Decimal(str(getattr(self.settings, "bep20_fee_tolerance_usdt", "0.05")))
                        if not tol_amt.is_finite() or tol_amt < Decimal("0"):
                            tol_amt = Decimal("0.05")
                    except Exception:
                        tol_amt = Decimal("0.05")
                min_allowed = max(Decimal("0.01"), exp_amt - tol_amt)
                max_allowed = exp_amt + tol_amt
                if tx.amount < min_allowed:
                    await self._problem(
                        bot, order, f"UNDERPAID:{_money(tx.amount)}", "txid_underpaid",
                        f"Received <b>{_money(tx.amount)}</b> USDT, expected at least <b>{_money(min_allowed)}</b> USDT (order price: {esc(order['expected_amount'])} USDT).",
                        received=_money(tx.amount),
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue
                if tx.amount > max_allowed:
                    await self._problem(
                        bot, order, f"OVERPAID_MISMATCH:{_money(tx.amount)}", "txid_problem",
                        f"BEP20 amount mismatch (blocked anti-hijack): received <b>{_money(tx.amount)}</b> USDT, "
                        f"order expects <b>{esc(order['expected_amount'])}</b> USDT (max auto {_money(max_allowed)}). "
                        "TxID detached so legitimate payer is not blocked.",
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue
                if tx.tx_uid in used_tx_uids:
                    await self._problem(
                        bot, order, "USED", "txid_problem",
                        "This BEP20 TxID was already used to pay another order or wallet top-up.",
                    )
                    await self.db.clear_order_submitted_tx(order["id"])
                    continue

                if await self._complete_order(bot, order, tx):
                    used_tx_uids.add(tx.tx_uid)
                    matched_ids.add(order["id"])

        # 3c. Wallet Top-Ups — Binance Pay (Note topup_code OR pasted Order/Tx ID)
        if pay_topups and pay_txs:
            def _tp_alnum(val: str) -> str:
                return "".join(ch for ch in (val or "").upper() if ch.isalnum())

            for tp in pay_topups:
                tp_min_ms = tp["created_at"] * 1000 - TIME_SKEW_BUFFER_MS
                tp_code_norm = _tp_alnum(tp["topup_code"])
                sub_key = tp.get("submitted_tx_id") or ""
                sub_id = sub_key[4:] if sub_key.startswith("pay:") else ""
                for tx in pay_txs:
                    if not tx.timestamp_ms or tx.timestamp_ms < tp_min_ms:
                        continue
                    by_note = bool(tp_code_norm and len(tp_code_norm) >= 8 and tp_code_norm in _tp_alnum(getattr(tx, "note", "")))
                    by_oid = bool(sub_id) and (sub_id == tx.raw_tx_id or sub_id in tx.alt_ids)
                    if not (by_note or by_oid):
                        continue
                    if tx.tx_uid in used_tx_uids:
                        continue
                    if tx.amount < Decimal("0.01"):
                        continue
                    tres = await self.db.fulfill_topup_atomic(tp["id"], tx.tx_uid, tx.raw_tx_id, tx.amount)
                    if tres:
                        used_tx_uids.add(tx.tx_uid)
                        await self._notify_topup_completed(bot, tres)
                        break

        # 3d. Wallet Top-Ups — BEP20 (Submitted TxID + tolerance match)
        if chain_ok and bep_topups:
            async def _tp_notify_problem(tp_row: dict[str, Any], flag_s: str, key_s: str, **fmt_kw: Any) -> None:
                if (tp_row.get("submit_flag") or "") == flag_s:
                    return
                await self.db.set_topup_submit_flag(tp_row["id"], flag_s)
                tp_row["submit_flag"] = flag_s
                u_lg = await self.db.get_user_lang(tp_row["user_id"])
                try:
                    await bot.send_message(
                        chat_id=tp_row["chat_id"],
                        text=t(
                            key_s,
                            u_lg,
                            order_code=esc(tp_row["topup_code"]),
                            amount=esc(tp_row["expected_amount"]),
                            support=esc(self.settings.support_contact),
                            **fmt_kw,
                        ),
                        parse_mode=ParseMode.HTML,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except TelegramError:
                    pass

            by_key_tp = {tx.canonical_id: tx for tx in chain_txs if tx.canonical_id}
            for tp in bep_topups:
                tx = by_key_tp.get(tp["submitted_tx_id"])
                if tx is None or tx.status != 1:
                    continue
                tp_min_ms = tp["created_at"] * 1000 - BEP20_TIME_SKEW_BUFFER_MS
                if tx.transfer_type != 1 and not _same_address(self.settings.usdt_bep20_address, tx.address):
                    await _tp_notify_problem(tp, "WRONG_ADDR", "txid_wrong_address")
                    await self.db.clear_topup_submitted_tx(tp["id"])
                    continue
                if not tx.timestamp_ms or tx.timestamp_ms < tp_min_ms:
                    await _tp_notify_problem(tp, "OLD_TX", "txid_old")
                    await self.db.clear_topup_submitted_tx(tp["id"])
                    continue
                if tx.transfer_type == 1:
                    tol_tp = Decimal("0.00")
                else:
                    try:
                        tol_tp = Decimal(str(getattr(self.settings, "bep20_fee_tolerance_usdt", "0.05")))
                        if not tol_tp.is_finite() or tol_tp < Decimal("0"):
                            tol_tp = Decimal("0.05")
                    except Exception:
                        tol_tp = Decimal("0.05")
                exp_amt = Decimal(tp["expected_amount"])
                min_tp = max(Decimal("0.01"), exp_amt - tol_tp)
                max_tp = exp_amt + tol_tp
                if tx.amount < min_tp or tx.amount > max_tp:
                    await self.db.clear_topup_submitted_tx(tp["id"])
                    if tx.amount < min_tp:
                        await _tp_notify_problem(tp, f"UNDERPAID:{_money(tx.amount)}", "txid_underpaid", received=_money(tx.amount))
                    else:
                        if (tp.get("submit_flag") or "") != f"OVERPAID:{_money(tx.amount)}":
                            await _tp_notify_problem(tp, f"OVERPAID:{_money(tx.amount)}", "txid_problem")
                            await self._alert_admins(
                                bot,
                                f"⚠️ <b>BEP20 Top-Up Amount Mismatch (Manual Review)</b>\n"
                                f"Top-Up: <code>#{esc(tp['topup_code'])}</code> | User: <code>{tp['user_id']}</code>\n"
                                f"Received: <b>{_money(tx.amount)} USDT</b> (requested {esc(tp['amount_usdt'])} USDT).\n"
                                "<i>Not auto-credited to prevent hijacking/excess loss; TxID detached.</i>",
                            )
                    continue
                if tx.tx_uid in used_tx_uids:
                    await _tp_notify_problem(tp, "USED", "txid_problem")
                    await self.db.clear_topup_submitted_tx(tp["id"])
                    continue
                credit_amt = tx.amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                tres = await self.db.fulfill_topup_atomic(
                    tp["id"], tx.tx_uid, tx.raw_tx_id, credit_amt
                )
                if tres:
                    used_tx_uids.add(tx.tx_uid)
                    await self._notify_topup_completed(bot, tres)

        # M3: Auto-recover Binance Pay payments whose note references a CANCELLED/superseded order -> Buyer Wallet
        if pay_txs and hasattr(self.db, "credit_wallet_from_cancelled_order_tx"):
            for tx in pay_txs:
                if tx.tx_uid in used_tx_uids or not getattr(tx, "note", "").strip():
                    continue
                if tx.amount < Decimal("0.01"):
                    continue
                rec = await self.db.credit_wallet_from_cancelled_order_tx(
                    tx_uid=tx.tx_uid,
                    raw_tx_id=tx.raw_tx_id,
                    payment_method="BINANCE_PAY",
                    received_usdt=tx.amount,
                    note=tx.note,
                    grace_minutes=grace,
                )
                if rec:
                    used_tx_uids.add(tx.tx_uid)
                    ord_c = rec["order"]
                    lang_c = await self.db.get_user_lang(ord_c["user_id"])
                    u_txt = (
                        f"👛 <b>Malipo Yako Yamehifadhiwa Kwenye Wallet!</b>\n\n"
                        f"<blockquote>Oda <code>#{esc(ord_c['order_code'])}</code> ilishafutwa, hivyo tumeweka "
                        f"<b>+{rec['credited_usdt']:.2f} USDT</b> moja kwa moja kwenye Wallet yako.\n"
                        f"💰 <b>Salio Jipya:</b> <b>{rec['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
                        "Unaweza kununua bidhaa mara moja ukitumia Wallet yako!"
                        if lang_c == "sw"
                        else f"👛 <b>Payment Auto-Credited to Your Wallet!</b>\n\n"
                        f"<blockquote>Order <code>#{esc(ord_c['order_code'])}</code> was already cancelled, so we credited "
                        f"<b>+{rec['credited_usdt']:.2f} USDT</b> straight to your Wallet.\n"
                        f"💰 <b>New Balance:</b> <b>{rec['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
                        "You can use your Wallet balance to buy any package right away!"
                    )
                    try:
                        await bot.send_message(chat_id=ord_c["chat_id"], text=u_txt, parse_mode=ParseMode.HTML)
                    except TelegramError:
                        pass
                    await self._alert_admins(
                        bot,
                        f"👛 <b>Cancelled Order Payment Auto-Recovered to Wallet</b>\n"
                        f"Order: <code>#{esc(ord_c['order_code'])}</code> | User: <code>{ord_c['user_id']}</code>\n"
                        f"Credited: <b>+{rec['credited_usdt']:.2f} USDT</b> (New wallet: <b>{rec['new_balance_usdt']:.2f} USDT</b>)",
                    )

        await self._record_api_health(bot, had_calls=(fetch_pay or fetch_bep), api_error=api_error)

        # H5/M2: Detect & alert admins once for confirmed unmatched incoming deposits (separate per-method watermarks)
        try:
            unmatched_pool = [tx for tx in pay_txs if tx.timestamp_ms >= wm_pay]
            if chain_ok:
                unmatched_pool.extend(tx for tx in chain_txs if tx.status == 1 and tx.timestamp_ms >= wm_bep)
            await self._report_unmatched_txs(bot, unmatched_pool)
            new_wm = int(time.time() * 1000) - 10 * 60 * 1000
            if fetch_pay and api_error is None and oldest_created_ms <= wm_pay:
                self._sweep_wm_pay_ms = new_wm
                await self.db.set_setting("last_unmatched_sweep_pay_ms", str(new_wm))
            if fetch_bep and chain_ok and oldest_created_ms <= wm_bep:
                self._sweep_wm_bep_ms = new_wm
                await self.db.set_setting("last_unmatched_sweep_bep_ms", str(new_wm))
        except Exception:
            logger.exception("Unmatched deposits check failed")

        return {"matched_ids": matched_ids, "expired_count": len(expired_orders), "api_error": api_error}


    async def _notify_topup_completed(self, bot: Bot, tres: dict[str, Any]) -> None:
        from app.keyboards import wallet_kb
        tp = tres["topup"]
        lang = await self.db.get_user_lang(tp["user_id"])
        txt = (
            f"✅ <b>Wallet Imeongezwa Salio!</b>\n\n"
            f"<blockquote>🧾 <b>Ref:</b> #{esc(tp['topup_code'])}\n"
            f"💵 <b>Kiasi:</b> <b>+{tres['credited_usdt']:.2f} USDT</b> ({esc(tp['payment_method'])})\n"
            f"💰 <b>Salio Jipya la Wallet:</b> <b>{tres['new_balance_usdt']:.2f} USDT</b></blockquote>"
            if lang == "sw"
            else f"✅ <b>Wallet Top-Up Confirmed!</b>\n\n"
            f"<blockquote>🧾 <b>Ref:</b> #{esc(tp['topup_code'])}\n"
            f"💵 <b>Added:</b> <b>+{tres['credited_usdt']:.2f} USDT</b> ({esc(tp['payment_method'])})\n"
            f"💰 <b>New Wallet Balance:</b> <b>{tres['new_balance_usdt']:.2f} USDT</b></blockquote>"
        )
        try:
            await bot.send_message(chat_id=tp["chat_id"], text=txt, parse_mode=ParseMode.HTML, reply_markup=wallet_kb(lang))
        except TelegramError:
            pass
        mid = tp.get("payment_message_id")
        if mid:
            try:
                await bot.edit_message_text(
                    chat_id=tp["chat_id"],
                    message_id=int(mid),
                    text=f"✅ <b>Top-Up #{esc(tp['topup_code'])} — paid (+{tres['credited_usdt']:.2f} USDT).</b>",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
        await self._alert_admins(
            bot,
            f"👛 <b>New Automated Wallet Top-Up!</b>\n\n"
            "<blockquote>"
            f"🧾 <b>Ref:</b> #{esc(tp['topup_code'])}\n"
            f"👤 <b>User:</b> <code>{tp['user_id']}</code>\n"
            f"💵 <b>Credited:</b> <b>+{tres['credited_usdt']:.2f} USDT</b> ({esc(tp['payment_method'])})\n"
            f"💰 <b>New Balance:</b> <b>{tres['new_balance_usdt']:.2f} USDT</b>"
            "</blockquote>",
        )


async def payment_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Background job executed every CHECK_INTERVAL_SECONDS."""
    verifier: PaymentVerifier = context.application.bot_data["verifier"]
    try:
        await verifier.process_pending_orders(context.bot)
    except Exception:
        logger.exception("Unhandled exception in payment_check_job")
