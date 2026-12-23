from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import shutil
import time
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.binance_api import BinanceClient
from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.locales import esc
from app.selcom import SELCOM, TZS_METHODS
from app.timefmt import fmt_full

logger = logging.getLogger(__name__)
BOT_STARTED_AT = time.time()


def _fmt_bytes(num: int | float) -> str:
    val = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} GB"


def _fmt_uptime(seconds: float) -> str:
    s = max(0, int(seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def _read_ram_stats() -> tuple[str, str]:
    """Read bot process RSS and host/container memory directly from /proc (no psutil needed)."""
    proc_rss = "N/A"
    sys_mem = "N/A"
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    proc_rss = _fmt_bytes(kb * 1024)
                    break
    except Exception:
        pass
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    info[parts[0]] = int(parts[1]) * 1024
        if "MemTotal:" in info and "MemAvailable:" in info:
            used = max(0, info["MemTotal:"] - info["MemAvailable:"])
            pct = (used / info["MemTotal:"] * 100.0) if info["MemTotal:"] else 0.0
            sys_mem = f"{_fmt_bytes(used)} / {_fmt_bytes(info['MemTotal:'])} ({pct:.0f}%)"
    except Exception:
        pass
    return proc_rss, sys_mem


def _db_files_size(db_path: str) -> tuple[int, int]:
    """Return (main_db_bytes, wal_shm_bytes)."""
    main_sz = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    extra_sz = 0
    for ext in ("-wal", "-shm"):
        p = db_path + ext
        if os.path.exists(p):
            extra_sz += os.path.getsize(p)
    return main_sz, extra_sz


async def _check_binance(binance: BinanceClient | None, settings: Settings) -> str:
    if not settings.has_binance or binance is None:
        return "⚪ Haikutumika (Selcom/Wallet pekee)"
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(asyncio.to_thread(binance.sync_server_time, True), timeout=8.0)
        ms = int((time.monotonic() - t0) * 1000)
        w = binance.get_used_weight_1m() if hasattr(binance, "get_used_weight_1m") else None
        w_str = f" · Weight {w}/1200" if w is not None else ""
        return f"🟢 OK ({ms} ms{w_str})"
    except asyncio.TimeoutError:
        return "🔴 Timeout (>8s)"
    except Exception as exc:  # noqa: BLE001
        return f"🔴 Error ({esc(str(exc)[:60])})"


def _health_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="🔄 Refresh", callback_data="hl:check"),
                InlineKeyboardButton(text="📥 Export CSV", callback_data="ex:menu"),
            ],
            [InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")],
        ]
    )


async def _render_health(db: Database, binance: BinanceClient | None, settings: Settings, job_queue=None, verifier=None) -> str:
    proc_rss, sys_mem = _read_ram_stats()
    main_sz, wal_sz = _db_files_size(settings.db_path)
    db_health = await db.get_health_summary()
    binance_status = await _check_binance(binance, settings)

    try:
        du = shutil.disk_usage(os.path.dirname(os.path.abspath(settings.db_path)) or ".")
        disk_str = f"{_fmt_bytes(du.free)} huru / {_fmt_bytes(du.total)}"
    except Exception:
        disk_str = "N/A"

    jobs_str = "N/A"
    if job_queue is not None:
        names = sorted({j.name for j in job_queue.jobs() if j.name})
        jobs_str = f"{len(names)} active ({', '.join(names[:4])})" if names else "0"

    now_str, tz_lbl = fmt_full(int(time.time()), settings.display_timezone, with_seconds=True)
    ok_icon = "🟢" if db_health["integrity"] == "ok" else "🔴"
    scan_line = ""
    if verifier is not None and hasattr(verifier, "get_binance_status") and settings.has_binance:
        st = verifier.get_binance_status()
        last_ok = (
            fmt_full(st["last_success_ts"], settings.display_timezone, with_seconds=True)[0]
            if st.get("last_success_ts")
            else "Hakuna scan bado"
        )
        streak = f" · ⚠️ streak={st['fail_streak']}" if st.get("fail_streak") else ""
        scan_line = f"📡 <b>Last Scan OK:</b> <code>{esc(last_ok)}</code>{streak}\n"

    return (
        f"🩺 <b>System Health — {esc(settings.store_name)}</b>\n\n"
        "<blockquote>"
        f"⏱️ <b>Uptime:</b> <code>{_fmt_uptime(time.time() - BOT_STARTED_AT)}</code>\n"
        f"🧠 <b>Bot RAM (RSS):</b> <code>{proc_rss}</code>\n"
        f"💻 <b>VPS RAM:</b> <code>{sys_mem}</code>\n"
        f"💽 <b>Disk:</b> <code>{disk_str}</code>\n\n"
        f"🗄️ <b>SQLite DB:</b> <code>{_fmt_bytes(main_sz)}</code> (WAL: <code>{_fmt_bytes(wal_sz)}</code>)\n"
        f"{ok_icon} <b>DB Check:</b> <code>{esc(db_health['integrity'])}</code>\n"
        f"📊 <b>Records:</b> {db_health['users']} users · {db_health['orders']} orders · {db_health['avail_stock']} stock\n\n"
        f"🟡 <b>Binance API:</b> {binance_status}\n"
        f"{scan_line}"
        f"⚙️ <b>Jobs:</b> <code>{esc(jobs_str)}</code>\n"
        f"🕒 <b>Saa:</b> {esc(now_str)} {esc(tz_lbl)}"
        "</blockquote>"
    )


def _export_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="📥 Mauzo ya Leo (CSV)", callback_data="ex:csv:today"),
                InlineKeyboardButton(text="📥 Mwezi Huu (CSV)", callback_data="ex:csv:month"),
            ],
            [InlineKeyboardButton(text="📥 Mauzo Yote — All-Time (CSV)", callback_data="ex:csv:all")],
            [
                InlineKeyboardButton(text="📊 Sales Report", callback_data="a:rep"),
                InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home"),
            ],
        ]
    )


def _csv_safe(v: object) -> str:
    s_val = str(v or "")
    stripped = s_val.lstrip(" \t\r\n")
    return "'" + s_val if (s_val[:1] in ("=", "+", "-", "@", "\t", "\r") or stripped[:1] in ("=", "+", "-", "@")) else s_val


def _build_sales_csv(rows: list[dict], tz_name: str) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "order_id",
            "order_code",
            "created_at",
            "paid_at",
            "status",
            "payment_method",
            "currency",
            "amount_usdt",
            "amount_tzs",
            "quantity",
            "product_name",
            "coupon_code",
            "discount_usdt",
            "user_id",
            "username",
            "full_name",
            "tx_id",
            "reviewed_by",
        ]
    )
    for r in rows:
        method = r.get("payment_method") or ""
        is_tzs = method in TZS_METHODS
        is_free = method == "REDEEM"
        amt_usdt = "" if (is_tzs or is_free) else str(r.get("expected_amount") or "0.00")
        amt_tzs = str(int(r.get("expected_amount_tzs") or 0)) if is_tzs else ""
        created_s, _ = fmt_full(r.get("created_at"), tz_name, with_seconds=True)
        paid_s, _ = fmt_full(r.get("paid_at"), tz_name, with_seconds=True)
        writer.writerow(
            [
                r["id"],
                _csv_safe(r["order_code"]),
                created_s,
                paid_s,
                "REFUNDED" if r.get("refunded_at") else r["status"],
                method,
                r.get("currency") or ("TZS" if is_tzs else "USDT"),
                amt_usdt,
                amt_tzs,
                int(r.get("quantity") or 1),
                _csv_safe(r.get("product_name_snapshot") or ""),
                _csv_safe(r.get("coupon_code") or ""),
                r.get("discount_usdt") or "",
                r["user_id"],
                _csv_safe(r.get("username") or ""),
                _csv_safe(r.get("full_name") or ""),
                _csv_safe(r.get("tx_id") or ""),
                r.get("reviewed_by") or "",
            ]
        )
    # UTF-8 with BOM so Microsoft Excel displays Swahili/UTF-8 characters cleanly
    return buf.getvalue().encode("utf-8-sig")


async def _safe_edit(query, bot, chat_id: int, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def health_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/health — Owner-only system & API health check."""
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    binance: BinanceClient | None = bd.get("binance")
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or (chat and chat.type != "private"):
        return
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    wait = await msg.reply_text("🩺 Inakagua afya ya mfumo...")
    text = await _render_health(db, binance, settings, job_queue=context.application.job_queue, verifier=bd.get("verifier"))
    try:
        await wait.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=_health_kb())
    except TelegramError:
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=_health_kb())


async def health_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    binance: BinanceClient | None = bd.get("binance")
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return
    if query.message and query.message.chat.type != "private":
        await query.answer("Use Health in private chat.", show_alert=True)
        return
    await query.answer("🩺 Checking...")
    chat_id = query.message.chat_id if query.message else user.id
    try:
        text = await _render_health(db, binance, settings, job_queue=context.application.job_queue, verifier=bd.get("verifier"))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Health check failed: %s", exc)
        text = f"⚠️ <b>Health check imeshindwa:</b> <code>{esc(type(exc).__name__)}: {esc(str(exc)[:180])}</code>"
    await _safe_edit(query, context.bot, chat_id, text, _health_kb())


async def csv_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/csv — Owner-only sales CSV export menu."""
    bd = context.application.bot_data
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
    await msg.reply_text(
        "📥 <b>Export Mauzo (CSV — USDT &amp; TZS)</b>\n\n"
        "<blockquote>Chagua kipindi cha mauzo unachotaka kupakua kama faili la CSV (Excel / Google Sheets):</blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=_export_kb(),
    )


async def export_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        await query.answer("Use CSV Export in private chat.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else user.id

    if action == "menu":
        await query.answer()
        await _safe_edit(
            query,
            context.bot,
            chat_id,
            "📥 <b>Export Mauzo (CSV — USDT &amp; TZS)</b>\n\n"
            "<blockquote>Chagua kipindi cha mauzo unachotaka kupakua kama faili la CSV (Excel / Google Sheets):</blockquote>",
            _export_kb(),
        )
        return

    if action == "csv":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        period = parts[2] if len(parts) > 2 else "all"
        if period not in ("today", "month", "all"):
            period = "all"
        await query.answer("📥 Inatengeneza CSV...")
        rows = await db.get_sales_rows_for_export(period=period)
        csv_bytes = await asyncio.to_thread(_build_sales_csv, rows, settings.display_timezone)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        fname = f"sales_{period}_{ts}.csv"
        usdt_cnt = sum(1 for r in rows if r.get("payment_method") not in (*TZS_METHODS, "REDEEM"))
        tzs_cnt = sum(1 for r in rows if r.get("payment_method") in TZS_METHODS)
        redeem_cnt = sum(1 for r in rows if r.get("payment_method") == "REDEEM")
        bio = io.BytesIO(csv_bytes)
        bio.name = fname
        await context.bot.send_document(
            chat_id=chat_id,
            document=bio,
            filename=fname,
            caption=(
                f"📥 <b>Sales Export ({esc(period.upper())})</b>\n"
                f"📊 Jumla ya rekodi: <b>{len(rows)}</b>\n"
                f"💵 USDT: <b>{usdt_cnt}</b> | 🇹🇿 Mobile Money TZS: <b>{tzs_cnt}</b> | 🎟️ Redeem: <b>{redeem_cnt}</b>"
            ),
            parse_mode=ParseMode.HTML,
        )
        await record_audit(db, settings, user, "CSV_EXPORT", period, f"rows={len(rows)}")
        return
    await query.answer()
