"""Multi-Vendor Marketplace Handlers: Vendor Dashboard (/vendor, v:*) & Owner Control Panel (va:*)."""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.handlers.audit import record_audit
from app.handlers.states import clear_await, set_await
from app.handlers.totp_admin import check_tfa_gate
from app.locales import esc
from app.product_types import _esc_capped, parse_type

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"]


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


def _units_floor(units: int) -> Decimal:
    return (Decimal(int(units or 0)) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _fmt_units(units: int) -> str:
    return f"{_units_floor(units):.2f}"


async def _render_vendor_home(db: Database, user_id: int, lang: str, bot_username: str = "") -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    v = await db.get_vendor_by_user(user_id)
    if not v:
        txt = (
            "🏪 <b>Fungua Duka Lako (Marketplace)</b>\n\n"
            "<blockquote>Uza bidhaa zako za kidijitali kupitia bot yetu (eSIM, Akaunti, Vocha, Configs/Files).\n"
            "• <b>Kamisheni ya Jukwaa:</b> 10% tu kwa kila mauzo yanayokamilika.\n"
            "• <b>Malipo Salama:</b> Wateja wanalipa kupitia M-Pesa/Selcom, Binance Pay &amp; Wallet.\n"
            "• <b>Udhibiti:</b> Unapakia stoo yako mwenyewe na kuomba malipo muda wowote.</blockquote>"
            if sw
            else "🏪 <b>Open Your Own Store (Marketplace)</b>\n\n"
            "<blockquote>Sell your digital products inside our bot (eSIMs, Accounts, Vouchers, Configs/Files).\n"
            "• <b>Platform Commission:</b> Only 10% per completed sale.\n"
            "• <b>Secure Payments:</b> Customers pay via Selcom Lipa, Binance Pay &amp; Wallet.\n"
            "• <b>Self-Service:</b> Upload your own stock and withdraw earnings anytime.</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [make_button("📝 Sajili Duka Lako" if sw else "📝 Apply to Open a Shop", "v:apply", "success")],
            [InlineKeyboardButton(text="🏠 Menu Kuu" if sw else "🏠 Main Menu", callback_data="m:home")],
        ])
        return txt, kb

    st = v["status"]
    if st == "PENDING":
        txt = (
            f"⏳ <b>Ombi la Duka Linasubiri Idhini</b>\n\n"
            f"<blockquote>🏪 <b>Duka:</b> {esc(v['shop_name'])}\n"
            f"🌍 <b>Kategoria:</b> {esc(v['category'])}\n"
            f"💳 <b>Malipo:</b> {esc(v['payout_info'])}</blockquote>\n"
            "<i>Mmiliki anakagua ombi lako. Utapata ujumbe mara tu litakapokubaliwa.</i>"
            if sw
            else f"⏳ <b>Shop Application Pending Approval</b>\n\n"
            f"<blockquote>🏪 <b>Shop:</b> {esc(v['shop_name'])}\n"
            f"🌍 <b>Category:</b> {esc(v['category'])}\n"
            f"💳 <b>Payout:</b> {esc(v['payout_info'])}</blockquote>\n"
            "<i>The Store Owner is reviewing your application. You will be notified once approved.</i>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="🏠 Menu Kuu" if sw else "🏠 Main Menu", callback_data="m:home")]])
        return txt, kb

    if st == "REJECTED":
        txt = (
            f"❌ <b>Ombi la Duka Halikukubaliwa</b>\n\n"
            f"<blockquote>Duka: {esc(v['shop_name'])}\nUnaweza kurekebisha taarifa na kuomba tena.</blockquote>"
            if sw
            else f"❌ <b>Shop Application Rejected</b>\n\n"
            f"<blockquote>Shop: {esc(v['shop_name'])}\nYou may update your details and re-apply.</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="📝 Omba Tena" if sw else "📝 Re-Apply", callback_data="v:apply")],
            [InlineKeyboardButton(text="🏠 Menu Kuu" if sw else "🏠 Main Menu", callback_data="m:home")],
        ])
        return txt, kb

    if st == "SUSPENDED":
        txt = (
            f"🚫 <b>Duka Limesimamishwa kwa Muda</b>\n\n"
            f"<blockquote>🏪 <b>Duka:</b> {esc(v['shop_name'])}\n"
            f"💰 <b>Salio:</b> ${_fmt_units(v['balance_units'])} USDT\n"
            "Wasiliana na Mmiliki kupitia Msaada.</blockquote>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="🏠 Menu Kuu" if sw else "🏠 Main Menu", callback_data="m:home")]])
        return txt, kb

    # ACTIVE vendor dashboard
    prods = await db.list_vendor_products(int(v["id"]))
    live_cnt = sum(1 for p in prods if p.get("approval_status") == "APPROVED" and p.get("is_active"))
    pend_cnt = sum(1 for p in prods if p.get("approval_status") == "PENDING")
    man_ords = await db.list_vendor_manual_orders(int(v["id"]), limit=10)
    man_todo = [o for o in man_ords if not o.get("vendor_delivered_at") and int(o.get("escrow_released") or 0) == 0]
    pend_u = int(v.get("pending_units") or 0)
    pend_line = f"\n⏳ <b>Escrow (Pending):</b> ${_fmt_units(pend_u)} USDT" if pend_u > 0 else ""
    v_trust = await db.get_vendor_trust_stats(int(v["id"])) if hasattr(db, "get_vendor_trust_stats") else {"ratings": 0, "pos_pct": 0}
    rating_line = (
        f"\n⭐ <b>Ukadiriaji (Rating):</b> {v_trust['pos_pct']}% Positive ({v_trust['ratings']} maoni)"
        if v_trust.get("ratings", 0) > 0
        else ""
    )
    raw_shop_url = f"https://t.me/{bot_username}?start=shop_{v['id']}" if bot_username else ""
    shop_link = f"\n🔗 <b>Link ya Duka:</b> <code>{esc(raw_shop_url)}</code>" if raw_shop_url else ""
    txt = (
        f"🏪 <b>{esc(v['shop_name'])}</b> — 🟢 <b>ACTIVE</b>\n\n"
        "<blockquote>"
        f"💰 <b>Salio Lako (Available):</b> <b>${_fmt_units(v['balance_units'])} USDT</b>{pend_line}\n"
        f"📈 <b>Jumla Ulizochuma:</b> ${_fmt_units(v['total_earned_units'])} USDT ({v['total_sales_count']} mauzo){rating_line}\n"
        f"🤝 <b>Kamisheni ya Jukwaa:</b> {v['commission_pct']}%\n"
        f"📦 <b>Bidhaa:</b> {live_cnt} Live · {pend_cnt} Zinasubiri Idhini\n"
        f"💳 <b>Malipo:</b> {esc(v['payout_info'])}{shop_link}"
        "</blockquote>"
    )
    rows_v = [
        [
            InlineKeyboardButton(text="➕ Ongeza Bidhaa" if sw else "➕ Add Product", callback_data="v:padd"),
            InlineKeyboardButton(text="📦 Bidhaa & Stoo" if sw else "📦 Products & Stock", callback_data="v:prods"),
        ],
        [
            InlineKeyboardButton(text="📊 Historia ya Mauzo" if sw else "📊 Sales History", callback_data="v:sales"),
            make_button("💸 Omba Malipo" if sw else "💸 Withdraw", "v:wd", "success"),
        ],
        [
            InlineKeyboardButton(text="🏷️ Kuponi Zangu" if sw else "🏷️ My Coupons", callback_data="v:cps"),
        ],
    ]
    if raw_shop_url:
        from app.button_style import make_copy_button
        rows_v.append([
            make_copy_button(
                "📋 Nakili Link ya Duka" if sw else "📋 Copy Shop Link",
                raw_shop_url,
                style="primary",
                fallback_cb="v:home",
            )
        ])
    if man_todo:
        dlv_cb = f"v:dlv:{man_todo[0]['id']}" if len(man_todo) == 1 else "v:dlvs"
        rows_v.append([
            make_button(f"🚚 Oda za Delivery ({len(man_todo)})", dlv_cb, "primary")
        ])
    rows_v.append([
        InlineKeyboardButton(text="📖 Mwongozo / Stock Guide", callback_data="v:guide"),
    ])
    rows_v.append([InlineKeyboardButton(text="🏠 Menu Kuu" if sw else "🏠 Main Menu", callback_data="m:home")])
    kb = InlineKeyboardMarkup(rows_v)
    return txt, kb


async def _render_vendor_coupons(db: Database, vendor_id: int, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    cps = await db.list_vendor_coupons(int(vendor_id))
    lines = []
    rows = [
        [make_button("➕ Unda Kuponi Mpya" if sw else "➕ Create Coupon", "v:cpadd", "success")]
    ]
    for c in cps[:20]:
        st_ic = "🟢" if c["active"] else "🔴"
        val_s = f"{c['value']}%" if c["discount_type"] == "PERCENT" else f"${c['value']}"
        lim_s = f"{c['used_count']}/{c['max_uses']}" if int(c["max_uses"]) > 0 else f"{c['used_count']}/∞"
        lines.append(f"{st_ic} <code>{esc(c['code'])}</code> · <b>-{esc(val_s)}</b> · Matumizi: {lim_s}")
        rows.append([
            InlineKeyboardButton(
                text=f"{'🔴 Zima' if c['active'] else '🟢 Washa'} {c['code'][:12]}",
                callback_data=f"v:cptg:{c['id']}",
            ),
            InlineKeyboardButton(text="🗑️ Futa", callback_data=f"v:cpdel:{c['id']}"),
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Duka Langu" if sw else "⬅️ My Shop", callback_data="v:home")])
    body = (
        "\n".join(lines)
        if lines
        else (
            "<i>Huna kuponi bado. Unda kuponi ya punguzo kwa wateja wa duka lako pekee!</i>"
            if sw
            else "<i>No coupons yet. Create a promo code valid exclusively for your shop!</i>"
        )
    )
    txt = (
        ("🏷️ <b>Kuponi za Duka Lako</b>\n\n" if sw else "🏷️ <b>Your Shop Coupons</b>\n\n")
        + f"<blockquote>{body}</blockquote>\n"
        + ("<i>💡 Kuponi hizi zinafanya kazi kwa bidhaa za duka lako pekee.</i>" if sw else "<i>💡 These codes apply exclusively to your shop's products.</i>")
    )
    return txt, InlineKeyboardMarkup(rows)


async def vendor_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/vendor — Open Vendor / Marketplace Seller Portal."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    db, _ = _deps(context)
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    clear_await(context)
    from app.guards import replace_ui_msg
    txt, kb = await _render_vendor_home(db, user.id, rec["lang"], bot_username=getattr(context.bot, "username", "") or "")
    sent_v = await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))
    await replace_ui_msg(context.bot, context, chat.id, getattr(sent_v, "message_id", None))


async def vendor_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles v:* callbacks for vendors & applicants."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    db, settings = _deps(context)
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang = rec["lang"]
    sw = lang == "sw"
    data = query.data or ""

    if data == "v:home":
        clear_await(context)
        await query.answer()
        txt, kb = await _render_vendor_home(db, user.id, lang, bot_username=getattr(context.bot, "username", "") or "")
        await _safe_edit(query, txt, kb)
        return

    if data == "v:apply":
        v = await db.get_vendor_by_user(user.id)
        if v and v["status"] in ("PENDING", "ACTIVE", "SUSPENDED"):
            await query.answer("Tayari una duka / ombi lililopo.", show_alert=True)
            return
        await query.answer()
        set_await(context, "vnd_apply")
        await _safe_edit(
            query,
            "📝 <b>Usajili wa Duka Jipya</b>\n\n"
            "<blockquote>Tuma taarifa za duka lako kwenye ujumbe MMOJA ukitenganisha kwa <code>|</code>:\n\n"
            "<code>Jina la Duka | Aina/Kategoria | Maelezo Mafupi | Namba ya Malipo (M-Pesa/Binance)</code>\n\n"
            "<b>Mfano:</b>\n"
            "<code>Juma VPN Shop | VPN Configs | Tunauza configs za kasi | M-Pesa 0755123456 (Juma)</code></blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi" if sw else "❌ Cancel", callback_data="v:home")]]),
        )
        return

    v = await db.get_vendor_by_user(user.id)
    if not v or v["status"] != "ACTIVE":
        await query.answer("Duka lako haliko active bado.", show_alert=True)
        return

    if data == "v:padd":
        await query.answer()
        set_await(context, "vnd_add_prod", vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            "➕ <b>Omba Kuongeza Bidhaa Mpya</b>\n\n"
            "<blockquote>Tuma taarifa za bidhaa kwenye ujumbe MMOJA ukitenganisha kwa <code>|</code>:\n\n"
            "<code>Jina la Bidhaa | Bei (USDT) | Maelezo | Aina (CODE / FILE / ESIM / MANUAL)</code>\n\n"
            "<b>Mfano (Auto-Stock):</b>\n"
            "<code>Netflix 1 Month | 4.50 | Akaunti ya uhakika siku 30 | CODE</code>\n"
            "<b>Mfano (Delivery ya Mkono / Huduma):</b>\n"
            "<code>Ubunifu Logo | 15.00 | Logo 2 za HD | MANUAL</code>\n\n"
            "<i>⚠️ Bidhaa itasubiri idhini ya Mmiliki kabla haijaonekana kwa wateja.</i></blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi", callback_data="v:home")]]),
        )
        return

    if data == "v:cps":
        await query.answer()
        txt, kb = await _render_vendor_coupons(db, int(v["id"]), lang)
        await _safe_edit(query, txt, kb)
        return

    if data == "v:cpadd":
        await query.answer()
        set_await(context, "vnd_cp_add", vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            "🏷️ <b>Unda Kuponi Mpya ya Duka Lako</b>\n\n"
            "<blockquote>Tuma taarifa kwa mstari MMOJA ukitenganisha kwa <code>|</code>:\n"
            "<code>CODE | PERCENT au FIXED | THAMANI | MAX_USES | SIKU</code>\n\n"
            "<b>Mifano:</b>\n"
            "• <code>OFA20 | PERCENT | 20 | 50 | 7</code> (20% off, mara 50, siku 7)\n"
            "• <code>SAVE1 | FIXED | 1.00 | 20 | 30</code> ($1 off, mara 20, siku 30)\n"
            "<i>(MAX_USES 0 = bila kikomo · SIKU 0 = haina mwisho · Asilimia max 80%)</i></blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi" if sw else "❌ Cancel", callback_data="v:cps")]]),
        )
        return

    if data.startswith("v:cptg:"):
        cid_t = int(data.split(":")[2]) if len(data.split(":")) > 2 and data.split(":")[2].isdigit() else 0
        res_t = await db.toggle_vendor_coupon(cid_t, int(v["id"])) if cid_t else None
        await query.answer("🟢 Imewashwa" if res_t else ("🔴 Imezimwa" if res_t is False else "Haikupatikana"))
        txt, kb = await _render_vendor_coupons(db, int(v["id"]), lang)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("v:cpdel:"):
        cid_d = int(data.split(":")[2]) if len(data.split(":")) > 2 and data.split(":")[2].isdigit() else 0
        ok_d = await db.delete_vendor_coupon(cid_d, int(v["id"])) if cid_d else False
        await query.answer("🗑️ Imefutwa" if ok_d else "Haikupatikana")
        txt, kb = await _render_vendor_coupons(db, int(v["id"]), lang)
        await _safe_edit(query, txt, kb)
        return

    if data == "v:prods":
        clear_await(context)
        await query.answer()
        prods = await db.list_vendor_products(int(v["id"]))
        if not prods:
            await _safe_edit(
                query,
                "📦 <b>Bidhaa Zako</b>\n\n<blockquote>Hujatuma bidhaa yoyote bado. Bonyeza <b>➕ Ongeza Bidhaa</b> kuanza.</blockquote>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton(text="➕ Ongeza Bidhaa", callback_data="v:padd")],
                    [InlineKeyboardButton(text="⬅️ Duka Langu", callback_data="v:home")],
                ]),
            )
            return
        rows = []
        for p in prods:
            st_i = "🟡" if p.get("approval_status") == "PENDING" else ("🔴" if p.get("approval_status") == "REJECTED" else "🟢")
            rows.append([
                InlineKeyboardButton(
                    text=f"{st_i} {p['name_en'][:24]} · ${p['price_usdt']} (📦{p['stock_count']})",
                    callback_data=f"v:pv:{p['id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text="➕ Ongeza Bidhaa", callback_data="v:padd")])
        rows.append([InlineKeyboardButton(text="⬅️ Duka Langu", callback_data="v:home")])
        await _safe_edit(
            query,
            f"📦 <b>Bidhaa za {esc(v['shop_name'])} ({len(prods)})</b>\n\n"
            "<blockquote>Bonyeza bidhaa kupakia stoo (codes, picha za QR, au mafaili):</blockquote>",
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("v:pv:"):
        try:
            pid = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        prod = await db.get_product(pid)
        if not prod or int(prod.get("vendor_id") or 0) != int(v["id"]):
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        ap = prod.get("approval_status") or "APPROVED"
        is_live = bool(prod.get("is_active"))
        st_lbl = (
            "🟡 Inasubiri Idhini ya Mmiliki"
            if ap == "PENDING"
            else ("🔴 Imekataliwa" if ap == "REJECTED" else ("🟢 Live Sokoni" if is_live else "⏸️ Imefichwa (Hidden)"))
        )
        bun = getattr(context.bot, "username", "") or ""
        plink = f"\n🔗 <b>Link:</b> <code>https://t.me/{esc(bun)}?start=p_{pid}</code>" if (bun and ap == "APPROVED") else ""
        rows = []
        is_man_p = (prod.get("product_type") or "") == "MANUAL"
        if ap != "REJECTED" and not is_man_p:
            rows.append([make_button("📥 Pakia Stoo (Upload Stock)", f"v:stk:{pid}", "success")])
        if ap == "APPROVED":
            rows.append([
                InlineKeyboardButton(
                    text=("⏸️ Ficha Bidhaa" if is_live else "▶️ Rudisha Live"),
                    callback_data=f"v:ptg:{pid}",
                )
            ])
        if ap != "REJECTED":
            rows.append([InlineKeyboardButton(text="✏️ Rekebisha Bidhaa (Edit)", callback_data=f"v:ped:{pid}")])
        rows.append([InlineKeyboardButton(text="⬅️ Bidhaa Zangu", callback_data="v:prods")])
        await _safe_edit(
            query,
            f"📦 <b>{esc(prod['name_en'])}</b>\n\n"
            "<blockquote>"
            f"💵 <b>Bei:</b> ${esc(prod['price_usdt'])} USDT\n"
            f"🏷️ <b>Aina:</b> <code>{esc(prod.get('product_type') or 'CODE')}</code>\n"
            f"🎟️ <b>Stoo Iliyopo:</b> <b>{prod['stock_count']}</b>\n"
            f"📌 <b>Hali:</b> {st_lbl}{plink}\n\n"
            f"📝 {esc(prod['desc_en'])}"
            "</blockquote>",
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("v:ptg:"):
        try:
            pid = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        new_st = await db.toggle_vendor_product_active(int(v["id"]), pid)
        if new_st is None:
            await query.answer("Bidhaa lazima iidhinishwe kwanza.", show_alert=True)
            return
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings)
        await query.answer("🟢 Live sokoni" if new_st else "⏸️ Imefichwa")
        prod = await db.get_product(pid)
        if prod:
            is_live = bool(prod.get("is_active"))
            is_man_p = (prod.get("product_type") or "") == "MANUAL"
            rows_t = []
            if not is_man_p:
                rows_t.append([make_button("📥 Pakia Stoo (Upload Stock)", f"v:stk:{pid}", "success")])
            rows_t.append([InlineKeyboardButton(text=("⏸️ Ficha Bidhaa" if is_live else "▶️ Rudisha Live"), callback_data=f"v:ptg:{pid}")])
            rows_t.append([InlineKeyboardButton(text="✏️ Rekebisha Bidhaa (Edit)", callback_data=f"v:ped:{pid}")])
            rows_t.append([InlineKeyboardButton(text="⬅️ Bidhaa Zangu", callback_data="v:prods")])
            await _safe_edit(
                query,
                f"📦 <b>{esc(prod['name_en'])}</b> — {'🟢 Live Sokoni' if is_live else '⏸️ Imefichwa'}",
                InlineKeyboardMarkup(rows_t),
            )
        return

    if data.startswith("v:ped:"):
        try:
            pid = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        prod = await db.get_product(pid)
        if not prod or int(prod.get("vendor_id") or 0) != int(v["id"]):
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        set_await(context, "vnd_edit_prod", product_id=pid, vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            f"✏️ <b>Rekebisha: {esc(prod['name_en'])}</b>\n\n"
            "<blockquote>Tuma taarifa mpya kwenye ujumbe MMOJA:\n\n"
            "<code>Jina | Bei (USDT) | Maelezo</code>\n\n"
            f"<b>Sasa:</b>\n<code>{esc(prod['name_en'])} | {esc(prod['price_usdt'])} | {esc(prod['desc_en'])}</code>\n\n"
            "<i>⚠️ Baada ya kurekebisha, bidhaa itasubiri idhini ya Mmiliki tena.</i></blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi", callback_data=f"v:pv:{pid}")]]),
        )
        return

    if data == "v:sales":
        await query.answer()
        sales = await db.list_vendor_sales_history(int(v["id"]), limit=12)
        if not sales:
            body_s = "<i>Bado huna mauzo yaliyokamilika.</i>"
        else:
            lines_s = []
            for s in sales:
                esc_tag = "⏳ Escrow" if (s.get("fulfillment_mode") == "MANUAL" and int(s.get("escrow_released") or 0) == 0) else "✅"
                lines_s.append(f"• {esc_tag} <code>#{esc(s['order_code'])}</code> {esc(s['product_name_snapshot'][:22])} — <b>+${s['net_usdt']:.2f}</b>")
            body_s = "\n".join(lines_s)
        await _safe_edit(
            query,
            f"📊 <b>Historia ya Mauzo — {esc(v['shop_name'])}</b>\n\n<blockquote>{body_s}</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Duka Langu", callback_data="v:home")]]),
        )
        return

    if data.startswith("v:stk:"):
        try:
            pid = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        prod = await db.get_product(pid)
        if not prod or int(prod.get("vendor_id") or 0) != int(v["id"]):
            await query.answer("Product not found.", show_alert=True)
            return
        if prod.get("approval_status") == "REJECTED" or (prod.get("product_type") or "") == "MANUAL":
            await query.answer("Bidhaa hii hairuhusu kupakia stoo.", show_alert=True)
            return
        await query.answer()
        set_await(context, "vnd_stock", product_id=pid, vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            f"📥 <b>Pakia Stoo — {esc(prod['name_en'])}</b>\n\n"
            "<blockquote>Tuma stoo yako sasa hivi:\n"
            "• <b>Maandishi / Codes / LPA:</b> mstari mmoja = bidhaa 1\n"
            "• <b>Picha ya QR:</b> tuma picha moja kwa moja\n"
            "• <b>Faili (.hc/.npvt/.ovpn/.pdf/.zip):</b> tuma document\n\n"
            "Ukimaliza bonyeza <b>✅ Nimemaliza</b>.</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="✅ Nimemaliza", callback_data=f"v:pv:{pid}")]]),
        )
        return


    if data in ("v:guide", "v:guide:sw", "v:guide:en", "v:guide:txt"):
        v_chk = await db.get_vendor_by_user(user.id)
        if not v_chk or str(v_chk.get("status") or "").upper() != "ACTIVE":
            await query.answer(
                "⛔ Mwongozo huu ni kwa wauzaji walioidhinishwa pekee / Approved vendors only.",
                show_alert=True,
            )
            return

        if data == "v:guide:txt":
            from pathlib import Path as _VPath
            v_chat = query.message.chat_id if query.message else user.id
            v_file = None
            for cand in (
                _VPath("/app/host_src/MWONGOZO_VENDOR_SW_EN.txt"),
                _VPath("/app/MWONGOZO_VENDOR_SW_EN.txt"),
                _VPath("MWONGOZO_VENDOR_SW_EN.txt"),
            ):
                if cand.is_file():
                    v_file = cand
                    break
            if v_file is None:
                await query.answer("⚠️ Faili la mwongozo halijapatikana.", show_alert=True)
                return
            await query.answer("📄 Inatuma faili la mwongozo...")
            try:
                with open(v_file, "rb") as _vf:
                    await context.bot.send_document(
                        chat_id=v_chat,
                        document=_vf,
                        filename="MWONGOZO_VENDOR_SW_EN.txt",
                        caption="📖 <b>Vendor Guide (SW &amp; EN)</b> — Jinsi ya kuweka bidhaa &amp; stoo.",
                        parse_mode=ParseMode.HTML,
                    )
            except TelegramError:
                pass
            return

        await query.answer()
        if data == "v:guide:sw":
            g_lang = "sw"
        elif data == "v:guide:en":
            g_lang = "en"
        else:
            g_lang = await db.get_user_lang(user.id)

        if g_lang == "sw":
            guide_txt = (
                "📖 <b>Mwongozo wa Vendor — Jinsi ya Kuweka Bidhaa</b>\n\n"
                "<blockquote>"
                "<b>1️⃣ Kuongeza Bidhaa (<code>➕ Ongeza Bidhaa</code>)</b>\n"
                "Tuma ujumbe MMOJA kwa mpangilio huu:\n"
                "<code>Jina | Bei_USDT | Maelezo | Aina</code>\n"
                "• <code>CODE</code>: Maandishi / keys / codes (mstari 1 = kipande 1)\n"
                "• <code>FILE</code>: Mafaili ya kupakua (faili 1 = kipande 1)\n"
                "• <code>ESIM</code>: Picha ya QR au LPA string\n"
                "• <code>MANUAL</code>: Huduma / delivery ya mkono\n\n"
                "<b>2️⃣ Kupakia Stoo (<code>📦 Bidhaa &amp; Stoo</code> → <code>📥 Pakia Stoo</code>)</b>\n"
                "• <b>Codes / Text:</b> Tuma ujumbe — mstari 1 = kipande 1.\n"
                "• <b>Picha ya QR:</b> Tuma picha moja kwa moja (usitume kama file).\n"
                "• <b>Mafaili:</b> Tuma kama Document / File (faili 1 = kipande 1).\n"
                "• Nakala zinazojirudia hurukwa kiotomatiki. Ukimaliza bonyeza <b>✅ Nimemaliza</b>.\n\n"
                "<b>3️⃣ Kusimamia Bidhaa</b>\n"
                "• Tumia <b>✏️ Rekebisha Bidhaa</b> kuhariri maelezo/bei, au ficha/rudisha bidhaa muda wowote."
                "</blockquote>"
            )
            sw_btn = InlineKeyboardButton(text="🇬🇧 Read in English", callback_data="v:guide:en")
            dl_btn = InlineKeyboardButton(text="📄 Pakua (.txt)", callback_data="v:guide:txt")
            bk_btn = InlineKeyboardButton(text="⬅️ Rudi Duka Langu", callback_data="v:home")
        else:
            guide_txt = (
                "📖 <b>Vendor Guide — How to Add Products &amp; Stock</b>\n\n"
                "<blockquote>"
                "<b>1️⃣ Add a Product (<code>➕ Ongeza Bidhaa</code>)</b>\n"
                "Send ONE message in this format:\n"
                "<code>Name | Price_USDT | Description | Type</code>\n"
                "• <code>CODE</code>: Text / keys / codes (1 line = 1 item)\n"
                "• <code>FILE</code>: Downloadable files (1 file = 1 item)\n"
                "• <code>ESIM</code>: QR photo or LPA string\n"
                "• <code>MANUAL</code>: Service / manual delivery\n\n"
                "<b>2️⃣ Upload Stock (<code>📦 Bidhaa &amp; Stoo</code> → <code>📥 Pakia Stoo</code>)</b>\n"
                "• <b>Codes / Text:</b> Send a text message — 1 line = 1 item.\n"
                "• <b>QR Photo:</b> Send as a normal photo (not a document).\n"
                "• <b>Files:</b> Send as Document / File (1 file = 1 item).\n"
                "• Duplicate items are skipped automatically. Tap <b>✅ Nimemaliza</b> when done.\n\n"
                "<b>3️⃣ Manage Listings</b>\n"
                "• Use <b>✏️ Rekebisha Bidhaa</b> to edit details/price, or toggle visibility anytime."
                "</blockquote>"
            )
            sw_btn = InlineKeyboardButton(text="🇹🇿 Soma kwa Kiswahili", callback_data="v:guide:sw")
            dl_btn = InlineKeyboardButton(text="📄 Download (.txt)", callback_data="v:guide:txt")
            bk_btn = InlineKeyboardButton(text="⬅️ Back to My Shop", callback_data="v:home")

        await _safe_edit(query, guide_txt, InlineKeyboardMarkup([[sw_btn, dl_btn], [bk_btn]]))
        return

    if data == "v:dlvs":
        await query.answer()
        man_ords = await db.list_vendor_manual_orders(int(v["id"]), limit=15)
        todo = [o for o in man_ords if not o.get("vendor_delivered_at") and int(o.get("escrow_released") or 0) == 0]
        if not todo:
            await _safe_edit(
                query,
                "🚚 <b>Oda za Delivery</b>\n\n<blockquote>Hakuna oda inayosubiri delivery kwa sasa ✅</blockquote>",
                InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Duka Langu", callback_data="v:home")]]),
            )
            return
        rows_d = [
            [
                InlineKeyboardButton(
                    text=f"📦 #{o['order_code']} · {o['product_name_snapshot'][:24]}",
                    callback_data=f"v:dlv:{o['id']}",
                )
            ]
            for o in todo[:12]
        ]
        rows_d.append([InlineKeyboardButton(text="⬅️ Duka Langu", callback_data="v:home")])
        await _safe_edit(
            query,
            f"🚚 <b>Chagua Oda ya Kutuma Bidhaa ({len(todo)})</b>\n\n"
            "<blockquote>Bonyeza oda hapa chini kutuma bidhaa/huduma kwa mteja:</blockquote>",
            InlineKeyboardMarkup(rows_d),
        )
        return

    if data.startswith("v:dlv:"):
        try:
            oid = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        target = await db.get_vendor_manual_order(oid, int(v["id"]))
        if not target or int(target.get("escrow_released") or 0) != 0:
            await query.answer("Oda haipo, ina mgogoro, au tayari imekamilika.", show_alert=True)
            return
        await query.answer()
        set_await(context, "vnd_deliver", order_id=oid, vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            f"🚚 <b>Tuma Bidhaa — Oda #{esc(target['order_code'])}</b>\n\n"
            f"<blockquote>📦 <b>Bidhaa:</b> {esc(target['product_name_snapshot'])}\n"
            "Tuma ujumbe/maelezo, picha, au faili la bidhaa hapa chini sasa hivi. "
            "Bot itamfikishia mteja moja kwa moja bila kufichua contacts za mteja.</blockquote>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton(text="💬 Chat na Mteja", callback_data=f"och:open:{oid}")],
                [InlineKeyboardButton(text="❌ Ghairi", callback_data="v:home")],
            ]),
        )
        return

    if data == "v:wd":
        bal = _units_floor(v["balance_units"])
        if bal < Decimal("1.00"):
            await query.answer(f"Salio la chini kutoa ni $1.00 USDT (una ${bal:.2f}).", show_alert=True)
            return
        await query.answer()
        set_await(context, "vnd_withdraw", vendor_id=int(v["id"]))
        await _safe_edit(
            query,
            f"💸 <b>Omba Malipo (Withdraw)</b>\n\n"
            f"<blockquote>💰 <b>Salio Lako:</b> <b>${bal:.2f} USDT</b>\n"
            f"💳 <b>Namba ya Malipo:</b> {esc(v['payout_info'])}\n\n"
            "Andika kiasi unachotaka kutoa kwa USDT (mfano <code>5.00</code> au <code>all</code>):</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Ghairi", callback_data="v:home")]]),
        )
        return

    await query.answer()


async def handle_vendor_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    """Handle vendor text/photo/document inputs from input_router."""
    db, settings = _deps(context)
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    kind = state.get("type")
    raw = (msg.text or "").strip()

    if kind == "vnd_apply":
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 4 or not parts[0] or not parts[3]:
            await msg.reply_text(
                "⚠️ Muundo si sahihi. Tuma sehemu 4 zilizotenganishwa kwa <code>|</code>:\n"
                "<code>Jina la Duka | Kategoria | Maelezo | Namba ya Malipo</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        v = await db.apply_vendor(user.id, parts[0], parts[1], parts[2], parts[3], commission_pct=10)
        clear_await(context)
        if not v:
            await msg.reply_text("ℹ️ Tayari una duka au ombi linalosubiri idhini.")
            return
        await msg.reply_text(
            f"✅ <b>Ombi la Duka '{esc(v['shop_name'])}' Limetumwa!</b>\n"
            "Utapokea ujumbe mara tu Mmiliki atakapoidhinisha.",
            parse_mode=ParseMode.HTML,
        )
        alert = (
            "🏪 <b>Ombi Jipya la Kufungua Duka (Vendor)</b>\n\n"
            "<blockquote>"
            f"🏷️ <b>Duka:</b> {esc(v['shop_name'])}\n"
            f"👤 <b>Mwombaji:</b> {esc(user.full_name)} (<code>{user.id}</code>)\n"
            f"🌍 <b>Kategoria:</b> {esc(v['category'])}\n"
            f"📝 <b>Maelezo:</b> {esc(v['description'])}\n"
            f"💳 <b>Malipo:</b> {esc(v['payout_info'])}\n"
            f"🤝 <b>Kamisheni:</b> {v['commission_pct']}%"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [
                make_button("✅ Kubali Duka (10%)", f"va:sh:ok:{v['id']}", "success"),
                make_button("❌ Kataa", f"va:sh:no:{v['id']}", "danger"),
            ]
        ])
        for aid in settings.admin_ids:
            try:
                await context.bot.send_message(chat_id=aid, text=alert, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
        return

    if kind == "vnd_add_prod":
        vid = int(state.get("vendor_id") or 0)
        v = await db.get_vendor(vid)
        if not v or int(v["user_id"]) != user.id or v["status"] != "ACTIVE":
            clear_await(context)
            return
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 3 or not parts[0]:
            await msg.reply_text(
                "⚠️ Muundo si sahihi. Tuma:\n<code>Jina | Bei USDT | Maelezo | Aina (CODE/FILE/ESIM/MANUAL)</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            price = Decimal(parts[1].replace(",", "."))
            if not price.is_finite() or price <= 0 or price > Decimal("10000"):
                raise InvalidOperation()
        except InvalidOperation:
            await msg.reply_text("⚠️ Bei si sahihi. Weka namba ya USDT (mfano <code>3.50</code>).", parse_mode=ParseMode.HTML)
            return
        if len(parts) >= 4 and parts[3]:
            ptype = parse_type(parts[3])
            if ptype not in ("CODE", "FILE", "ESIM", "MANUAL"):
                await msg.reply_text(
                    "⚠️ Aina ya bidhaa haitambuliki. Tumia moja kati ya: <code>CODE</code>, <code>FILE</code>, <code>ESIM</code>, au <code>MANUAL</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
        else:
            ptype = "CODE"
        pid = await db.add_vendor_product(
            vendor_id=vid,
            name_en=parts[0],
            name_sw=parts[0],
            desc_en=parts[2],
            desc_sw=parts[2],
            price_usdt=price,
            category=v["shop_name"][:40],
            product_type=ptype,
        )
        clear_await(context)
        if ptype == "MANUAL":
            await msg.reply_text(
                f"✅ <b>Huduma '{esc(parts[0])}' Imetumwa kwa Idhini!</b>\n"
                "Mmiliki akipitisha, utapokea oda za delivery hapa hapa kwenye bot.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await msg.reply_text(
                f"✅ <b>Bidhaa '{esc(parts[0])}' Imetumwa kwa Idhini!</b>\n"
                "Unaweza kupakia stoo sasa hivi ukisubiri Mmiliki aipitishe.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="📥 Pakia Stoo Sasa", callback_data=f"v:stk:{pid}")]]),
            )
        alert = (
            "📦 <b>Bidhaa Mpya ya Mpangaji Inasubiri Idhini</b>\n\n"
            "<blockquote>"
            f"🏪 <b>Duka:</b> {esc(v['shop_name'])} (<code>{user.id}</code>)\n"
            f"📦 <b>Bidhaa:</b> {esc(parts[0])} (#{pid})\n"
            f"💵 <b>Bei:</b> ${price:.2f} USDT · 🏷️ <code>{ptype}</code>\n"
            f"📝 <b>Maelezo:</b> {esc(parts[2])}"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [
                make_button("✅ Pitisha Bidhaa", f"va:pr:ok:{pid}", "success"),
                make_button("❌ Kataa", f"va:pr:no:{pid}", "danger"),
            ]
        ])
        for aid in settings.admin_ids:
            try:
                await context.bot.send_message(chat_id=aid, text=alert, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
        return

    if kind == "vnd_edit_prod":
        pid = int(state.get("product_id") or 0)
        vid = int(state.get("vendor_id") or 0)
        v = await db.get_vendor(vid)
        prod = await db.get_product(pid)
        if (
            not v or int(v["user_id"]) != user.id or v["status"] != "ACTIVE"
            or not prod or int(prod.get("vendor_id") or 0) != vid
        ):
            clear_await(context)
            return
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 3 or not parts[0]:
            await msg.reply_text(
                "⚠️ Muundo si sahihi. Tuma:\n<code>Jina | Bei USDT | Maelezo</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            price = Decimal(parts[1].replace(",", "."))
            if not price.is_finite() or price <= 0 or price > Decimal("10000"):
                raise InvalidOperation()
        except InvalidOperation:
            await msg.reply_text("⚠️ Bei si sahihi (mfano <code>3.50</code>).", parse_mode=ParseMode.HTML)
            return
        updated = await db.update_vendor_product(vid, pid, parts[0], price, parts[2])
        clear_await(context)
        if not updated:
            await msg.reply_text("⚠️ Bidhaa haikupatikana.")
            return
        await msg.reply_text(
            f"✅ <b>'{esc(parts[0])}' Imerekebishwa!</b>\nInasubiri idhini ya Mmiliki tena.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Bidhaa Zangu", callback_data="v:prods")]]),
        )
        alert = (
            "✏️ <b>Bidhaa Imerekebishwa — Inasubiri Idhini</b>\n\n<blockquote>"
            f"🏪 <b>Duka:</b> {esc(v['shop_name'])}\n"
            f"📦 <b>Bidhaa:</b> {esc(parts[0])} (#{pid})\n"
            f"💵 <b>Bei:</b> ${price:.2f} USDT\n"
            f"📝 {esc(parts[2])}</blockquote>"
        )
        kb = InlineKeyboardMarkup([[
            make_button("✅ Pitisha Bidhaa", f"va:pr:ok:{pid}", "success"),
            make_button("❌ Kataa", f"va:pr:no:{pid}", "danger"),
        ]])
        for aid in settings.admin_ids:
            try:
                await context.bot.send_message(chat_id=aid, text=alert, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
        return

    if kind == "vnd_stock":
        pid = int(state.get("product_id") or 0)
        vid = int(state.get("vendor_id") or 0)
        v_chk = await db.get_vendor(vid)
        prod = await db.get_product(pid)
        if (
            not v_chk
            or int(v_chk["user_id"]) != user.id
            or v_chk["status"] != "ACTIVE"
            or not prod
            or int(prod.get("vendor_id") or 0) != vid
            or prod.get("approval_status") == "REJECTED"
            or (prod.get("product_type") or "") == "MANUAL"
        ):
            clear_await(context)
            return
        done_kb = InlineKeyboardMarkup([[InlineKeyboardButton(text="✅ Nimemaliza", callback_data=f"v:pv:{pid}")]])
        if msg.photo:
            ph = msg.photo[-1]
            row_id = await db.add_qr_photo(pid, ph.file_id, msg.caption or "", user.id, unique_id=ph.file_unique_id)
            txt = "✅ Picha ya QR imeongezwa kwenye stoo!" if row_id else "⚠️ Picha hii tayari ipo kwenye stoo."
            await msg.reply_text(txt, reply_markup=done_kb)
            return
        if msg.document:
            doc = msg.document
            row_id = await db.add_qr_file(
                pid, doc.file_id, doc.file_name or "file", msg.caption or "", user.id, unique_id=doc.file_unique_id
            )
            txt = f"✅ Faili <code>{esc(doc.file_name or 'file')}</code> limeongezwa kwenye stoo!" if row_id else "⚠️ Faili hili tayari lipo."
            await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=done_kb)
            return
        if raw:
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            if len(lines) > 500:
                await msg.reply_text("⚠️ Tuma mistari isiyozidi 500 kwa ujumbe mmoja.", reply_markup=done_kb)
                return
            added, skipped, _ = await db.add_qr_texts_bulk(pid, lines, added_by=user.id, valid_days=settings.redeem_valid_days)
            await msg.reply_text(
                f"✅ Zimeongezwa: <b>{added}</b> | Zimerukwa (nakala): <b>{skipped}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=done_kb,
            )
            return
        await msg.reply_text("⚠️ Tuma maandishi/code, picha ya QR, au faili.", reply_markup=done_kb)
        return

    if kind == "vnd_cp_add":
        vid_c = int(state.get("vendor_id") or 0)
        v_obj = await db.get_vendor(vid_c)
        if not v_obj or int(v_obj["user_id"]) != user.id or v_obj["status"] != "ACTIVE":
            clear_await(context)
            return
        parts_c = [x.strip() for x in raw.split("|")]
        if len(parts_c) < 3:
            await msg.reply_text(
                "⚠️ Format: <code>CODE | PERCENT | 20 | 50 | 7</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        code_c = "".join(ch for ch in parts_c[0].upper() if ch.isalnum() or ch in ("-", "_"))[:20]
        dtype_c = parts_c[1].upper()
        if dtype_c in ("%", "PCT"):
            dtype_c = "PERCENT"
        elif dtype_c in ("$", "USD", "USDT"):
            dtype_c = "FIXED"
        if len(parts_c) >= 4 and parts_c[3] and not parts_c[3].isdigit():
            await msg.reply_text("⚠️ MAX_USES lazima iwe namba kamili (mfano <code>50</code> au <code>0</code>).", parse_mode=ParseMode.HTML)
            return
        if len(parts_c) >= 5 and parts_c[4] and not parts_c[4].isdigit():
            await msg.reply_text("⚠️ SIKU lazima iwe namba kamili (mfano <code>7</code> au <code>0</code>).", parse_mode=ParseMode.HTML)
            return
        try:
            from decimal import Decimal as _VD
            val_c = _VD(parts_c[2].replace(",", "."))
            max_u = int(parts_c[3]) if len(parts_c) >= 4 and parts_c[3] else 0
            days_v = int(parts_c[4]) if len(parts_c) >= 5 and parts_c[4] else 0
        except Exception:  # noqa: BLE001
            await msg.reply_text("⚠️ Thamani si sahihi. Mfano: <code>OFA20 | PERCENT | 20 | 50 | 7</code>", parse_mode=ParseMode.HTML)
            return
        if len(code_c) < 3 or dtype_c not in ("PERCENT", "FIXED") or not val_c.is_finite() or val_c <= 0 or (dtype_c == "FIXED" and val_c > _VD("10000")):
            await msg.reply_text("⚠️ Code iwe na herufi 3+, aina PERCENT au FIXED, na thamani sahihi > 0.", parse_mode=ParseMode.HTML)
            return
        if dtype_c == "PERCENT" and val_c > _VD("80"):
            await msg.reply_text("⚠️ Punguzo la asilimia kwa vendor mwisho ni 80%.", parse_mode=ParseMode.HTML)
            return
        new_cid = await db.create_coupon(code_c, dtype_c, val_c, max_uses=max_u, valid_days=days_v, vendor_id=vid_c)
        if new_cid is None:
            await msg.reply_text(f"⚠️ Code <code>{esc(code_c)}</code> tayari inatumika — chagua jina lingine.", parse_mode=ParseMode.HTML)
            return
        clear_await(context)
        u_lang = await db.get_user_lang(user.id)
        txt, kb = await _render_vendor_coupons(db, vid_c, u_lang)
        await msg.reply_text(f"✅ Kuponi <code>{esc(code_c)}</code> imeundwa!\n\n" + txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if kind == "vnd_deliver":
        oid = int(state.get("order_id") or 0)
        vid = int(state.get("vendor_id") or 0)
        v = await db.get_vendor(vid)
        if not v or int(v["user_id"]) != user.id or v["status"] != "ACTIVE":
            clear_await(context)
            return
        target = await db.get_vendor_manual_order(oid, vid)
        if not target or int(target.get("escrow_released") or 0) != 0:
            clear_await(context)
            await msg.reply_text("⚠️ Oda haipo, ina mgogoro, au tayari imekamilika.")
            return
        has_media_chk = bool(msg.document or msg.photo or getattr(msg, "video", None) or getattr(msg, "voice", None))
        if not has_media_chk and not raw:
            await msg.reply_text("⚠️ Tuma maelezo, picha, au faili la bidhaa (au bonyeza Ghairi).")
            return
        note_s = raw or (msg.caption or "").strip() or (msg.document.file_name if msg.document else "Delivery sent")
        buyer_chat = int(target["chat_id"])
        buyer_uid = int(target["user_id"])
        short_hdr = (
            f"📦 <b>Bidhaa Yako Imetumwa — Oda #{_esc_capped(target['order_code'], 40)}</b>\n"
            f"🏪 <b>Duka:</b> {_esc_capped(target['shop_name'], 80)}\n"
            f"🛍️ <b>Bidhaa:</b> {_esc_capped(target['product_name_snapshot'], 140)}"
        )
        tail_msg = "<i>Thibitisha kama umepokea vizuri (au ripoti tatizo; ikipita saa 24 bila tatizo, malipo ya muuzaji yatafunguliwa):</i>"
        note_html = _esc_capped(note_s, 2500) if note_s else ""
        full_body = short_hdr + (f"\n\n{note_html}" if note_html else "") + f"\n\n{tail_msg}"
        b_kb = InlineKeyboardMarkup([
            [
                make_button("✅ Nimepokea, Iko Sawa", f"vc:ok:{oid}", "success"),
                make_button("⚠️ Nina Tatizo", f"vc:bad:{oid}", "danger"),
            ]
        ])
        sent_ok = False
        try:
            has_media = bool(msg.document or msg.photo or getattr(msg, "video", None) or getattr(msg, "voice", None))
            if has_media:
                fit_cap = len(full_body) <= 1024
                cap_send = full_body if fit_cap else short_hdr
                kb_media = b_kb if fit_cap else None
                if msg.document:
                    await context.bot.send_document(
                        chat_id=buyer_chat, document=msg.document.file_id,
                        caption=cap_send, parse_mode=ParseMode.HTML, reply_markup=kb_media,
                    )
                elif msg.photo:
                    await context.bot.send_photo(
                        chat_id=buyer_chat, photo=msg.photo[-1].file_id,
                        caption=cap_send, parse_mode=ParseMode.HTML, reply_markup=kb_media,
                    )
                elif getattr(msg, "video", None):
                    await context.bot.send_video(
                        chat_id=buyer_chat, video=msg.video.file_id,
                        caption=cap_send, parse_mode=ParseMode.HTML, reply_markup=kb_media,
                    )
                else:
                    await context.bot.send_voice(
                        chat_id=buyer_chat, voice=msg.voice.file_id,
                        caption=cap_send, parse_mode=ParseMode.HTML, reply_markup=kb_media,
                    )
                if not fit_cap:
                    follow_txt = (f"{note_html}\n\n{tail_msg}" if note_html else tail_msg)
                    await context.bot.send_message(
                        chat_id=buyer_chat, text=follow_txt, parse_mode=ParseMode.HTML, reply_markup=b_kb,
                    )
            else:
                await context.bot.send_message(
                    chat_id=buyer_chat, text=full_body, parse_mode=ParseMode.HTML, reply_markup=b_kb,
                )
            sent_ok = True
        except TelegramError as exc:
            logger.warning("Failed delivering manual vendor order %s to buyer %s: %s", oid, buyer_uid, exc)
        clear_await(context)
        if sent_ok:
            res = await db.mark_vendor_order_delivered(oid, user.id, note_s)
            if not res:
                await msg.reply_text("⚠️ Ujumbe umetumwa lakini hali ya oda ilishabadilika.")
                return
            await msg.reply_text(
                f"✅ <b>Bidhaa ya Oda #{esc(res['order_code'])} Imetumwa kwa Mteja!</b>\n"
                "Salio lipo Escrow hadi mteja athibitishe au zipite saa 24.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await msg.reply_text("⚠️ Imeshindwa kumfikia mteja moja kwa moja (Escrow haijaanza kuhesabu saa 24); wasiliana na Mmiliki.")
        return

    if kind == "vnd_withdraw":
        vid = int(state.get("vendor_id") or 0)
        v = await db.get_vendor(vid)
        if not v or int(v["user_id"]) != user.id or v["status"] != "ACTIVE":
            clear_await(context)
            return
        bal = _units_floor(v["balance_units"])
        try:
            req_amt = bal if raw.lower() in ("all", "yote") else Decimal(raw.replace(",", ".")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if not req_amt.is_finite() or req_amt < Decimal("1.00") or req_amt > bal:
                raise InvalidOperation()
        except InvalidOperation:
            await msg.reply_text(f"⚠️ Weka kiasi kati ya <code>1.00</code> na <code>{bal:.2f}</code> USDT.", parse_mode=ParseMode.HTML)
            return
        po = await db.request_vendor_payout(vid, req_amt)
        clear_await(context)
        if not po:
            await msg.reply_text("⚠️ Salio halitoshi.")
            return
        await msg.reply_text(
            f"✅ <b>Ombi la Malipo (${po['amount_usdt']:.2f} USDT) Limetumwa!</b>\n"
            f"Mmiliki atakutumia malipo kwenye: <code>{esc(po['payout_info'])}</code>.",
            parse_mode=ParseMode.HTML,
        )
        alert = (
            "💸 <b>Ombi la Malipo la Mpangaji (Vendor Payout)</b>\n\n"
            "<blockquote>"
            f"🏪 <b>Duka:</b> {esc(po['shop_name'])} (<code>{user.id}</code>)\n"
            f"💵 <b>Kiasi:</b> <b>${po['amount_usdt']:.2f} USDT</b>\n"
            f"💳 <b>Tuma Kwenda:</b> <code>{esc(po['payout_info'])}</code>"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [
                make_button("✅ Nimelipa (Mark Paid)", f"va:wd:ok:{po['id']}", "success"),
                make_button("❌ Kataa (Rudisha Salio)", f"va:wd:no:{po['id']}", "danger"),
            ]
        ])
        for aid in settings.admin_ids:
            try:
                await context.bot.send_message(chat_id=aid, text=alert, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
        return


# ==============================================================================
# OWNER MARKETPLACE CONTROL PANEL (va:*)
# ==============================================================================
async def _render_va_shops(db: Database) -> tuple[str, InlineKeyboardMarkup]:
    vendors = await db.list_vendors(limit=25)
    if not vendors:
        return (
            "🏪 <b>Maduka ya Wapangaji</b>\n\n<blockquote>Bado hakuna mpangaji aliyejisajili.</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")]]),
        )
    rows = []
    for v in vendors:
        ic = {"PENDING": "⏳", "ACTIVE": "🟢", "SUSPENDED": "🚫", "REJECTED": "❌"}.get(v["status"], "•")
        rows.append([
            InlineKeyboardButton(
                text=f"{ic} {v['shop_name'][:20]} ({v['commission_pct']}% · ${_fmt_units(v['balance_units'])})",
                callback_data=f"va:sv:{v['id']}",
            )
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")])
    return f"🏪 <b>Maduka Yote ({len(vendors)})</b>", InlineKeyboardMarkup(rows)


async def _render_va_home(db: Database) -> tuple[str, InlineKeyboardMarkup]:
    c = await db.get_marketplace_counts()
    txt = (
        "🏪 <b>Marketplace / Usimamizi wa Wapangaji</b>\n\n"
        "<blockquote>"
        f"⏳ <b>Maombi ya Maduka:</b> <b>{c['pending_shops']}</b>\n"
        f"🟢 <b>Maduka Yaliyo Live:</b> <b>{c['active_shops']}</b>\n"
        f"📦 <b>Bidhaa Zinasubiri Idhini:</b> <b>{c['pending_products']}</b>\n"
        f"💸 <b>Maombi ya Malipo (Withdraw):</b> <b>{c['pending_payouts']}</b>"
        "</blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(text=f"🏪 Maduka ({c['pending_shops']} mpya)", callback_data="va:shops"),
            InlineKeyboardButton(text=f"📦 Bidhaa ({c['pending_products']})", callback_data="va:prods"),
        ],
        [InlineKeyboardButton(text=f"💸 Maombi ya Malipo ({c['pending_payouts']})", callback_data="va:wds")],
        [InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")],
    ])
    return txt, kb


async def vendor_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only Marketplace management callbacks (va:*)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    db, settings = _deps(context)
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Use Marketplace Admin in private chat.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")

    if data == "va:home":
        await query.answer()
        txt, kb = await _render_va_home(db)
        await _safe_edit(query, txt, kb)
        return

    if data == "va:shops":
        await query.answer()
        txt, kb = await _render_va_shops(db)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("va:sv:"):
        vid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        v = await db.get_vendor(vid)
        if not v:
            await query.answer("Vendor not found.", show_alert=True)
            return
        await query.answer()
        rows = []
        if v["status"] == "PENDING":
            rows.append([
                make_button("✅ Kubali Duka", f"va:sh:ok:{vid}", "success"),
                make_button("❌ Kataa", f"va:sh:no:{vid}", "danger"),
            ])
        elif v["status"] == "ACTIVE":
            rows.append([make_button("🚫 Suspend (Kill-Switch)", f"va:sh:sus:{vid}", "danger")])
        elif v["status"] == "SUSPENDED":
            rows.append([make_button("🟢 Re-Activate Duka", f"va:sh:ok:{vid}", "success")])
        rows.append([make_button("🗑️ Delete Vendor", f"va:sh:del:{vid}", "danger")])
        rows.append([InlineKeyboardButton(text="⬅️ Maduka Yote", callback_data="va:shops")])
        await _safe_edit(
            query,
            f"🏪 <b>{esc(v['shop_name'])}</b> (#{vid})\n\n"
            "<blockquote>"
            f"📌 <b>Status:</b> <b>{esc(v['status'])}</b>\n"
            f"👤 <b>User ID:</b> <code>{v['user_id']}</code>\n"
            f"🤝 <b>Kamisheni:</b> {v['commission_pct']}%\n"
            f"💰 <b>Salio:</b> ${_fmt_units(v['balance_units'])} USDT (Jumla: ${_fmt_units(v['total_earned_units'])}, Mauzo: {v['total_sales_count']})\n"
            f"💳 <b>Malipo:</b> {esc(v['payout_info'])}\n"
            f"📝 {esc(v['description'])}"
            "</blockquote>",
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("va:sh:del:") and len(parts) >= 4 and parts[3].isdigit():
        vid = int(parts[3])
        v_obj = await db.get_vendor(vid)
        if not v_obj:
            await query.answer("Vendor not found.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(
            query,
            "⚠️ <b>Thibitisha Kufuta Vendor</b>\n\n"
            f"🏪 <b>Duka:</b> {esc(v_obj['shop_name'])} (#{vid})\n"
            f"👤 <b>User ID:</b> <code>{v_obj['user_id']}</code>\n\n"
            "<i>Hatua hii itafuta duka, bidhaa zake, na stoo zisizouzwa kabisa.</i>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton(text="🗑️ Ndiyo, Futa Kabisa", callback_data=f"va:sh:delok:{vid}")],
                [InlineKeyboardButton(text="⬅️ Ghairi", callback_data=f"va:sv:{vid}")],
            ]),
        )
        return

    if data.startswith("va:sh:delok:") and len(parts) >= 4 and parts[3].isdigit():
        if not await check_tfa_gate(query, user, context):
            return
        vid = int(parts[3])
        try:
            deleted = await db.delete_vendor_permanent(vid)
        except ValueError as exc:
            await query.answer(f"⛔ {str(exc)[:180]}", show_alert=True)
            return
        if not deleted:
            await query.answer("Vendor not found or already deleted.", show_alert=True)
            return
        await record_audit(db, settings, user, "VENDOR_DELETE", f"vid={vid}", deleted.get("shop_name", ""))
        await query.answer("🗑️ Vendor deleted!")
        try:
            await context.bot.send_message(
                chat_id=int(deleted["user_id"]),
                text=f"ℹ️ Duka lako (<b>{esc(deleted['shop_name'])}</b>) limeondolewa na Mmiliki wa jukwaa.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        txt, kb = await _render_va_shops(db)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("va:sh:") and len(parts) >= 4 and parts[3].isdigit():
        if not await check_tfa_gate(query, user, context):
            return
        act, vid = parts[2], int(parts[3])
        st_map = {"ok": "ACTIVE", "no": "REJECTED", "sus": "SUSPENDED"}
        target_st = st_map.get(act)
        if not target_st:
            await query.answer()
            return
        v = await db.set_vendor_status(vid, target_st, user.id)
        if not v:
            await query.answer("Vendor not found.", show_alert=True)
            return
        await record_audit(db, settings, user, f"VENDOR_{target_st}", f"vid={vid}", v["shop_name"])
        await query.answer(f"✅ {v['shop_name']} -> {target_st}")
        note = {
            "ACTIVE": f"🎉 <b>Hongera! Duka lako '{esc(v['shop_name'])}' limekubaliwa!</b>\nTuma /vendor kuongeza bidhaa na kupakia stoo.",
            "REJECTED": f"❌ Ombi la duka '{esc(v['shop_name'])}' halikukubaliwa kwa sasa.",
            "SUSPENDED": f"🚫 Duka lako '{esc(v['shop_name'])}' limesimamishwa kwa muda na Mmiliki.",
        }[target_st]
        try:
            await context.bot.send_message(chat_id=int(v["user_id"]), text=note, parse_mode=ParseMode.HTML, reply_markup=(InlineKeyboardMarkup([[InlineKeyboardButton(text="🏪 Fungua Duka Langu", callback_data="v:home")], [InlineKeyboardButton(text="📖 Mwongozo wa Kuweka Bidhaa / Stock Guide", callback_data="v:guide")]]) if str(target_st).upper() == 'ACTIVE' else None))
        except TelegramError:
            pass
        txt, kb = await _render_va_home(db)
        await _safe_edit(query, txt, kb)
        return

    if data == "va:prods":
        await query.answer()
        items = await db.list_pending_vendor_products(limit=15)
        if not items:
            await _safe_edit(
                query,
                "📦 <b>Bidhaa Zinasubiri Idhini</b>\n\n<blockquote>Hakuna bidhaa inayongoja idhini ✅</blockquote>",
                InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")]]),
            )
            return
        lines, rows = [], []
        for p in items:
            lines.append(f"• <b>{esc(p['name_en'])}</b> (${p['price_usdt']}) — <i>{esc(p['shop_name'])}</i>")
            rows.append([
                make_button(f"✅ Pitisha #{p['id']}", f"va:pr:ok:{p['id']}", "success"),
                make_button(f"❌ Kataa #{p['id']}", f"va:pr:no:{p['id']}", "danger"),
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")])
        await _safe_edit(query, "📦 <b>Bidhaa Zinasubiri Idhini</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>", InlineKeyboardMarkup(rows))
        return

    if data.startswith("va:pr:") and len(parts) >= 4 and parts[3].isdigit():
        if not await check_tfa_gate(query, user, context):
            return
        approve = parts[2] == "ok"
        pid = int(parts[3])
        p = await db.approve_vendor_product(pid, approve=approve)
        if not p:
            await query.answer("Product not found.", show_alert=True)
            return
        await record_audit(db, settings, user, "VENDOR_PROD_APPROVE" if approve else "VENDOR_PROD_REJECT", f"pid={pid}", p["name_en"])
        await query.answer("✅ Imepitishwa!" if approve else "❌ Imekataliwa.")
        v_msg = (
            f"✅ <b>Bidhaa Yako Imepitishwa!</b>\n<b>{esc(p['name_en'])}</b> (${esc(p['price_usdt'])}) sasa ipo live sokoni!"
            if approve
            else f"❌ Bidhaa yako <b>{esc(p['name_en'])}</b> haikupitishwa na Mmiliki."
        )
        try:
            await context.bot.send_message(chat_id=int(p["vendor_user_id"]), text=v_msg, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
        txt, kb = await _render_va_home(db)
        await _safe_edit(query, txt, kb)
        return

    if data == "va:wds":
        await query.answer()
        wds = await db.list_vendor_payouts(status="PENDING", limit=15)
        if not wds:
            await _safe_edit(
                query,
                "💸 <b>Maombi ya Malipo (Withdrawals)</b>\n\n<blockquote>Hakuna ombi la malipo linalosubiri ✅</blockquote>",
                InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")]]),
            )
            return
        lines, rows = [], []
        for w in wds:
            lines.append(f"• <b>{esc(w['shop_name'])}</b>: <b>${w['amount_usdt']:.2f} USDT</b> → <code>{esc(w['payout_info'])}</code>")
            rows.append([
                make_button(f"✅ Lipa #{w['id']} (${w['amount_usdt']:.2f})", f"va:wd:ok:{w['id']}", "success"),
                make_button(f"❌ Kataa #{w['id']}", f"va:wd:no:{w['id']}", "danger"),
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Marketplace", callback_data="va:home")])
        await _safe_edit(query, "💸 <b>Maombi ya Malipo</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>", InlineKeyboardMarkup(rows))
        return

    if data.startswith("va:esc:") and len(parts) >= 4 and parts[3].isdigit():
        if not await check_tfa_gate(query, user, context):
            return
        act_e, oid_e = parts[2], int(parts[3])
        if act_e == "rel":
            rel = await db.release_vendor_escrow_atomic(oid_e, buyer_user_id=None, allow_disputed=True)
            if not rel:
                await query.answer("Escrow already resolved.", show_alert=True)
                return
            await record_audit(db, settings, user, "VENDOR_ESCROW_RELEASE", rel["order_code"], f"+${rel['released_usdt']:.2f}")
            await query.answer("✅ Escrow released to vendor.")
            try:
                await context.bot.send_message(
                    chat_id=rel["vendor_user_id"],
                    text=f"✅ <b>Mmiliki Amefungua Escrow — Oda #{esc(rel['order_code'])}</b>\n<b>+${rel['released_usdt']:.2f} USDT</b> imeongezwa kwenye Salio Available.",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
            await _safe_edit(query, f"✅ Escrow ya Oda <code>#{esc(rel['order_code'])}</code> (${rel['released_usdt']:.2f}) imefunguliwa kwa muuzaji.")
            return
        if act_e == "ref":
            ref = await db.refund_disputed_vendor_order_atomic(oid_e, default_tzs_rate=settings.usdt_to_tzs_rate)
            if not ref:
                await query.answer("Escrow already resolved.", show_alert=True)
                return
            await record_audit(db, settings, user, "VENDOR_DISPUTE_REFUND", ref["order_code"], f"+${ref['refund_usdt']:.2f}")
            await query.answer("💸 Refunded to buyer Wallet.")
            try:
                await context.bot.send_message(
                    chat_id=ref["buyer_chat_id"],
                    text=f"💸 <b>Malipo Yamerudishwa Wallet — Oda #{esc(ref['order_code'])}</b>\n<b>+${ref['refund_usdt']:.2f} USDT</b> (Salio jipya: <b>${ref['new_balance_usdt']:.2f} USDT</b>).",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
            try:
                await context.bot.send_message(
                    chat_id=ref["vendor_user_id"],
                    text=f"⚠️ <b>Mgogoro wa Oda #{esc(ref['order_code'])}:</b> Mmiliki amerudisha pesa kwa mteja na kuondoa salio la Escrow.",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
            await _safe_edit(query, f"💸 Oda <code>#{esc(ref['order_code'])}</code> imerudishiwa mteja (${ref['refund_usdt']:.2f} Wallet) na Escrow kufutwa.")
            return

    if data.startswith("va:wd:") and len(parts) >= 4 and parts[3].isdigit():
        if not await check_tfa_gate(query, user, context):
            return
        approve = parts[2] == "ok"
        wid = int(parts[3])
        res = await db.resolve_vendor_payout(wid, approve=approve, admin_id=user.id)
        if not res:
            await query.answer("Payout already processed.", show_alert=True)
            return
        await record_audit(db, settings, user, "VENDOR_PAYOUT_PAID" if approve else "VENDOR_PAYOUT_REJECT", f"wid={wid}", f"${res['amount_usdt']:.2f}")
        await query.answer("✅ Imekamilika!" if approve else "❌ Imekataliwa (salio limerudishwa).")
        v_msg = (
            f"✅ <b>Malipo Yako Yametumwa!</b>\nKiasi: <b>${res['amount_usdt']:.2f} USDT</b> → <code>{esc(res['payout_info'])}</code>"
            if approve
            else f"❌ Ombi lako la malipo (${res['amount_usdt']:.2f} USDT) limekataliwa na salio limerudishwa kwenye akaunti ya duka lako."
        )
        try:
            await context.bot.send_message(chat_id=int(res["user_id"]), text=v_msg, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
        txt, kb = await _render_va_home(db)
        await _safe_edit(query, txt, kb)
        return

    await query.answer()


async def vendor_buyer_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles vc:ok:<oid> and vc:bad:<oid> buyer confirmation for manual vendor deliveries."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    db, settings = _deps(context)
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 2 else ""
    try:
        oid = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        oid = 0
    if oid <= 0 or act not in ("ok", "bad"):
        await query.answer()
        return

    if act == "ok":
        rel = await db.release_vendor_escrow_atomic(oid, buyer_user_id=user.id)
        if not rel:
            await query.answer("Tayari imethibitishwa au imefunguliwa.", show_alert=True)
            return
        await query.answer("✅ Asante kwa kuthibitisha!")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
            await context.bot.send_message(
                chat_id=user.id,
                text=f"✅ <b>Asante!</b> Umehakikisha oda <code>#{esc(rel['order_code'])}</code> imefika salama.",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        try:
            await context.bot.send_message(
                chat_id=rel["vendor_user_id"],
                text=(
                    f"✅ <b>Mteja Amethibitisha — Oda #{esc(rel['order_code'])}</b>\n"
                    f"<b>+${rel['released_usdt']:.2f} USDT</b> imeingia kwenye Salio Available "
                    f"(Salio jipya: <b>${rel['new_balance_usdt']:.2f} USDT</b>)."
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    # Dispute -> freeze 24h auto-release, open support ticket, and send Owner resolution buttons
    disp = await db.dispute_vendor_manual_order(oid, user.id)
    if not disp:
        await query.answer("Oda tayari imekamilika au mgogoro umeshafunguliwa.", show_alert=True)
        return
    await query.answer("⚠️ Escrow imezuiliwa! Tunafungua msaada...")
    set_await(context, "support_msg")
    await db.add_support_message(user.id, "CUSTOMER", f"[Dispute Manual Delivery] Order #{disp['order_code']} ({disp['shop_name']})")
    res_kb = InlineKeyboardMarkup([
        [
            make_button("✅ Release to Vendor", f"va:esc:rel:{oid}", "success"),
            make_button("💸 Refund Buyer Wallet", f"va:esc:ref:{oid}", "danger"),
        ]
    ])
    for aid in settings.admin_ids:
        try:
            await context.bot.send_message(
                chat_id=aid,
                text=(
                    f"⚠️ <b>Mgogoro wa Manual Delivery (Escrow Imezuiliwa)</b>\n\n"
                    f"<blockquote>🧾 <b>Oda:</b> <code>#{esc(disp['order_code'])}</code>\n"
                    f"🏪 <b>Duka:</b> {esc(disp['shop_name'])}\n"
                    f"👤 <b>Mteja:</b> <code>{user.id}</code></blockquote>\n"
                    "Kagua /inbox kisha chagua uamuzi:"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=res_kb,
            )
        except TelegramError:
            pass
    try:
        await query.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(
            chat_id=user.id,
            text="⚠️ <b>Tiketi Imefunguliwa na Malipo Yamezuiliwa!</b> Elezea tatizo unalopata hapa chini ili Mmiliki akusaidie:",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass
