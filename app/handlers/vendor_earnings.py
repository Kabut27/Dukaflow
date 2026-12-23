"""Owner Dashboard: List of Marketplace Vendor Shops & Earnings Breakdown."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.locales import esc
from app.selcom import fmt_tzs

logger = logging.getLogger(__name__)

_PAGE_SIZE = 8
_VALID_FILTERS = ("ALL", "ACTIVE", "PENDING", "SUSPENDED")


def _status_badge(status: str) -> str:
    st = (status or "").upper()
    return {
        "ACTIVE": "🟢",
        "PENDING": "⏳",
        "SUSPENDED": "🚫",
        "REJECTED": "❌",
    }.get(st, "⚪")


def _fmt_usdt(val: Decimal | float | int | str) -> str:
    try:
        return f"${Decimal(str(val)):,.2f}"
    except Exception:
        return "$0.00"


async def _safe_edit(query, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug("vendor_earnings edit failed: %s", exc)


async def render_vendors_earnings_list(
    db,
    settings,
    *,
    status_filter: str = "ALL",
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    filt = (status_filter or "ALL").upper()
    if filt not in _VALID_FILTERS:
        filt = "ALL"
    rate = await db.get_tzs_rate(getattr(settings, "usdt_to_tzs_rate", 2700))
    rep = await db.get_vendors_earnings_report(default_tzs_rate=rate, status_filter=filt)
    tot = rep["totals"]
    all_vendors = rep["vendors"]

    total_pages = max(1, (len(all_vendors) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    cur_page = max(0, min(int(page), total_pages - 1))
    page_items = all_vendors[cur_page * _PAGE_SIZE : (cur_page + 1) * _PAGE_SIZE]

    tzs_line = f" (+ {fmt_tzs(tot['gross_tzs'])} TZS)" if tot["gross_tzs"] > 0 else ""
    header = (
        f"🏪 <b>Orodha ya Maduka (Vendors) &amp; Mapato</b>\n\n"
        "<blockquote>"
        f"🏬 <b>Maduka:</b> <b>{tot['shops_total']}</b> "
        f"(🟢 {tot['shops_active']} · ⏳ {tot['shops_pending']} · 🚫 {tot['shops_suspended']})\n"
        f"🧾 <b>Jumla ya Mauzo:</b> <b>{tot['sales_count']}</b> oda\n"
        f"💵 <b>Gross GMV:</b> <b>{_fmt_usdt(tot['gross_usdt'])}</b>{tzs_line}\n"
        f"💰 <b>Mapato ya Vendors (Net):</b> <b>{_fmt_usdt(tot['net_usdt'])}</b>\n"
        f"🤝 <b>Kamisheni Yako (Owner):</b> <b>{_fmt_usdt(tot['commission_usdt'])}</b>\n"
        f"🏦 <b>Salio Lililopo (Available):</b> <b>{_fmt_usdt(tot['balance_usdt'])}</b>\n"
        f"⏳ <b>Escrow Inayosubiri:</b> <b>{_fmt_usdt(tot['pending_escrow_usdt'])}</b>\n"
        f"💸 <b>Walicholipwa (Paid Out):</b> <b>{_fmt_usdt(tot['paid_out_usdt'])}</b>"
        "</blockquote>\n"
    )

    if not page_items:
        body = f"<i>Hakuna duka la vendor kwenye chujio la <b>{esc(filt)}</b>.</i>"
    else:
        lines = [f"<b>Maduka ({filt} — Ukurasa {cur_page + 1}/{total_pages}):</b>"]
        for idx, v in enumerate(page_items, start=cur_page * _PAGE_SIZE + 1):
            badge = _status_badge(v["status"])
            un = f"@{esc(v['username'])}" if v.get("username") else f"ID:{v['user_id']}"
            tz_tag = f" · {fmt_tzs(v['gross_tzs'])} TZS" if v["gross_tzs"] > 0 else ""
            lines.append(
                f"{idx}. {badge} <b>{esc(v['shop_name'])}</b> ({un}) · {v['commission_pct']}%\n"
                f"   📦 {v['products_active']}/{v['products_total']} · 🧾 {v['sales_count']} oda · "
                f"Gross <b>{_fmt_usdt(v['gross_usdt'])}</b>{tz_tag}\n"
                f"   💰 Net <b>{_fmt_usdt(v['net_usdt'])}</b> · 🤝 Comm <b>{_fmt_usdt(v['commission_usdt'])}</b> · "
                f"🏦 Bal <b>{_fmt_usdt(v['balance_usdt'])}</b>"
                + (f" · ⏳ Esc {_fmt_usdt(v['pending_escrow_usdt'])}" if v["pending_escrow_usdt"] > 0 else "")
            )
        body = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    f_row = []
    for fk, flbl in (("ALL", "All"), ("ACTIVE", "🟢 Active"), ("PENDING", "⏳ Pend"), ("SUSPENDED", "🚫 Susp")):
        mark = "• " if filt == fk else ""
        f_row.append(InlineKeyboardButton(text=f"{mark}{flbl}", callback_data=f"vrev:list:{fk}:0"))
    rows.append(f_row)

    for v in page_items:
        badge = _status_badge(v["status"])
        sname = str(v["shop_name"])[:20]
        btn_txt = f"{badge} {sname} • Net {_fmt_usdt(v['net_usdt'])} ({v['sales_count']} oda)"
        rows.append([InlineKeyboardButton(text=btn_txt[:60], callback_data=f"vrev:v:{v['id']}:{filt}:{cur_page}")])

    if total_pages > 1:
        nav = []
        if cur_page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Nyuma", callback_data=f"vrev:list:{filt}:{cur_page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{cur_page + 1}/{total_pages}", callback_data=f"vrev:list:{filt}:{cur_page}"))
        if cur_page + 1 < total_pages:
            nav.append(InlineKeyboardButton(text="Mbele ➡️", callback_data=f"vrev:list:{filt}:{cur_page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(text="🔄 Refresh", callback_data=f"vrev:list:{filt}:{cur_page}"),
        InlineKeyboardButton(text="🏪 Marketplace", callback_data="va:home"),
    ])
    rows.append([
        InlineKeyboardButton(text="📊 Sales Report", callback_data="a:rep"),
        InlineKeyboardButton(text="🏠 Admin Panel", callback_data="a:home"),
    ])
    return header + "\n" + body, InlineKeyboardMarkup(rows)


async def render_vendor_earnings_detail(
    db,
    settings,
    vendor_id: int,
    *,
    back_filter: str = "ALL",
    back_page: int = 0,
) -> tuple[str, InlineKeyboardMarkup] | None:
    rate = await db.get_tzs_rate(getattr(settings, "usdt_to_tzs_rate", 2700))
    det = await db.get_vendor_earnings_detail(int(vendor_id), default_tzs_rate=rate)
    if not det:
        return None
    v = det["vendor"]
    badge = _status_badge(v["status"])
    un = f"@{esc(v['username'])}" if v.get("username") else "No username"
    tzs_line = f" (ikiwemo {fmt_tzs(v['gross_tzs'])} TZS)" if v["gross_tzs"] > 0 else ""

    lines = [
        f"{badge} <b>Duka: {esc(v['shop_name'])}</b> (#{v['id']})\n",
        "<blockquote>"
        f"👤 <b>Mmiliki:</b> {esc(v.get('full_name') or str(v['user_id']))} ({un}) [<code>{v['user_id']}</code>]\n"
        f"📌 <b>Hali:</b> <b>{esc(v['status'])}</b> · 🤝 <b>Kamisheni:</b> <b>{v['commission_pct']}%</b>\n"
        f"📦 <b>Bidhaa:</b> {v['products_active']} live / {v['products_total']} jumla\n"
        f"💳 <b>Njia ya Malipo:</b> <code>{esc(v.get('payout_details') or '-')}</code>"
        "</blockquote>\n",
        "💰 <b>Muhtasari wa Mapato:</b>\n"
        "<blockquote>"
        f"🧾 <b>Oda Zilizolipwa:</b> <b>{v['sales_count']}</b>\n"
        f"💵 <b>Jumla Mauzo (Gross):</b> <b>{_fmt_usdt(v['gross_usdt'])}</b>{tzs_line}\n"
        f"✅ <b>Mapato ya Vendor (Net):</b> <b>{_fmt_usdt(v['net_usdt'])}</b>\n"
        f"🤝 <b>Kamisheni Yako (Owner):</b> <b>{_fmt_usdt(v['commission_usdt'])}</b>\n"
        f"🏦 <b>Salio la Sasa (Available):</b> <b>{_fmt_usdt(v['balance_usdt'])}</b>\n"
        f"⏳ <b>Escrow Inayosubiri:</b> <b>{_fmt_usdt(v['pending_escrow_usdt'])}</b>\n"
        f"💸 <b>Alicholipwa (Paid Out):</b> <b>{_fmt_usdt(v['paid_out_usdt'])}</b>\n"
        f"🕒 <b>Maombi ya Payout (Pending):</b> <b>{_fmt_usdt(v['pending_payout_usdt'])}</b>"
        "</blockquote>",
    ]

    recent_sales = det.get("recent_sales") or []
    if recent_sales:
        s_lines = ["\n🧾 <b>Mauzo 5 ya Mwisho:</b>"]
        for s in recent_sales[:5]:
            ts_v = int(s.get("paid_at") or s.get("created_at") or 0)
            dt_s = datetime.fromtimestamp(ts_v, tz=timezone.utc).strftime("%m-%d %H:%M") if ts_v else "-"
            amt_s = (
                f"{fmt_tzs(s.get('expected_amount_tzs'))} TZS"
                if s.get("payment_method") in ("SELCOM_LIPA", "DALIPAY")
                else f"${s.get('expected_amount') or '0.00'}"
            )
            s_lines.append(f"• <code>#{esc(s['order_code'])}</code> · {esc(s['product_name_snapshot'][:20])} · <b>{esc(amt_s)}</b> ({dt_s})")
        lines.append("\n".join(s_lines))

    kb_rows: list[list[InlineKeyboardButton]] = []
    if v["pending_escrow_usdt"] > Decimal("0.00"):
        kb_rows.append([
            InlineKeyboardButton(text="🧹 Clear Escrow (Offline)", callback_data=f"vrev:esc:ask:clear:{v['id']}:{back_filter}:{back_page}"),
            InlineKeyboardButton(text="🔓 Release → Salio", callback_data=f"vrev:esc:ask:release:{v['id']}:{back_filter}:{back_page}"),
        ])
    kb_rows.extend([
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data=f"vrev:v:{v['id']}:{back_filter}:{back_page}"),
            InlineKeyboardButton(text="🏪 Marketplace Admin", callback_data="va:home"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Orodha ya Maduka", callback_data=f"vrev:list:{back_filter}:{back_page}"),
            InlineKeyboardButton(text="🏠 Admin Panel", callback_data="a:home"),
        ],
    ])
    kb = InlineKeyboardMarkup(kb_rows)
    return "\n".join(lines), kb


async def vendors_earnings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /vendors — show all vendor shops & their earnings."""
    bd = context.application.bot_data
    db, settings = bd["db"], bd["settings"]
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or (chat and chat.type != "private"):
        return
    if not settings.is_owner(user.id):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    text, kb = await render_vendors_earnings_list(db, settings, status_filter="ALL", page=0)
    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def vendor_earnings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle vrev:* callbacks for Owner Vendor Shops & Earnings dashboard."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return
    bd = context.application.bot_data
    db, settings = bd["db"], bd["settings"]
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else "list"

    if action == "list":
        filt = parts[2] if len(parts) > 2 else "ALL"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        await query.answer()
        text, kb = await render_vendors_earnings_list(db, settings, status_filter=filt, page=page)
        await _safe_edit(query, text, kb)
        return

    if action == "v":
        vid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        filt = parts[3] if len(parts) > 3 else "ALL"
        page = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        res = await render_vendor_earnings_detail(db, settings, vid, back_filter=filt, back_page=page) if vid else None
        if not res:
            await query.answer("⚠️ Duka halikupatikana.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "esc":
        sub = parts[2] if len(parts) > 2 else ""
        mode = parts[3] if len(parts) > 3 else ""
        vid = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        filt = parts[5] if len(parts) > 5 else "ALL"
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        if mode not in ("clear", "release") or not vid:
            await query.answer()
            return
        rate = await db.get_tzs_rate(getattr(settings, "usdt_to_tzs_rate", 2700))
        det = await db.get_vendor_earnings_detail(vid, default_tzs_rate=rate)
        if not det:
            await query.answer("⚠️ Duka halikupatikana.", show_alert=True)
            return
        v = det["vendor"]
        esc_s = _fmt_usdt(v["pending_escrow_usdt"])

        if sub == "ask":
            await query.answer()
            if mode == "clear":
                title = "🧹 Thibitisha: Clear Escrow (Offline)"
                desc = (
                    f"🏪 <b>Duka:</b> {esc(v['shop_name'])}\n"
                    f"⏳ <b>Escrow itakayofutwa:</b> <b>{esc_s}</b>\n\n"
                    "<i>Escrow itarudi <b>$0.00</b> bila kuongeza salio la vendor (Available Balance), "
                    "na oda zake za escrow zitafungwa ili bot isije ikamwingizia pesa baadaye. "
                    "Oda za wateja zitabaki PAID.</i>"
                )
            else:
                title = "🔓 Thibitisha: Release Escrow → Salio"
                desc = (
                    f"🏪 <b>Duka:</b> {esc(v['shop_name'])}\n"
                    f"⏳ <b>Escrow itakayohamishwa:</b> <b>{esc_s}</b>\n\n"
                    "<i>Pesa hii itahamia kwenye <b>Salio la Vendor (Available Balance)</b> papo hapo "
                    "ili aweze kuomba payout, na oda zake zitafungwa.</i>"
                )
            kb_c = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="✅ Ndiyo, Tekeleza Sasa", callback_data=f"vrev:esc:go:{mode}:{vid}:{filt}:{page}")],
                [InlineKeyboardButton(text="❌ Ghairi", callback_data=f"vrev:v:{vid}:{filt}:{page}")],
            ])
            await _safe_edit(query, f"{title}\n\n<blockquote>{desc}</blockquote>", kb_c)
            return

        if sub == "go":
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
            res_e = await db.resolve_vendor_escrow_offline(vid, mode, user.id)
            if not res_e or not res_e.get("ok"):
                if res_e and res_e.get("reason") == "disputed_only":
                    await query.answer(
                        f"⚠️ Kuna oda {res_e.get('disputed_kept', 0)} zenye mgogoro (dispute). Zishughulikie mojamoja kwenye Marketplace Admin.",
                        show_alert=True,
                    )
                else:
                    await query.answer("ℹ️ Hakuna escrow iliyobaki kwa duka hili.", show_alert=True)
                det_r = await render_vendor_earnings_detail(db, settings, vid, back_filter=filt, back_page=page)
                if det_r:
                    await _safe_edit(query, det_r[0], det_r[1])
                return
            from app.handlers.audit import record_audit
            act_name = "VENDOR_ESCROW_CLEAR_OFFLINE" if mode == "clear" else "VENDOR_ESCROW_RELEASE_MANUAL"
            await record_audit(
                db,
                settings,
                user,
                act_name,
                f"vendor:{vid}",
                f"shop={res_e['shop_name']} amt=${res_e['amount_usdt']:.2f} orders={res_e['orders_closed']}",
            )
            try:
                from telegram.error import TelegramError
                if mode == "clear":
                    v_msg = (
                        f"ℹ️ <b>Taarifa ya Escrow — {esc(res_e['shop_name'])}</b>\n\n"
                        f"Admin amesafisha Escrow ya <b>${res_e['amount_usdt']:.2f}</b> "
                        "(imeshughulikiwa/imelipwa offline)."
                    )
                else:
                    v_msg = (
                        f"🔓 <b>Escrow Imeachiliwa — {esc(res_e['shop_name'])}</b>\n\n"
                        f"<b>${res_e['amount_usdt']:.2f}</b> imehamia kwenye salio lako la kawaida "
                        f"(<b>Salio jipya: ${res_e['new_balance_usdt']:.2f}</b>)."
                    )
                await context.bot.send_message(chat_id=res_e["vendor_user_id"], text=v_msg, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass

            await query.answer("✅ Imekamilika!")
            det_r = await render_vendor_earnings_detail(db, settings, vid, back_filter=filt, back_page=page)
            if det_r:
                disp_note = (
                    f" <i>(Oda {res_e['disputed_kept']} zenye mgogoro zimebaki zimefungwa.)</i>"
                    if int(res_e.get("disputed_kept") or 0) > 0
                    else ""
                )
                banner = (
                    f"✅ <b>Escrow (${res_e['amount_usdt']:.2f}) imesafishwa offline!</b> "
                    f"(Oda zilizofungwa: {res_e['orders_closed']}){disp_note}"
                    if mode == "clear"
                    else f"✅ <b>Escrow (${res_e['amount_usdt']:.2f}) imehamia kwenye Salio!</b> "
                    f"(Oda zilizofungwa: {res_e['orders_closed']}){disp_note}"
                )
                await _safe_edit(query, banner + "\n\n" + det_r[0], det_r[1])
            return

        await query.answer()
        return

    await query.answer()
