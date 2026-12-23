"""Background maintenance for welcome gifts: 24h auto-reclaim, low-stock alerts, and 12h upsell follow-up."""
from __future__ import annotations

import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.locales import esc
from app.verifier import PaymentVerifier

logger = logging.getLogger(__name__)


async def welcome_maintenance_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every 5 minutes:
    1. Reclaim unclaimed welcome gift codes older than 24h (and rotate their redeem code).
    2. Alert admins when welcome gift stock or active product stock drops to <= threshold.
    3. Send a single 12h free-to-paid follow-up to users who redeemed a gift but haven't bought yet.
    """
    bd = context.application.bot_data
    db: Database | None = bd.get("db")
    settings: Settings | None = bd.get("settings")
    verifier: PaymentVerifier | None = bd.get("verifier")
    if not db or not settings or not verifier:
        return

    bot = context.bot

    # 1) 24h Auto-Reclaim of unclaimed welcome gifts
    try:
        reclaimed = await db.reclaim_expired_welcome_gifts(max_age_seconds=86400)
        if reclaimed > 0:
            logger.info("Welcome gift auto-reclaim: returned %d expired unclaimed code(s) to stock", reclaimed)
    except Exception as exc:
        logger.warning("welcome_maintenance reclaim failed: %s", exc)

    # 2) Low-Stock Alerts (gift stock + active paid products)
    try:
        threshold = max(1, int(getattr(settings, "low_stock_threshold", 5) or 5))
        alerts = await db.get_low_stock_alerts(threshold=threshold)
        for al in alerts:
            if al["kind"] == "gift":
                msg = (
                    "⚠️ <b>LOW WELCOME GIFT STOCK</b>\n\n"
                    "<blockquote>"
                    f"🎁 <b>Source:</b> {esc(al['name'])}\n"
                    f"🎟️ <b>Ready Gift Codes Left:</b> <b>{al['count']}</b> (threshold ≤ {al['threshold']})\n"
                    "Top up stock or pause New-User Auto Redeem in /admin."
                    "</blockquote>"
                )
            else:
                msg = (
                    "⚠️ <b>LOW PRODUCT STOCK</b>\n\n"
                    "<blockquote>"
                    f"📦 <b>Product:</b> {esc(al['name'])}\n"
                    f"🎟️ <b>Sellable Stock Left:</b> <b>{al['count']}</b> (threshold ≤ {al['threshold']})"
                    "</blockquote>"
                )
            await verifier.alert_admins(bot, msg)
    except Exception as exc:
        logger.warning("welcome_maintenance low-stock check failed: %s", exc)

    # 3) 12h Free-to-Paid Follow-up (1-time per user)
    try:
        fu_on = (await db.get_setting("welcome_followup_enabled", "1")).strip().lower() in ("1", "true", "on", "yes")
        if not fu_on:
            return
        candidates = await db.get_welcome_followup_candidates(
            min_age_seconds=12 * 3600,
            max_age_seconds=72 * 3600,
            limit=20,
        )
        for u in candidates:
            uid = int(u["user_id"])
            if not await db.mark_welcome_followup_sent(uid):
                continue
            lang = u.get("lang") or "en"
            if lang == "sw":
                txt = (
                    "👋 <b>Habari! Zawadi yako ya karibu ilifanyaje kazi?</b>\n\n"
                    "<blockquote>Ukiwa tayari kwa muda mrefu zaidi au kasi kubwa bila kikomo, "
                    "vifurushi vyetu kamili vipo tayari muda huu kwa utoaji wa papo hapo ⚡</blockquote>\n\n"
                    "Bonyeza kitufe hapa chini kuona bei na vifurushi vyote 👇"
                )
                btn_txt = "🛍️ Tazama Vifurushi"
            else:
                txt = (
                    "👋 <b>Hey! How did your welcome gift work for you?</b>\n\n"
                    "<blockquote>Ready for a full plan with longer validity and instant delivery? "
                    "Our full eSIM &amp; bundle plans are ready right now ⚡</blockquote>\n\n"
                    "Tap below to browse all available plans 👇"
                )
                btn_txt = "🛍️ Browse Plans"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(text=btn_txt, callback_data="m:shop")]])
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=txt,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except Forbidden:
                await db.mark_user_blocked(uid, True)
            except TelegramError as exc:
                logger.debug("welcome followup skipped for %s: %s", uid, exc)
            await asyncio.sleep(0.1)
    except Exception as exc:
        logger.warning("welcome_maintenance followup failed: %s", exc)
