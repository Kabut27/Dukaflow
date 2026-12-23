"""Daily Executive Digest for Store Owners (sent nightly + on-demand via /digest)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.locales import esc
from app.selcom import fmt_tzs

logger = logging.getLogger(__name__)


async def build_digest_text(db: Database, settings: Settings, verifier) -> str:
    rep = await db.get_sales_report()
    unread_sup = await db.count_unread_support_threads()
    stuck = await db.get_stuck_delivery_orders()
    locked = (await db.get_setting("locked", "0")) == "1"
    last_bkp = await db.get_setting("last_auto_backup", "") or "Haijafanyika bado"
    recon = await db.get_ledger_integrity() if hasattr(db, "get_ledger_integrity") else {"ok": True, "issues": 0, "unmatched_deposits": 0}
    prof_line = ""
    if hasattr(db, "get_profit_report"):
        pr = await db.get_profit_report(default_tzs_rate=settings.usdt_to_tzs_rate)
        if pr["all"]["costed_orders"] > 0 or pr["inventory_cost_usdt"] > 0:
            t_p, m_p = pr["today"], pr["month"]
            prof_line = (
                f"\n• Faida Halisi (Leo/Mwezi): <b>${t_p['profit_usdt']:.2f}</b> ({t_p['margin_pct']}%) | "
                f"<b>${m_p['profit_usdt']:.2f}</b> ({m_p['margin_pct']}%)"
                f"\n• Mtaji wa Stoo Iliyopo: <b>${pr['inventory_cost_usdt']:.2f} USDT</b>"
            )
    if recon["ok"]:
        recon_line = f"🟢 Sawa (0 kasoro · Unmatched: {recon.get('unmatched_deposits', 0)})"
    else:
        recon_line = (
            f"🔴 <b>Kasoro {recon['issues']}</b> "
            f"(NegW:{recon.get('neg_wallets', 0)} NoStk:{recon.get('paid_missing_stock', 0)} "
            f"Orph:{recon.get('orphan_sold_stock', 0)} SMS:{recon.get('stuck_sms', 0)})"
        )

    products = await db.list_products(include_inactive=False)
    low_items = [
        p for p in products
        if int(p.get("stock_count") or 0) < settings.low_stock_threshold
        and not p.get("vendor_id")
        and (p.get("product_type") or "ESIM").upper() not in ("MANUAL", "XUI")
    ]
    if low_items:
        low_lines = "\n".join(
            f"• {esc(p['name_en'])}: <b>{p['stock_count']}</b>"
            for p in low_items[:8]
        )
        if len(low_items) > 8:
            low_lines += f"\n• <i>… na zingine {len(low_items) - 8}</i>"
    else:
        low_lines = "• Zote zipo juu ya kiwango cha chini ✅"

    b_stat = verifier.get_binance_status() if verifier else {}
    if not settings.has_binance:
        api_line = "⚪ Haijawashwa"
    elif b_stat.get("fail_streak", 0) > 0:
        api_line = f"🔴 Ina hitilafu ({b_stat['fail_streak']}x): <code>{esc(str(b_stat.get('last_error') or '')[:80])}</code>"
    else:
        api_line = "🟢 Sawa"

    try:
        tz = ZoneInfo(settings.display_timezone)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")

    forecast_block = ""
    if hasattr(db, "get_restock_forecast"):
        fc_items = await db.get_restock_forecast(days_window=7, warn_days=3.0, limit=6)
        if fc_items:
            fc_lines = "\n".join(
                f"• <b>{esc(f['name_en'])}</b>: {f['stock']} imebaki (~<b>{f['days_left']} siku</b> · {f['daily_rate']}/siku)"
                for f in fc_items
            )
            forecast_block = f"\n\n🔮 <b>Utabiri wa Kuisha Stock (7d Velocity):</b>\n<blockquote>{fc_lines}</blockquote>"

    return (
        f"📋 <b>Muhtasari wa Duka — {esc(settings.store_name)}</b>\n"
        f"<i>{esc(now_str)}</i>\n\n"
        "💵 <b>Mauzo ya Leo:</b>\n"
        "<blockquote>"
        f"• USDT: <b>{rep['today_count']}</b> oda — <b>{rep['today_usdt']:.2f} USDT</b>\n"
        f"• Mobile Money (TZS): <b>{rep['tzs_today_count']}</b> oda — <b>{fmt_tzs(rep['tzs_today'])} TZS</b>\n"
        f"• Redeem: <b>{rep['redeem_today']}</b> leo (jumla {rep['redeem_count']})\n"
        f"• Mwezi Huu: <b>{rep['month_usdt']:.2f} USDT</b> | <b>{fmt_tzs(rep['tzs_month'])} TZS</b>"
        + (
            f"\n• Kamisheni ya Vendors ({rep['vendor_sales_count']}): <b>${rep['vendor_commission_usdt']:.2f} USDT</b> "
            f"(GMV ${rep['vendor_gmv_usdt']:.2f} / {fmt_tzs(rep['vendor_gmv_tzs'])} TZS)"
            if rep.get("vendor_sales_count")
            else ""
        )
        + f"{prof_line}"
        "</blockquote>\n\n"
        "🚦 <b>Foleni &amp; Huduma:</b>\n"
        "<blockquote>"
        f"• 🕵️ Selcom Zinasubiri Idhini: <b>{rep['awaiting_count']}</b>\n"
        f"• 🚨 Zilizolipwa Bila Stock: <b>{rep['no_stock_count']}</b>\n"
        f"• ⚠️ Delivery Zilizokwama: <b>{len(stuck)}</b>\n"
        f"• ⏳ Oda za Pending: <b>{rep['pending_count']}</b>\n"
        f"• 💬 Support Ambazo Hazijasomwa: <b>{unread_sup}</b>"
        "</blockquote>\n\n"
        f"📉 <b>Stock Ndogo (&lt; {settings.low_stock_threshold}):</b>\n"
        f"<blockquote>{low_lines}</blockquote>"
        f"{forecast_block}\n\n"
        "⚙️ <b>Afya ya Mfumo:</b>\n"
        "<blockquote>"
        f"• Duka: <b>{'🔒 LIMEFUNGWA' if locked else '🔓 WAZI'}</b>\n"
        f"• Binance API: {api_line}\n"
        f"• Ukaguzi wa Hesabu: {recon_line}\n"
        f"• Stock Yote Inayouzwa: <b>{rep['avail_stock_total']}</b> (🔒 Reserved: {rep['reserved_total']})\n"
        f"• Watumiaji Wote: <b>{rep['users_total']}</b>\n"
        f"• Backup ya Mwisho: <code>{esc(last_bkp)}</code>"
        "</blockquote>"
    )


async def daily_digest_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    verifier = bd.get("verifier")
    if (await db.get_setting("daily_digest", "1")) != "1":
        return
    try:
        import io as _io
        from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
        from app.sales_chart import build_chart_payload

        text = await build_digest_text(db, settings, verifier)
        dg_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="📈 Visual Chart (7d / 30d)", callback_data="ch:7")]])
        chart_pack = None
        try:
            chart_pack = await build_chart_payload(db, settings, days=7)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Daily digest chart render skipped: %s", exc)

        for admin_id in settings.admin_ids:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=dg_kb,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                if chart_pack and hasattr(context.bot, "send_photo"):
                    png_b, cap_b, kb_b = chart_pack
                    buf_b = _io.BytesIO(png_b)
                    buf_b.name = "daily_sales_7d.png"
                    await context.bot.send_photo(
                        chat_id=admin_id,
                        photo=buf_b,
                        caption=cap_b,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb_b,
                    )
            except TelegramError as exc:
                logger.warning("Daily digest could not be sent to %s: %s", admin_id, exc)
    except Exception:  # noqa: BLE001
        logger.exception("Daily digest job failed")


async def digest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest — Owner-only instant executive summary."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    verifier = bd.get("verifier")
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup

    text = await build_digest_text(db, settings, verifier)
    dg_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="📈 Visual Chart (7d / 30d)", callback_data="ch:7")]])
    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=dg_kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
