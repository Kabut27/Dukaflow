"""Visual 7/14/30-Day Sales & Profit PNG Chart rendered off-loop with Pillow (zero extra deps)."""
from __future__ import annotations

import asyncio
import io
import logging
import os
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PIL import Image, ImageDraw, ImageFont
from telegram import InputMediaPhoto, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
from app.config import Settings
from app.database import Database
from app.locales import esc
from app.selcom import fmt_tzs

logger = logging.getLogger(__name__)

_FONT_REGULAR_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_FONT_BOLD_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _load_font(size: int, bold: bool = False):
    paths = _FONT_BOLD_PATHS if bold else _FONT_REGULAR_PATHS
    for fp in paths:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _nice_ceiling(max_val: float) -> float:
    if max_val <= 0:
        return 10.0
    for step in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2500, 5000, 10000):
        top = step * 4
        if top >= max_val * 1.12:
            return float(top)
    return float(int(max_val * 1.2) + 1)


def render_sales_chart_png(
    report: dict[str, Any],
    store_name: str,
    tz_name: str = "UTC",
) -> bytes:
    """Render a crisp 960x540 dark-theme Revenue & Profit bar chart PNG (CPU-bound; call via asyncio.to_thread)."""
    W, H = 960, 540
    BG = (15, 23, 42)          # #0F172A
    CARD = (30, 41, 59)        # #1E293B
    BORDER = (51, 65, 85)      # #334155
    GRID = (45, 58, 78)
    TXT = (241, 245, 249)      # #F1F5F9
    MUTED = (148, 163, 184)    # #94A3B8
    SKY = (56, 189, 248)       # #38BDF8 Revenue
    EMERALD = (52, 211, 153)   # #34D399 Net Profit
    VIOLET = (167, 139, 250)   # #A78BFA Orders
    AMBER = (251, 191, 36)     # #FBBF24 Selcom TZS

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(22, bold=True)
    f_sub = _load_font(13, bold=False)
    f_kpi_lbl = _load_font(12, bold=True)
    f_kpi_val = _load_font(22, bold=True)
    f_axis = _load_font(12, bold=False)
    f_val = _load_font(11, bold=True)

    days = int(report.get("days") or 7)
    series = list(report.get("series") or [])

    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")

    safe_store = "".join(ch for ch in (store_name or "DukaBot") if 32 <= ord(ch) < 127).strip() or "DukaBot"
    draw.text((28, 20), f"{safe_store}  |  {days}-Day Sales & Profit", fill=TXT, font=f_title)
    ts_box = draw.textbbox((0, 0), now_str, font=f_sub)
    draw.text((W - 28 - (ts_box[2] - ts_box[0]), 26), now_str, fill=MUTED, font=f_sub)

    # KPI Strip (4 cards)
    kpis = [
        ("REVENUE (USDT)", f"${float(report['total_rev_usdt']):,.2f}", SKY),
        ("NET PROFIT", f"${float(report['total_profit_usdt']):,.2f}", EMERALD),
        ("PAID ORDERS", f"{int(report['total_orders']):,}", VIOLET),
        ("TZS CASH-IN", f"{int(report['total_tzs']):,}", AMBER),
    ]
    card_w = (W - 56 - 3 * 14) // 4
    card_y0, card_y1 = 62, 134
    for idx, (lbl, val, col) in enumerate(kpis):
        x0 = 28 + idx * (card_w + 14)
        x1 = x0 + card_w
        draw.rounded_rectangle([x0, card_y0, x1, card_y1], radius=12, fill=CARD, outline=BORDER, width=1)
        draw.rounded_rectangle([x0, card_y0 + 10, x0 + 4, card_y1 - 10], radius=2, fill=col)
        draw.text((x0 + 16, card_y0 + 12), lbl, fill=MUTED, font=f_kpi_lbl)
        draw.text((x0 + 16, card_y0 + 34), val, fill=col, font=f_kpi_val)

    # Chart panel
    px0, py0, px1, py1 = 28, 152, W - 28, H - 22
    draw.rounded_rectangle([px0, py0, px1, py1], radius=14, fill=CARD, outline=BORDER, width=1)

    # Legend (top-right inside panel)
    leg_y = py0 + 16
    draw.rounded_rectangle([px1 - 280, leg_y + 2, px1 - 266, leg_y + 14], radius=3, fill=SKY)
    draw.text((px1 - 260, leg_y), "Revenue", fill=TXT, font=f_sub)
    draw.rounded_rectangle([px1 - 170, leg_y + 2, px1 - 156, leg_y + 14], radius=3, fill=EMERALD)
    draw.text((px1 - 150, leg_y), "Net Profit", fill=TXT, font=f_sub)
    draw.text((px0 + 18, leg_y), "Daily Performance (USDT)", fill=MUTED, font=f_kpi_lbl)

    # Plot bounds
    gx0, gy0, gx1, gy1 = px0 + 68, py0 + 50, px1 - 24, py1 - 44
    gh = gy1 - gy0
    gw = gx1 - gx0

    max_v = max(
        (max(float(d["rev_usdt"]), max(0.0, float(d["profit_usdt"]))) for d in series),
        default=0.0,
    )
    ceil_v = _nice_ceiling(max_v)

    # Grid lines & Y ticks (4 intervals)
    for step in range(5):
        frac = step / 4.0
        yy = int(gy1 - frac * gh)
        draw.line([(gx0, yy), (gx1, yy)], fill=GRID, width=1)
        tick_val = ceil_v * frac
        tick_s = f"${tick_val:,.0f}" if ceil_v >= 20 else f"${tick_val:.1f}"
        tb = draw.textbbox((0, 0), tick_s, font=f_axis)
        draw.text((gx0 - 10 - (tb[2] - tb[0]), yy - 7), tick_s, fill=MUTED, font=f_axis)

    if max_v <= 0:
        msg = "No paid sales recorded in this period yet"
        mb = draw.textbbox((0, 0), msg, font=f_sub)
        draw.text((gx0 + (gw - (mb[2] - mb[0])) // 2, gy0 + gh // 2 - 8), msg, fill=MUTED, font=f_sub)

    n = max(1, len(series))
    slot_w = gw / n
    gap = max(2, int(slot_w * 0.08))
    bar_w = max(4, min(28, int((slot_w * 0.66 - gap) / 2)))
    label_step = 1 if n <= 10 else (2 if n <= 16 else 4)

    for idx, d in enumerate(series):
        cx = gx0 + (idx + 0.5) * slot_w
        rev_v = max(0.0, float(d["rev_usdt"]))
        prof_v = max(0.0, float(d["profit_usdt"]))

        rev_h = int((rev_v / ceil_v) * gh) if rev_v > 0 else 0
        prof_h = int((prof_v / ceil_v) * gh) if prof_v > 0 else 0
        if rev_v > 0 and rev_h < 3:
            rev_h = 3
        if prof_v > 0 and prof_h < 3:
            prof_h = 3

        bx1_l = int(cx - gap / 2 - bar_w)
        bx1_r = bx1_l + bar_w
        bx2_l = int(cx + gap / 2)
        bx2_r = bx2_l + bar_w

        if rev_h > 0:
            draw.rounded_rectangle([bx1_l, gy1 - rev_h, bx1_r, gy1], radius=min(4, bar_w // 2), fill=SKY)
            if n <= 10:
                vs = f"${rev_v:.0f}" if rev_v >= 10 else f"${rev_v:.1f}"
                vb = draw.textbbox((0, 0), vs, font=f_val)
                draw.text((bx1_l + (bar_w - (vb[2] - vb[0])) // 2, max(gy0 - 14, gy1 - rev_h - 15)), vs, fill=SKY, font=f_val)

        if prof_h > 0:
            draw.rounded_rectangle([bx2_l, gy1 - prof_h, bx2_r, gy1], radius=min(4, bar_w // 2), fill=EMERALD)

        if idx % label_step == 0 or idx == n - 1:
            lbl = str(d.get("label") or "")
            lb = draw.textbbox((0, 0), lbl, font=f_axis)
            draw.text((int(cx - (lb[2] - lb[0]) / 2), gy1 + 10), lbl, fill=MUTED, font=f_axis)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _chart_kb(active_days: int) -> InlineKeyboardMarkup:
    def _lbl(d: int) -> str:
        return f"• {d}d •" if d == active_days else f"{d}d"

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(text=_lbl(7), callback_data="ch:7"),
            InlineKeyboardButton(text=_lbl(14), callback_data="ch:14"),
            InlineKeyboardButton(text=_lbl(30), callback_data="ch:30"),
            InlineKeyboardButton(text="🔄", callback_data=f"ch:{active_days}"),
        ],
        [
            InlineKeyboardButton(text="🧹 Clear Sales", callback_data="a:sclr:menu"),
            InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="ch:home"),
        ],
    ])


def _chart_caption(report: dict[str, Any], settings: Settings) -> str:
    days = int(report["days"])
    rev = report["total_rev_usdt"]
    prof = report["total_profit_usdt"]
    cost = report["total_cost_usdt"]
    ords = int(report["total_orders"])
    tzs = int(report["total_tzs"])
    margin = int(round((float(prof) / float(rev)) * 100)) if float(rev) > 0 else 0
    return (
        f"📊 <b>{esc(settings.store_name)} — {days}-Day Visual Report</b>\n\n"
        "<blockquote>"
        f"💰 <b>Revenue:</b> <b>${rev:.2f} USDT</b> ({ords} orders)\n"
        f"📈 <b>Net Profit:</b> <b>${prof:.2f} USDT</b> ({margin}% margin · COGS ${cost:.2f})\n"
        f"🇹🇿 <b>Mobile Money (TZS):</b> <b>{fmt_tzs(tzs)} TZS</b>"
        "</blockquote>\n"
        "<i>Vendor sales count platform commission only.</i>"
    )


async def build_chart_payload(
    db: Database, settings: Settings, days: int = 7
) -> tuple[bytes, str, InlineKeyboardMarkup]:
    n_days = days if days in (7, 14, 30) else 7
    report = await db.get_daily_sales_series(
        days=n_days,
        default_tzs_rate=settings.usdt_to_tzs_rate,
        tz_name=settings.display_timezone,
    )
    png_bytes = await asyncio.to_thread(
        render_sales_chart_png, report, settings.store_name, settings.display_timezone
    )
    return png_bytes, _chart_caption(report, settings), _chart_kb(n_days)


async def send_sales_chart_photo(
    bot, db: Database, settings: Settings, chat_id: int, days: int = 7
) -> None:
    png_bytes, cap, kb = await build_chart_payload(db, settings, days=days)
    buf = io.BytesIO(png_bytes)
    buf.name = f"sales_chart_{days}d.png"
    await bot.send_photo(
        chat_id=int(chat_id),
        photo=buf,
        caption=cap,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def chart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chart [7|14|30] — Owner-only visual Revenue & Profit PNG chart."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return

    days = 7
    if context.args and context.args[0].isdigit():
        val = int(context.args[0])
        if val in (7, 14, 30):
            days = val
    await send_sales_chart_photo(context.bot, db, settings, chat.id, days=days)


async def chart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Switch 7d / 14d / 30d visual chart in-place (or send photo when clicked from a text menu)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) > 1 and parts[1] == "home":
        await query.answer()
        from app.handlers.admin import admin_cmd
        await admin_cmd(update, context)
        if query.message:
            try:
                await query.message.delete()
            except TelegramError:
                pass
        return
    try:
        days = int(parts[1]) if len(parts) > 1 else 7
    except ValueError:
        days = 7
    if days not in (7, 14, 30):
        days = 7

    from app.guards import on_cooldown
    if on_cooldown(context, "sales_chart", 3):
        await query.answer("⏳ Subiri sekunde chache...", show_alert=False)
        return
    await query.answer(f"📊 {days}d chart...")
    png_bytes, cap, kb = await build_chart_payload(db, settings, days=days)
    buf = io.BytesIO(png_bytes)
    buf.name = f"sales_chart_{days}d.png"

    has_photo = bool(query.message and getattr(query.message, "photo", None))
    if has_photo:
        try:
            await query.edit_message_media(
                media=InputMediaPhoto(media=buf, caption=cap, parse_mode=ParseMode.HTML),
                reply_markup=kb,
            )
            return
        except BadRequest as exc:
            if "Message is not modified" in str(exc):
                return
        except TelegramError as exc:
            logger.debug("edit_message_media fallback: %s", exc)

    buf.seek(0)
    await context.bot.send_photo(
        chat_id=user.id,
        photo=buf,
        caption=cap,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )
