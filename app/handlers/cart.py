"""Multi-item Shopping Cart handlers (m:cart, cart:*)."""
from __future__ import annotations

import logging

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.locales import esc, t

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE):
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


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
            logger.debug("cart edit failed: %s", exc)


async def render_cart_screen(db: Database, user_id: int, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    view = await db.get_cart_view(user_id, lang=lang)
    items = view["items"]
    if not items:
        txt = (
            "🧺 <b>Kikapu Chako ni Kitupu</b>\n\n"
            "<blockquote>Ongeza bidhaa za kidijitali (eSIM / Code / File) kwenye kikapu "
            "kisha lipia zote kwa mara moja kupitia Wallet!</blockquote>"
            if sw
            else "🧺 <b>Your Cart is Empty</b>\n\n"
            "<blockquote>Add digital items (eSIM / Code / File) to your cart "
            "and check out all at once using your Wallet!</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [make_button("🛒 Fungua Duka" if sw else "🛒 Browse Store", "m:shop", "primary")],
            [InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")],
        ])
        return txt, kb

    lines: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []
    for idx, it in enumerate(items, start=1):
        pid = it["product_id"]
        st_icon = "✅" if it["in_stock"] else "⚠️"
        disc_tag = f" (-{it['discount_pct']}%)" if it.get("discount_pct") else ""
        lines.append(
            f"{idx}. {st_icon} <b>{esc(it['name'][:42])}</b> × {it['quantity']} — "
            f"<b>${it['line_total_usdt']:.2f}</b>{disc_tag}"
        )
        rows.append([
            InlineKeyboardButton(text="➖", callback_data=f"cart:dec:{pid}"),
            InlineKeyboardButton(text=f"{it['name'][:18]} ×{it['quantity']}", callback_data=f"p:v:{pid}"),
            InlineKeyboardButton(text="➕", callback_data=f"cart:inc:{pid}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"cart:rm:{pid}"),
        ])

    sub_s = f"{view['subtotal_usdt']:.2f}"
    wal_s = f"{view['wallet_usdt']:.2f}"
    summary = (
        f"🧾 <b>Jumla ({view['total_qty']} bidhaa):</b> <b>${sub_s} USDT</b>\n"
        f"👛 <b>Salio la Wallet:</b> <b>${wal_s} USDT</b>"
        if sw
        else f"🧾 <b>Total ({view['total_qty']} items):</b> <b>${sub_s} USDT</b>\n"
        f"👛 <b>Wallet Balance:</b> <b>${wal_s} USDT</b>"
    )
    if not view["can_pay_wallet"] and view["short_usdt"] > 0:
        summary += (
            f"\n⚠️ <i>Salio pungufu: <b>${view['short_usdt']:.2f} USDT</b></i>"
            if sw
            else f"\n⚠️ <i>Short by: <b>${view['short_usdt']:.2f} USDT</b></i>"
        )

    txt = (
        f"🧺 <b>{'Kikapu Chako' if sw else 'Your Shopping Cart'}</b>\n\n"
        f"<blockquote>" + "\n".join(lines) + f"\n\n{summary}</blockquote>"
    )

    if view["can_pay_wallet"]:
        rows.append([
            make_button(
                f"💳 Lipia Zote (${sub_s} Wallet)" if sw else f"💳 Checkout All (${sub_s} Wallet)",
                "cart:pay:ask",
                "success",
            )
        ])
    elif view["short_usdt"] > 0:
        rows.append([make_button("➕ Ongeza Salio Wallet" if sw else "➕ Top Up Wallet", "m:wtop", "primary")])
    rows.append([
        InlineKeyboardButton(text="🛒 Endelea Kununua" if sw else "🛒 Keep Shopping", callback_data="m:shop"),
        InlineKeyboardButton(text="🧹 Futa Kikapu" if sw else "🧹 Clear Cart", callback_data="cart:clr:ask"),
    ])
    rows.append([InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")])
    return txt, InlineKeyboardMarkup(rows)


async def cart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer()
        return
    db, settings, verifier = _deps(context)
    lang = await db.get_user_lang(user.id)
    sw = lang == "sw"

    data = query.data
    parts = data.split(":")

    if data == "m:cart":
        await query.answer()
        txt, kb = await render_cart_screen(db, user.id, lang)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("cart:add:") and len(parts) >= 3 and parts[2].isdigit():
        if not settings.is_operator(user.id) and (await db.get_setting("locked", "0")) == "1":
            await query.answer("🔒 Duka limefungwa kwa muda." if sw else "🔒 Store is temporarily locked.", show_alert=True)
            return
        pid = int(parts[2])
        qty = max(1, min(10, int((context.user_data.get("order_qty") or {}).get(pid, 1))))
        res = await db.add_to_cart(user.id, pid, qty=qty)
        if not res.get("ok"):
            err_map = {
                "out_of_stock": "⛔ Stock imeisha kwa sasa." if sw else "⛔ Out of stock right now.",
                "cart_full": "🧺 Kikapu kimejaa (max bidhaa 10)." if sw else "🧺 Cart is full (max 10 items).",
                "ineligible": (
                    "ℹ️ Bidhaa hii inanunuliwa moja kwa moja (haiwezi kuwekwa kikapuni)."
                    if sw
                    else "ℹ️ This product must be purchased directly (not eligible for cart)."
                ),
            }
            await query.answer(err_map.get(str(res.get("error")), "⚠️ Haiwezekani."), show_alert=True)
            return
        await query.answer(
            f"✅ Imeongezwa kikapuni ({res['cart_count']} bidhaa)!" if sw else f"✅ Added to cart ({res['cart_count']} items)!"
        )
        return

    if data.startswith(("cart:inc:", "cart:dec:")) and len(parts) >= 3 and parts[2].isdigit():
        pid = int(parts[2])
        delta = 1 if parts[1] == "inc" else -1
        view = await db.get_cart_view(user.id, lang=lang)
        cur_q = next((int(i["quantity"]) for i in view["items"] if i["product_id"] == pid), 0)
        res = await db.set_cart_qty(user.id, pid, cur_q + delta)
        await query.answer("✅ Imesasishwa" if res.get("ok") else "⚠️ Kikomo cha stock")
        txt, kb = await render_cart_screen(db, user.id, lang)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("cart:rm:") and len(parts) >= 3 and parts[2].isdigit():
        await db.remove_from_cart(user.id, int(parts[2]))
        await query.answer("🗑️ Imeondolewa.")
        txt, kb = await render_cart_screen(db, user.id, lang)
        await _safe_edit(query, txt, kb)
        return

    if data == "cart:clr:ask":
        await query.answer()
        kb = InlineKeyboardMarkup([
            [make_button("🗑️ Ndiyo, Futa Kikapu" if sw else "🗑️ Yes, Clear Cart", "cart:clr:go", "danger")],
            [InlineKeyboardButton(text=("⬅️ Rudi Kikapuni" if sw else "⬅️ Back to Cart"), callback_data="m:cart")],
        ])
        await _safe_edit(
            query,
            "🧹 <b>Thibitisha kufuta bidhaa zote kwenye kikapu?</b>" if sw else "🧹 <b>Clear all items from your cart?</b>",
            kb,
        )
        return

    if data == "cart:clr:go":
        await db.clear_cart(user.id)
        await query.answer("🧹 Kikapu kimefutwa.")
        txt, kb = await render_cart_screen(db, user.id, lang)
        await _safe_edit(query, txt, kb)
        return

    if data == "cart:pay:ask":
        view = await db.get_cart_view(user.id, lang=lang)
        if not view["items"] or not view["can_pay_wallet"]:
            await query.answer("⚠️ Hakiki kikapu na salio lako kwanza.", show_alert=True)
            txt, kb = await render_cart_screen(db, user.id, lang)
            await _safe_edit(query, txt, kb)
            return
        await query.answer()
        sub_s = f"{view['subtotal_usdt']:.2f}"
        kb = InlineKeyboardMarkup([
            [make_button(f"✅ Thibitisha (${sub_s} USDT)" if sw else f"✅ Confirm (${sub_s} USDT)", "cart:pay:go", "success")],
            [InlineKeyboardButton(text=("❌ Ghairi" if sw else "❌ Cancel"), callback_data="m:cart")],
        ])
        await _safe_edit(
            query,
            (
                f"💳 <b>Thibitisha Malipo ya Kikapu</b>\n\n"
                f"<blockquote>Bidhaa: <b>{view['total_qty']}</b>\n"
                f"Jumla: <b>${sub_s} USDT</b> (kutoka Wallet)</blockquote>"
                if sw
                else f"💳 <b>Confirm Cart Checkout</b>\n\n"
                f"<blockquote>Items: <b>{view['total_qty']}</b>\n"
                f"Total: <b>${sub_s} USDT</b> (from Wallet)</blockquote>"
            ),
            kb,
        )
        return

    if data == "cart:pay:go":
        if not settings.is_operator(user.id) and (await db.get_setting("locked", "0")) == "1":
            await query.answer("🔒 Duka limefungwa kwa muda." if sw else "🔒 Store is temporarily locked.", show_alert=True)
            return
        res = await db.cart_checkout_wallet_atomic(user.id, query.message.chat_id if query.message else user.id, lang=lang)
        if not res.get("ok"):
            err = str(res.get("error") or "")
            msg_e = {
                "insufficient_balance": f"⚠️ Salio halitoshi (pungufu ${res.get('short_usdt', '0.00')})." if sw else f"⚠️ Insufficient Wallet balance (short ${res.get('short_usdt', '0.00')}).",
                "out_of_stock": f"⛔ Stock haitoshi: {res.get('product_name', '')}" if sw else f"⛔ Insufficient stock: {res.get('product_name', '')}",
                "country_blocked": f"🚫 Bidhaa haipatikani nchini kwako: {res.get('product_name', '')}" if sw else f"🚫 Not available in your country: {res.get('product_name', '')}",
            }.get(err, "⚠️ Imeshindwa kukamilisha malipo ya kikapu." if sw else "⚠️ Could not complete cart checkout.")
            await query.answer(msg_e[:190], show_alert=True)
            txt, kb = await render_cart_screen(db, user.id, lang)
            await _safe_edit(query, txt, kb)
            return

        await query.answer("✅ Malipo yamekamilika! Tunakutumia bidhaa zako...")
        created = res["orders"]
        order_codes = [f"#{c['order']['order_code']}" for c in created]
        summary_txt = (
            f"✅ <b>Malipo ya Kikapu Yamekamilika!</b>\n\n"
            f"<blockquote>🧾 <b>Oda ({len(created)}):</b> <code>{esc(', '.join(order_codes))}</code>\n"
            f"💰 <b>Imekatwa Wallet:</b> <b>${res['total_usdt']:.2f} USDT</b>\n"
            f"👛 <b>Salio Jipya:</b> <b>${res['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
            "<i>Bidhaa zako zinatumwa hapa chini 👇</i>"
            if sw
            else f"✅ <b>Cart Checkout Complete!</b>\n\n"
            f"<blockquote>🧾 <b>Orders ({len(created)}):</b> <code>{esc(', '.join(order_codes))}</code>\n"
            f"💰 <b>Charged from Wallet:</b> <b>${res['total_usdt']:.2f} USDT</b>\n"
            f"👛 <b>New Wallet Balance:</b> <b>${res['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
            "<i>Your items are being delivered below 👇</i>"
        )
        await _safe_edit(
            query,
            summary_txt,
            InlineKeyboardMarkup([[InlineKeyboardButton(text=t("btn_orders", lang), callback_data="m:orders")]]),
        )
        for entry in created:
            try:
                await verifier.deliver_and_mark(context.bot, entry["order"], entry["qr_items"])
                await verifier._reward_referrer(context.bot, entry["order"])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Cart delivery error for order %s: %s", entry["order"].get("order_code"), exc)
        return

    await query.answer()
