"""VIP Reseller Panel (F10): bulk wallet checkout up to 50x with .txt file delivery & .csv invoices."""
from __future__ import annotations

import csv
import io
import logging
import time
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.guards import send_with_retry
from app.handlers.states import clear_await, set_await
from app.keyboards import cancel_await_kb
from app.locales import esc
from app.pricing import resolve_qty_pricing
from app.verifier import PaymentVerifier

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


def _arg_int(data: str, idx: int) -> int | None:
    try:
        v = int(data.split(":")[idx])
    except (IndexError, ValueError):
        return None
    return v if v > 0 else None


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


async def _render_reseller_home(db: Database, user_id: int, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    vip_pct = await db.get_user_reseller_discount(user_id)
    bal = await db.get_wallet_balance_usdt(user_id)
    orders = await db.get_reseller_orders_export(user_id, limit=200)
    txt = (
        f"👑 <b>{'Paneli ya Wakala (VIP Reseller)' if sw else 'VIP Reseller Panel'}</b>\n\n"
        "<blockquote>"
        f"🏷️ <b>{'Punguzo Lako la VIP' if sw else 'Your VIP Discount'}:</b> <b>-{vip_pct}%</b>\n"
        f"👛 <b>{'Salio la Wallet' if sw else 'Wallet Balance'}:</b> <code>{bal:.2f} USDT</code>\n"
        f"📦 <b>{'Oda Zilizolipwa' if sw else 'Completed Orders'}:</b> {len(orders)}\n\n"
        + (
            "⚡ Nunua bidhaa <b>1 hadi 50 kwa mkupuo</b> kupitia Wallet — bidhaa za maandishi/LPA zinatumwa ndani ya faili 1 safi la <code>.txt</code>!"
            if sw
            else "⚡ Buy <b>1 to 50 items at once</b> via Wallet — text/LPA codes are delivered in a single clean <code>.txt</code> file!"
        )
        + "</blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [make_button("🛒 Nunua kwa Wingi (Bulk 1–50x)" if sw else "🛒 Bulk Purchase (1–50x)", "rsl:shop", "success")],
        [
            InlineKeyboardButton(text=("➕ Ongeza Salio Wallet" if sw else "➕ Top-Up Wallet"), callback_data="m:wtop"),
            InlineKeyboardButton(text=("📥 Pakua Ankara (.csv)" if sw else "📥 Export Invoices (.csv)"), callback_data="rsl:csv"),
        ],
        [InlineKeyboardButton(text=("🏠 Menu Kuu" if sw else "🏠 Main Menu"), callback_data="m:home")],
    ])
    return txt, kb


async def reseller_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/reseller — open VIP Reseller Panel."""
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    db, settings, _ = _deps(context)
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang = rec["lang"]
    if await db.get_user_reseller_discount(user.id) <= 0:
        await msg.reply_text(
            f"👑 Paneli hii ni kwa mawakala wa VIP pekee. Wasiliana na {esc(settings.support_contact)} kuomba akaunti ya VIP."
            if lang == "sw"
            else f"👑 This panel is for VIP Resellers only. Contact {esc(settings.support_contact)} to apply.",
            parse_mode=ParseMode.HTML,
        )
        return
    from app.guards import replace_ui_msg
    txt, kb = await _render_reseller_home(db, user.id, lang)
    sent_r = await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
    await replace_ui_msg(context.bot, context, chat.id, getattr(sent_r, "message_id", None))


async def _render_confirm_bulk(
    db: Database, user_id: int, product: dict, qty: int, lang: str, context: ContextTypes.DEFAULT_TYPE | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    sw = lang == "sw"
    vip_pct = await db.get_user_reseller_discount(user_id)
    fl_p = await db.get_active_flash_pct(int(product["id"]), product.get("category"))
    pr = resolve_qty_pricing(product["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=await db.get_bundle_tiers(), flash_pct=fl_p)
    bal = await db.get_wallet_balance_usdt(user_id)
    pname = product["name_sw"] if sw else product["name_en"]
    enough = bal >= pr.subtotal_usdt
    txt = (
        f"👑 <b>{'Thibitisha Ununuzi wa Wingi' if sw else 'Confirm Bulk Purchase'}</b>\n\n"
        "<blockquote>"
        f"📦 <b>{'Bidhaa' if sw else 'Product'}:</b> {esc(pname)}\n"
        f"🔢 <b>{'Idadi' if sw else 'Quantity'}:</b> <b>{qty}x</b>\n"
        f"🏷️ <b>{'Punguzo' if sw else 'Discount'}:</b> -{pr.effective_pct}% ({pr.source})\n"
        f"💵 <b>{'Jumla ya Malipo' if sw else 'Total Cost'}:</b> <s>{pr.raw_total_usdt:.2f}</s> <b>{pr.subtotal_usdt:.2f} USDT</b>\n"
        f"👛 <b>{'Salio Lako' if sw else 'Your Balance'}:</b> <code>{bal:.2f} USDT</code>"
        "</blockquote>\n"
        + (
            "⚠️ Salio halitoshi. Ongeza salio la Wallet kwanza." if (sw and not enough)
            else ("⚠️ Insufficient balance. Please top up your Wallet first." if not enough else (
                "📄 Bidhaa zitatumwa papo hapo kama faili la <code>.txt</code>." if sw else "📄 Items will be delivered instantly as a <code>.txt</code> file."
            ))
        )
    )
    rows: list[list[InlineKeyboardButton]] = []
    if enough:
        if context is not None and isinstance(getattr(context, "user_data", None), dict):
            context.user_data["rsl_confirm"] = {
                "product_id": int(product["id"]),
                "qty": int(qty),
                "expected_units": int((pr.subtotal_usdt * 10000).to_integral_value(ROUND_HALF_UP)),
                "ts": time.time(),
            }
        rows.append([make_button(f"✅ {'Thibitisha & Lipa' if sw else 'Confirm & Pay'} ({pr.subtotal_usdt:.2f} USDT)", f"rsl:go:{product['id']}:{qty}", "success")])
    else:
        rows.append([InlineKeyboardButton(text=("➕ Ongeza Salio Wallet" if sw else "➕ Top-Up Wallet"), callback_data="m:wtop")])
    rows.append([InlineKeyboardButton(text=("⬅️ Badili Idadi" if sw else "⬅️ Change Qty"), callback_data=f"rsl:p:{product['id']}")])
    return txt, InlineKeyboardMarkup(rows)


async def reseller_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if query.message and query.message.chat.type != "private":
        await query.answer()
        return

    db, settings, verifier = _deps(context)
    rec = await db.upsert_user(user.id, user.username, user.full_name)
    lang = rec["lang"]
    sw = lang == "sw"
    vip_pct = await db.get_user_reseller_discount(user.id)
    if vip_pct <= 0:
        await query.answer("👑 VIP Resellers only." if not sw else "👑 Kwa mawakala wa VIP pekee.", show_alert=True)
        return

    data = query.data or ""
    if not settings.is_operator(user.id) and data.startswith(("rsl:shop", "rsl:p:", "rsl:qc:", "rsl:q:", "rsl:go:")) and (await db.get_setting("locked", "0")) == "1":
        await query.answer("🔒 Duka limefungwa kwa muda / Store temporarily locked.", show_alert=True)
        return

    if data == "m:rsl":
        clear_await(context)
        await query.answer()
        txt, kb = await _render_reseller_home(db, user.id, lang)
        await _safe_edit(query, txt, kb)
        return

    if data == "rsl:shop":
        await query.answer()
        prods = [
            p for p in await db.list_products(include_inactive=False)
            if int(p["stock_count"]) > 0
            and not p.get("vendor_id")
            and not p.get("local_price_only")
            and (p.get("product_type") or "ESIM").upper() not in ("MANUAL", "XUI", "XUI_FILE", "SSH_FILE")
        ]
        if not prods:
            await _safe_edit(query, "😔 Hakuna bidhaa zenye stoo kwa sasa." if sw else "😔 No in-stock products right now.", InlineKeyboardMarkup([[InlineKeyboardButton(text="⬅️ Back", callback_data="m:rsl")]]))
            return
        rows = []
        for p in prods:
            pname = p["name_sw"] if sw else p["name_en"]
            fl_i = await db.get_active_flash_pct(int(p["id"]), p.get("category"))
            pr = resolve_qty_pricing(p["price_usdt"], 1, vip_pct=vip_pct, flash_pct=fl_i)
            rows.append([
                InlineKeyboardButton(
                    text=f"📦 {pname[:28]} • ${pr.unit_usdt:.2f} (✅ {p['stock_count']})",
                    callback_data=f"rsl:p:{p['id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text=("⬅️ Paneli ya Wakala" if sw else "⬅️ Reseller Panel"), callback_data="m:rsl")])
        await _safe_edit(
            query,
            f"🛒 <b>{'Chagua Bidhaa (Bei ya VIP -' + str(vip_pct) + '%)' if sw else 'Select Product (VIP -' + str(vip_pct) + '%)'}</b>",
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("rsl:p:"):
        pid = _arg_int(data, 2)
        prod = await db.get_product(pid) if pid else None
        if (
            not prod or not prod["is_active"] or int(prod["stock_count"]) <= 0
            or prod.get("vendor_id") or prod.get("local_price_only")
            or (prod.get("product_type") or "ESIM").upper() in ("MANUAL", "XUI", "XUI_FILE", "SSH_FILE")
        ):
            await query.answer("Out of stock.", show_alert=True)
            return
        await query.answer()
        stock = int(prod["stock_count"])
        max_q = min(50, stock)
        presets = [q for q in (5, 10, 20, 30, 50) if q <= max_q]
        rows: list[list[InlineKeyboardButton]] = []
        if presets:
            rows.append([InlineKeyboardButton(text=f"{q}x", callback_data=f"rsl:q:{pid}:{q}") for q in presets[:3]])
            if len(presets) > 3:
                rows.append([InlineKeyboardButton(text=f"{q}x", callback_data=f"rsl:q:{pid}:{q}") for q in presets[3:]])
        rows.append([InlineKeyboardButton(text=f"✏️ {'Andika Idadi' if sw else 'Custom Qty'} (1–{max_q})", callback_data=f"rsl:qc:{pid}")])
        rows.append([InlineKeyboardButton(text=("⬅️ Bidhaa" if sw else "⬅️ Products"), callback_data="rsl:shop")])
        pname = prod["name_sw"] if sw else prod["name_en"]
        fl_1 = await db.get_active_flash_pct(int(prod["id"]), prod.get("category"))
        pr1 = resolve_qty_pricing(prod["price_usdt"], 1, vip_pct=vip_pct, flash_pct=fl_1)
        await _safe_edit(
            query,
            f"📦 <b>{esc(pname)}</b>\n\n"
            f"<blockquote>💵 <b>VIP Unit Price:</b> <b>{pr1.unit_usdt:.2f} USDT</b> (-{vip_pct}%)\n"
            f"🎟️ <b>Available Stock:</b> {stock} (max bulk: {max_q})</blockquote>\n"
            + ("Chagua idadi unayotaka kununua:" if sw else "Choose quantity to purchase:"),
            InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("rsl:qc:"):
        pid = _arg_int(data, 2)
        prod = await db.get_product(pid) if pid else None
        if (
            not prod or not prod["is_active"] or int(prod["stock_count"]) <= 0
            or prod.get("vendor_id") or prod.get("local_price_only")
            or (prod.get("product_type") or "ESIM").upper() in ("MANUAL", "XUI", "XUI_FILE", "SSH_FILE")
        ):
            await query.answer("Out of stock.", show_alert=True)
            return
        max_q = min(50, int(prod["stock_count"]))
        await query.answer()
        set_await(context, "reseller_qty", product_id=pid, max_qty=max_q)
        await _safe_edit(
            query,
            f"✏️ <b>{'Weka Idadi' if sw else 'Enter Quantity'}</b>\n\n"
            f"<blockquote>{'Tuma namba kati ya' if sw else 'Send a whole number between'} <code>1</code> {'na' if sw else 'and'} <code>{max_q}</code>:</blockquote>",
            cancel_await_kb(lang),
        )
        return

    if data.startswith("rsl:q:"):
        pid = _arg_int(data, 2)
        qty = _arg_int(data, 3)
        prod = await db.get_product(pid) if pid else None
        if not prod or not prod["is_active"] or prod.get("local_price_only") or not qty or qty > min(50, int(prod["stock_count"])):
            await query.answer("Invalid quantity or stock changed.", show_alert=True)
            return
        from app.handlers.customer import ensure_product_country_access
        chat_id_rq = query.message.chat_id if query.message else user.id
        if not await ensure_product_country_access(
            context, user, chat_id_rq, pid, lang, pending_action="wallet", query=query
        ):
            return
        await query.answer()
        txt, kb = await _render_confirm_bulk(db, user.id, prod, qty, lang, context=context)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("rsl:go:"):
        pid = _arg_int(data, 2)
        qty = _arg_int(data, 3)
        if not pid or not qty:
            await query.answer()
            return
        snap = context.user_data.pop("rsl_confirm", None)
        if (
            not isinstance(snap, dict)
            or int(snap.get("product_id") or 0) != pid
            or int(snap.get("qty") or 0) != qty
            or (time.time() - float(snap.get("ts") or 0)) > 180
        ):
            await query.answer(
                "⚠️ Thibitisho limeisha muda au tayari limetumika. Chagua idadi tena."
                if sw
                else "⚠️ Confirmation expired or already processed. Please select quantity again.",
                show_alert=True,
            )
            return
        exp_u = int(snap["expected_units"]) if snap.get("expected_units") is not None else None
        chat_id = query.message.chat_id if query.message else user.id
        res = await db.reseller_bulk_purchase_atomic(user.id, chat_id, pid, qty, lang=lang, expected_units=exp_u)
        if not res.get("ok"):
            err = res.get("error")
            if err == "insufficient_balance":
                await query.answer(f"⚠️ Balance low (need {res['needed_usdt']:.2f} USDT).", show_alert=True)
            elif err == "price_changed":
                await query.answer(f"⚠️ Price changed to {res['needed_usdt']:.2f} USDT. Please review again.", show_alert=True)
            elif err == "country_blocked":
                await query.answer("🚫 Bidhaa hii haipatikani kwa nchi yako / Not available in your country.", show_alert=True)
            else:
                await query.answer("⚠️ Stock changed or unavailable.", show_alert=True)
            return

        order = res["order"]
        items = res["qr_items"]
        await query.answer("✅ Paid!")
        await _safe_edit(
            query,
            f"✅ <b>{'Ununuzi wa Wingi Umekamilika!' if sw else 'Bulk Purchase Complete!'}</b>\n\n"
            f"<blockquote>🧾 <b>Order:</b> <code>#{esc(order['order_code'])}</code>\n"
            f"📦 <b>Items:</b> {len(items)}x {esc(order['product_name_snapshot'])}\n"
            f"💵 <b>Paid:</b> {esc(order['expected_amount'])} USDT\n"
            f"👛 <b>New Wallet Balance:</b> {res['new_balance_usdt']:.2f} USDT</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="👑 Reseller Panel", callback_data="m:rsl")]]),
        )

        text_items = [it for it in items if it.get("item_type") == "TEXT" and it.get("qr_text")]
        media_items = [it for it in items if it not in text_items]
        txt_ok = not bool(text_items)

        if text_items:
            lines = [
                f"# DukaBot Bulk Order #{order['order_code']}",
                f"# Plan: {order['product_name_snapshot']} | Paid: {order['expected_amount']} USDT",
                "",
            ]
            for idx, it in enumerate(text_items, start=1):
                act = f" | ACT: {it['activation_code']}" if it.get("activation_code") else ""
                lines.append(f"{idx}. {it['qr_text']}{act}")
            buf = io.BytesIO("\n".join(lines).encode("utf-8"))
            buf.name = f"bulk_{order['order_code']}_{len(text_items)}x.txt"
            try:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=buf,
                    caption=f"📦 <b>Bulk Delivery — #{esc(order['order_code'])}</b> ({len(text_items)} items)",
                    parse_mode=ParseMode.HTML,
                )
                for it in text_items:
                    await db.mark_stock_item_delivered(int(it["id"]))
                txt_ok = True
            except TelegramError as exc:
                logger.error("Reseller bulk .txt send failed for %s: %s", order["order_code"], exc)
                await db.bump_delivery_attempt(order["id"])

        if media_items:
            if txt_ok:
                await verifier.deliver_and_mark(context.bot, order, media_items)
            else:
                await verifier.deliver_and_mark(context.bot, order, items)
        elif txt_ok:
            await db.mark_order_delivered(order["id"])

        from app.verifier import notify_admins_sale
        await notify_admins_sale(
            bot=context.bot,
            settings=settings,
            db=db,
            order=order,
            remaining_stock=res["remaining_stock"],
            out_of_stock=False,
            qr_item=items[0] if items else None,
        )
        from app.channel_board import maybe_notify_channel_on_sale
        await maybe_notify_channel_on_sale(context.bot, db, settings, order, res["remaining_stock"])
        return

    if data == "rsl:csv":
        from app.guards import on_cooldown as _rsl_cd
        if _rsl_cd(context, "rsl_csv", 10):
            await query.answer("⏳ Subiri sekunde chache..." if sw else "⏳ Please wait a few seconds...", show_alert=False)
            return
        await query.answer("📥 Generating CSV...")
        rows_o = await db.get_reseller_orders_export(user.id, limit=500)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Order Code", "Product", "Qty", "Amount USDT", "Amount TZS", "Method", "Status", "Paid At (UTC)"])
        from app.handlers.ops import _csv_safe
        for o in rows_o:
            ts_s = datetime.fromtimestamp(int(o["paid_at"] or o["created_at"]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            pm = o["payment_method"]
            is_tzs_r = pm in ("SELCOM_LIPA", "DALIPAY")
            amt_u = "" if (is_tzs_r or pm == "REDEEM") else o["expected_amount"]
            amt_t = (o.get("expected_amount_tzs") or "") if is_tzs_r else ""
            st_s = "REFUNDED" if o.get("refunded_at") else o["status"]
            w.writerow([
                _csv_safe(o["order_code"]), _csv_safe(o["product_name_snapshot"]), o.get("quantity") or 1,
                amt_u, amt_t,
                pm, st_s, ts_s,
            ])
        buf = io.BytesIO(out.getvalue().encode("utf-8-sig"))
        buf.name = f"reseller_invoices_{user.id}.csv"
        await context.bot.send_document(
            chat_id=query.message.chat_id if query.message else user.id,
            document=buf,
            caption=f"📥 <b>Reseller Invoices CSV</b> ({len(rows_o)} orders)",
            parse_mode=ParseMode.HTML,
        )
        return

    await query.answer()


async def handle_reseller_qty_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict) -> None:
    db, settings, _ = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    lang = await db.get_user_lang(user.id)
    raw = (msg.text or "").strip()
    if not settings.is_operator(user.id) and (await db.get_setting("locked", "0")) == "1":
        clear_await(context)
        await msg.reply_text("🔒 Duka limefungwa kwa muda / Store temporarily locked.")
        return
    if await db.get_user_reseller_discount(user.id) <= 0:
        clear_await(context)
        await msg.reply_text("👑 VIP Resellers only.")
        return
    pid = int(state["product_id"])
    prod = await db.get_product(pid)
    if (
        not prod or not prod["is_active"] or prod.get("local_price_only") or prod.get("vendor_id")
        or (prod.get("product_type") or "ESIM").upper() in ("MANUAL", "XUI", "XUI_FILE", "SSH_FILE")
        or int(prod["stock_count"]) <= 0
    ):
        clear_await(context)
        await msg.reply_text("⚠️ Product unavailable or out of stock.")
        return
    max_q = min(50, int(prod["stock_count"]))
    try:
        qty = int(raw)
    except ValueError:
        qty = 0
    if not 1 <= qty <= max_q:
        await msg.reply_text(
            f"⚠️ Send a number between <code>1</code> and <code>{max_q}</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_await_kb(lang),
        )
        return
    clear_await(context)
    from app.handlers.customer import ensure_product_country_access
    if not await ensure_product_country_access(context, user, chat.id, pid, lang, pending_action="wallet"):
        return
    txt, kb = await _render_confirm_bulk(db, user.id, prod, qty, lang, context=context)
    await send_with_retry(
        context.bot.send_message,
        chat_id=chat.id,
        text=txt,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
