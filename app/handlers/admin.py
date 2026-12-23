from __future__ import annotations

import asyncio
import io
import logging
import os
import tarfile
import tempfile
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from telegram import LinkPreviewOptions, Update
from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.keyboards import (
    admin_cancel_input_kb,
    admin_clear_stock_confirm_kb,
    admin_coupons_kb,
    admin_resellers_kb,
    admin_delete_confirm_kb,
    admin_category_kb,
    admin_home_kb,
    admin_item_delete_confirm_kb,
    admin_item_detail_kb,
    admin_item_replace_confirm_kb,
    admin_manual_reject_reasons_kb,
    admin_manual_review_kb,
    admin_pending_kb,
    admin_product_detail_kb,
    admin_products_kb,
    _KIND_TITLES,
    admin_search_results_kb,
    admin_stock_detail_kb,
    admin_stock_items_kb,
    admin_stock_list_kb,
    admin_upload_done_kb,
)
from app.handlers.admin_redeem import REDEEM_ACTIONS, handle_item_redeem_action
from app.handlers.audit import record_audit
from app.product_types import TYPES, normalize_type, parse_type
from app.locales import esc, reject_reason_label
from app.qr_utils import generate_qr_png
from app.envcrypt import encrypt_bytes
from app.selcom import (
    admin_label,
    close_review_messages,
    compute_tzs_amount,
    decision_line,
    fmt_tzs,
    order_amount_text,
    send_proof_to_admin,
)
from app.verifier import PaymentVerifier, send_qr_delivery

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


def clear_all_admin_states(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear every transient admin/owner input state so flows never collide."""
    for key in ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state"):
        context.user_data.pop(key, None)


async def _render_product_card(db: Database, settings: Settings, product: dict, bot_username: str = "") -> str:
    pid = int(product["id"])
    status = "🟢 Active" if product["is_active"] else "🔴 Hidden"
    tzs_line = ""
    if any(m in settings.enabled_payment_methods() for m in ("SELCOM_LIPA", "DALIPAY")) or product.get("local_price_only"):
        fixed = await db.get_product_tzs_price(pid)
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        shown = compute_tzs_amount(product["price_usdt"], rate, fixed)
        tzs_line = (
            f"🇹🇿 <b>TZS price:</b> {fmt_tzs(shown)} TZS "
            f"({'fixed' if fixed else f'auto, rate {rate}'})\n"
        )
    dnote = (product.get("delivery_note") or "").strip()
    dnote_line = f"📋 <b>Delivery Note:</b> {esc(dnote[:80])}\n" if dnote else ""
    is_feat = (await db.get_featured_product_id()) == pid
    feat_line = "⭐ <b>Featured:</b> YES (highlighted in shop)\n" if is_feat else ""
    from app.country_lock import format_country_lock_label
    lock_lbl = format_country_lock_label(product.get("allowed_country_prefixes"), "en")
    lock_line = f"🔒 <b>Country Lock:</b> {esc(lock_lbl)}\n"
    vdays = int(product.get("validity_days") or 0)
    val_line = f"⏳ <b>Validity (Renew Reminder):</b> {vdays} days\n" if vdays > 0 else "⏳ <b>Validity:</b> Off (0d)\n"
    xui_line = ""
    if str(product.get("product_type") or "").upper() in ("XUI", "XUI_FILE"):
        _tr_badge = (f" · 🎁 Trial ON ({float(product.get('xui_trial_gb') or 0.5):g}GB/{int(product.get('xui_trial_hours') or 24)}h)" if product.get("xui_trial_enabled") else "")
        xui_line = f"🚀 <b>3x-ui:</b> Inbound #{int(product.get('xui_inbound_id') or 0)} · {float(product.get('xui_gb_limit') or 0):g} GB · {esc(str(product.get('xui_protocol') or 'vless').upper())}{_tr_badge}\n"
    link_line = f"🔗 <b>Direct Link:</b> <code>https://t.me/{esc(bot_username)}?start=p_{pid}</code>\n" if bot_username else ""
    d_en_raw = str(product.get("desc_en") or "")
    d_sw_raw = str(product.get("desc_sw") or "")
    d_en_prev = esc(d_en_raw[:1200]) + (f" <i>(…+{len(d_en_raw) - 1200} chars)</i>" if len(d_en_raw) > 1200 else "")
    d_sw_prev = esc(d_sw_raw[:1200]) + (f" <i>(…+{len(d_sw_raw) - 1200} chars)</i>" if len(d_sw_raw) > 1200 else "")
    return (
        f"📦 <b>{esc(product['name_en'])}</b>\n\n"
        "<blockquote>"
        f"🇹🇿 <b>Swahili Name:</b> {esc(product['name_sw'])}\n"
        f"🌍 <b>Category:</b> {esc(product.get('category') or 'Global')} · 🏷️ <b>Type:</b> <code>{esc(product.get('product_type') or 'ESIM')}</code>\n"
        f"💵 <b>Price:</b> {'🇹🇿 Local Payment Only (TZS Pekee)' if product.get('local_price_only') else esc(product['price_usdt']) + ' USDT'}\n"
        f"{tzs_line}"
        f"{feat_line}{lock_line}"
        f"{val_line}{xui_line}"
        f"{link_line}"
        f"{dnote_line}"
        f"🎟️ <b>Available Stock:</b> {product['stock_count']}\n"
        f"📌 <b>Status:</b> {status}\n\n"
        f"📝 <b>EN ({len(d_en_raw)}):</b> {d_en_prev}\n"
        f"📝 <b>SW ({len(d_sw_raw)}):</b> {d_sw_prev}"
        "</blockquote>"
    )


def _is_owner(user_id: int, settings: Settings) -> bool:
    return settings.is_owner(user_id)


def _is_admin(user_id: int, settings: Settings) -> bool:
    return settings.is_operator(user_id)


_STAFF_EXACT_CBS = frozenset({
    "a:home", "a:pend", "a:scan", "a:find", "a:find:res", "a:stock",
})
_STAFF_PARAM_PREFIXES = (
    "a:can:", "a:ful:", "a:rty:", "a:man:",
    "a:stock:p:", "a:s:v:", "a:s:ls:",
    "a:i:v:", "a:i:rep:", "a:i:repc:", "a:i:note:", "a:i:act:", "a:i:nc:", "a:i:img:",
)
_STAFF_ALLOWED_INPUTS = {
    "search_stock",
    "manual_custom_reopen",
    "manual_custom_reject",
    "edit_item_note",
    "edit_item_act",
}


def _staff_allowed_cb(data: str) -> bool:
    return data in _STAFF_EXACT_CBS or any(data.startswith(p) for p in _STAFF_PARAM_PREFIXES)


MAX_TXT_BYTES = 1_000_000      # 1 MB upload cap for .txt stock files
MAX_TXT_LINES = 5000
MAX_NAME_LEN = 120
MAX_DESC_LEN = 3500


def _arg(data: str, index: int) -> int | None:
    try:
        value = int(data.split(":")[index])
    except (IndexError, ValueError):
        return None
    return value if value > 0 else None


def _price_or_none(raw: str) -> Decimal | None:
    try:
        price = Decimal(raw.strip().replace(",", "."))
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 0 or price > Decimal("100000"):
        return None
    return price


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


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


async def _render_item(db: Database, item_id: int, back_cb: str, *, is_owner: bool = True):
    item = await db.get_stock_item_detail(item_id)
    if not item:
        return None, None
    if item["disabled"] and item["status"] == "SOLD":
        status = f"🚫 Retired (was sold to #{esc(item['order_code'] or '-')})"
    elif item["disabled"]:
        status = "🚫 Disabled — will never be sold"
    elif item["status"] == "SOLD":
        status = f"✅ Sold — order #{esc(item['order_code'] or '-')}"
    else:
        status = "🟢 Available"
    if item.get("doc_file_id"):
        kind = f"File ({esc(item.get('doc_file_name') or 'document')})"
    else:
        kind = "Text / LPA" if item["item_type"] == "TEXT" else "Photo QR"
    lines = [
        f"📌 <b>Status:</b> {status}",
        f"📦 <b>Plan:</b> {esc(item['product_name'])}",
        f"🧾 <b>Type:</b> {kind}",
        f"📅 <b>Added:</b> {_fmt_ts(item['created_at'])}",
    ]
    if item["status"] == "SOLD":
        lines.append(f"🛒 <b>Sold:</b> {_fmt_ts(item['sold_at'])}")
        if item.get("order_user_id"):
            lines.append(f"👤 <b>Customer ID:</b> <code>{item['order_user_id']}</code>")
    if item.get("disabled_at"):
        lines.append(f"🚫 <b>Disabled:</b> {_fmt_ts(item['disabled_at'])}")
    if item["status"] == "AVAILABLE" and item.get("reserve_for_redeem"):
        lines.append("🔒 <b>Reserved for redeem</b> (Binance buyers cannot get it)")
    if item.get("redeem_used_at"):
        lines.append(f"🎟️ <b>Redeemed:</b> {_fmt_ts(item['redeem_used_at'])} by <code>{item.get('redeemed_by')}</code>")
    elif item.get("redeem_expires_at"):
        lines.append(f"🎟️ <b>Redeem code expires:</b> {_fmt_ts(item['redeem_expires_at'])}")
    text = f"🎟️ <b>eSIM #{item['id']}</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>"
    if not is_owner and item["status"] != "SOLD":
        text += "\n\n🔒 <i>Code / QR hidden from Staff until sold.</i>"
    else:
        if item["item_type"] == "TEXT" and item.get("qr_text"):
            text += f"\n\n📲 <code>{esc(item['qr_text'][:600])}</code>"
        elif item.get("caption"):
            cap = item["caption"].strip()
            text += f"\n\n📲 <code>{esc(cap)}</code>" if cap.upper().startswith("LPA:") else f"\n\n💬 Customer note: {esc(cap)}"
        if item.get("activation_code"):
            text += f"\n\n🔑 <b>Activation Code</b> (customer sees it):\n<code>{esc(item['activation_code'])}</code>"
    if item.get("batch_tag"):
        text += f"\n\n🏷️ <b>Batch Tag:</b> <code>{esc(item['batch_tag'])}</code>"
    if item.get("admin_note"):
        text += f"\n\n🔒 <b>Admin note</b> (only you see it):\n{esc(item['admin_note'])}"
    return text, admin_item_detail_kb(item, back_cb)


async def _show_search(
    target, db: Database, term: str, context: ContextTypes.DEFAULT_TYPE, *, edit: bool, is_owner: bool = True
) -> None:
    items = await db.search_stock(term)
    if not is_owner:
        items = [it for it in items if it.get("status") == "SOLD"]
    context.user_data["last_search"] = term
    context.user_data["stock_back"] = "a:find:res"
    if items:
        text = (
            f"🔍 <b>Results for</b> {'📷 photo' if term.startswith('photo:') else '<code>' + esc(term[:60]) + '</code>'}\n\n"
            f"<blockquote>Found <b>{len(items)}</b> (max 15). Tap one to view, disable or delete it.</blockquote>\n"
            "Send another search any time, or press Admin Menu to exit."
        )
    elif term.startswith("photo:"):
        text = (
            "❌ <b>Unknown QR picture</b>\n\n"
            "<blockquote>This picture is not in stock and was not sent by the bot as an eSIM.\n"
            "• Send/forward the <b>original</b> picture (a screenshot or edited copy cannot be matched).\n"
            "• For an eSIM added as text, use <code>/find</code> with part of its LPA code.</blockquote>"
        )
    else:
        text = (
            f"🔍 <b>No eSIM found for</b> {'📷 photo' if term.startswith('photo:') else '<code>' + esc(term[:60]) + '</code>'}\n\n"
            "<blockquote>Try part of the code / LPA, the eSIM ID (#12), an order code (ES2611…) "
            "or a customer user ID.</blockquote>"
        )
    kb = admin_search_results_kb(items)
    if edit:
        await _safe_edit(target, text, kb)
    else:
        await target.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


_FIND_PROMPT = (
    "🔍 <b>Find an eSIM</b>\n\n"
    "<blockquote>Send ANY of these now:\n"
    "• part of the <b>activation code / LPA</b>\n"
    "• the <b>eSIM ID</b> (e.g. <code>12</code>)\n"
    "• an <b>order code</b> (e.g. <code>ES2611</code>)\n"
    "• a <b>customer user ID</b>\n"
    "• or a <b>QR photo</b> (matches eSIMs uploaded as photos)\n\n"
    "Then open the result to <b>Delete</b> / <b>Disable</b> / <b>Replace</b> only that one eSIM.</blockquote>"
)


async def _render_order_admin_card(db: Database, order_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    from telegram import InlineKeyboardButton as _OB, InlineKeyboardMarkup as _OM
    ord_r = await db.get_order(int(order_id))
    if not ord_r:
        return None
    buyer = await db.get_user(int(ord_r["user_id"])) or {}
    b_name = str(buyer.get("full_name") or ord_r["user_id"])
    b_un = f"@{buyer['username']}" if buyer.get("username") else f"ID {ord_r['user_id']}"
    items = await db.get_order_qr_items(int(order_id))
    fnames = [str(it.get("doc_file_name") or "").strip() for it in items if it.get("doc_file_name")]
    ssh_u = str(ord_r.get("ssh_username") or "").strip()
    xui_em = str(ord_r.get("xui_client_email") or "").strip()

    extra_lines = []
    if ssh_u:
        extra_lines.append(f"🆔 <b>SSH User:</b> <code>{esc(ssh_u)}</code>")
    if fnames:
        extra_lines.append(f"📄 <b>Faili:</b> <code>{esc(', '.join(fnames[:3]))}</code>")
    if xui_em:
        extra_lines.append(f"🛰️ <b>3x-ui ID:</b> <code>{esc(xui_em)}</code>")
    if ord_r.get("refunded_at"):
        extra_lines.append(
            f"💸 <b>REFUNDED:</b> <b>${esc(ord_r.get('refund_amount_usdt') or ord_r['expected_amount'])}</b> "
            f"({esc(ord_r.get('refund_method') or 'WALLET')})"
        )
    if ord_r.get("replaced_by_order_id"):
        rep_o = await db.get_order(int(ord_r["replaced_by_order_id"]))
        rep_c = rep_o["order_code"] if rep_o else str(ord_r["replaced_by_order_id"])
        extra_lines.append(f"🔁 <b>Replaced By:</b> <code>#{esc(rep_c)}</code>")
    if ord_r.get("replacement_for_order_id"):
        orig_o = await db.get_order(int(ord_r["replacement_for_order_id"]))
        orig_c = orig_o["order_code"] if orig_o else str(ord_r["replacement_for_order_id"])
        extra_lines.append(f"🔁 <b>Replacement For:</b> <code>#{esc(orig_c)}</code>")

    amt_s = f"${esc(ord_r['expected_amount'])} USDT"
    if str(ord_r.get("currency") or "").upper() == "TZS" and int(ord_r.get("expected_amount_tzs") or 0) > 0:
        amt_s = f"{int(ord_r['expected_amount_tzs']):,} TZS (${esc(ord_r['expected_amount'])})"

    extra_block = ("\n" + "\n".join(extra_lines)) if extra_lines else ""
    txt = (
        f"🧾 <b>Order #{esc(ord_r['order_code'])}</b>\n\n"
        "<blockquote>"
        f"👤 <b>Mteja:</b> {esc(b_name)} ({esc(b_un)}) · <code>{ord_r['user_id']}</code>\n"
        f"📦 <b>Bidhaa:</b> {esc(ord_r['product_name_snapshot'])}\n"
        f"💰 <b>Kiasi:</b> <b>{amt_s}</b> ({esc(ord_r.get('payment_method') or '')})\n"
        f"📌 <b>Status:</b> <b>{esc(ord_r['status'])}</b>"
        f"{extra_block}"
        "</blockquote>"
    )
    rows: list[list[Any]] = []
    if xui_em:
        rows.append([_OB(text="🛰️ 3x-ui Client Inspector (State/Usage)", callback_data=f"a:xuic:view:{order_id}")])
    if str(ord_r["status"]).upper() == "PAID":
        act_row = [_OB(text="🔁 Replace Product", callback_data=f"a:rpl:pick:{order_id}")]
        if not ord_r.get("refunded_at"):
            act_row.append(_OB(text="💸 Refund Order", callback_data=f"a:ref:ask:{order_id}"))
        rows.append(act_row)
    elif str(ord_r["status"]).upper() in ("PENDING", "AWAITING_APPROVAL", "EXPIRED") and str(ord_r.get("payment_method") or "").upper() != "REDEEM":
        rows.append([_OB(text="✅ Approve & Deliver (Manual)", callback_data=f"a:fapp:ask:{order_id}")])
    rows.append([
        _OB(text="🔍 Tafuta Nyingine", callback_data="a:osrc"),
        _OB(text="🏠 Admin Home", callback_data="a:home"),
    ])
    return txt, _OM(rows)


async def _render_order_search_results(db: Database, term: str) -> tuple[str, InlineKeyboardMarkup]:
    from telegram import InlineKeyboardButton as _OB, InlineKeyboardMarkup as _OM
    hits = await db.lookup_order_or_ssh(term)
    if not hits:
        return (
            f"🔍 <b>Hakuna matokeo kwa:</b> <code>{esc(term)}</code>\n\n"
            "<blockquote>Jaribu Order Code (mf. <code>ORD123</code>), SSH User (mf. <code>john01</code>), au sehemu ya jina la faili.</blockquote>",
            _OM([
                [_OB(text="🔍 Jaribu Tena", callback_data="a:osrc")],
                [_OB(text="🏠 Admin Home", callback_data="a:home")],
            ]),
        )
    if len(hits) == 1:
        card = await _render_order_admin_card(db, int(hits[0]["id"]))
        if card:
            return card
    lines = []
    rows = []
    for h in hits[:10]:
        tag_s = f" · 🆔 {h['ssh_username']}" if h.get("ssh_username") else ""
        ref_s = " · 💸REFUNDED" if h.get("refunded_at") else ""
        lines.append(
            f"• <code>#{esc(h['order_code'])}</code> · <b>{esc(h['status'])}</b>{esc(ref_s)} · "
            f"{esc(h['product_name_snapshot'][:24])}{esc(tag_s)}"
        )
        rows.append([
            _OB(
                text=f"🧾 #{h['order_code']} ({h.get('ssh_username') or h['product_name_snapshot'][:18]})",
                callback_data=f"a:ord:v:{h['id']}",
            )
        ])
    rows.append([
        _OB(text="🔍 Tafuta Nyingine", callback_data="a:osrc"),
        _OB(text="🏠 Admin Home", callback_data="a:home"),
    ])
    txt = f"🔍 <b>Matokeo ya '{esc(term)}' ({len(hits)})</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>"
    return txt, _OM(rows)


async def order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/order <order_code | ssh_user> — search orders or SSH WS users with Replace/Refund/3x-ui controls."""
    db, settings, _ = _deps(context)
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or (update.effective_chat and update.effective_chat.type != "private"):
        return
    if not _is_owner(user.id, settings):
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return
    term = " ".join(context.args or []).strip()
    if not term:
        context.user_data["admin_state"] = {"action": "search_order"}
        await msg.reply_text(
            "🔍 <b>Tafuta Oda au SSH WS User</b>\n\n"
            "<blockquote>Tuma <b>Order Code</b> (mf. <code>ORD123</code>) au <b>SSH User</b> (mf. <code>john01</code>):</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_cancel_input_kb("a:home"),
        )
        return
    txt, kb = await _render_order_search_results(db, term)
    await msg.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)


async def find_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/find <text> — quick eSIM search for admins."""
    db, settings, verifier = _deps(context)
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or (update.effective_chat and update.effective_chat.type != "private"):
        return
    if not _is_admin(user.id, settings):
        await msg.reply_text("⛔ Access denied.")
        return
    term = " ".join(context.args or []).strip()
    context.user_data["admin_state"] = {"action": "search_stock"}
    if not term:
        from app.guards import replace_ui_msg
        sent_f = await msg.reply_text(
            _FIND_PROMPT, parse_mode=ParseMode.HTML, reply_markup=admin_cancel_input_kb("a:home"),
        )
        if update.effective_chat:
            await replace_ui_msg(context.bot, context, update.effective_chat.id, getattr(sent_f, "message_id", None))
        return
    await _show_search(msg, db, term, context, edit=False, is_owner=_is_owner(user.id, settings))


from app.backup_utils import (
    _ENV_KEYS,
    _SAFE_ENV_RE,
    _build_code_txt,
    _build_full_backup,
    _dotenv_quote,
    _env_text_from_environ,
)

async def _home_kb(db: Database, is_owner: bool = True):
    return admin_home_kb(
        locked=(await db.get_setting("locked", "0")) == "1",
        auto_backup=(await db.get_setting("auto_backup", "1")) == "1",
        unread_support=await db.count_unread_support_threads(),
        is_owner=is_owner,
    )


async def _render_admin_cat(db: Database, settings: Settings, cat: str) -> tuple[str, InlineKeyboardMarkup]:
    locked = (await db.get_setting("locked", "0")) == "1"
    auto_backup = (await db.get_setting("auto_backup", "1")) == "1"
    daily_digest = (await db.get_setting("daily_digest", "1")) == "1"
    unread_support = await db.count_unread_support_threads()
    titles = {
        "store": (
            f"📦 <b>Store &amp; Stock — {esc(settings.store_name)}</b>\n\n"
            f"<blockquote>Store Status: <b>{'🔒 LOCKED' if locked else '🔓 OPEN'}</b>\n"
            "Manage products, eSIM stock, TZS rate, Selcom QR, and store lock.</blockquote>"
        ),
        "promo": (
            f"🎁 <b>Promo &amp; Growth — {esc(settings.store_name)}</b>\n\n"
            "<blockquote>Manage welcome auto-redeem, promo codes, referrals, VIP resellers, and broadcasts.</blockquote>"
        ),
        "sales": (
            f"📊 <b>Sales &amp; Reports — {esc(settings.store_name)}</b>\n\n"
            "<blockquote>View revenue, pending queue, scan Binance payments, or export CSV.</blockquote>"
        ),
        "users": (
            f"👥 <b>Users &amp; Staff — {esc(settings.store_name)}</b>\n\n"
            f"<blockquote>Unread Support Tickets: <b>{unread_support}</b>\n"
            "Manage user wallets, bans, staff permissions, and support inbox.</blockquote>"
        ),
        "sys": (
            f"⚙️ <b>System &amp; Backup — {esc(settings.store_name)}</b>\n\n"
            f"<blockquote>Auto Backup: <b>{'🟢 ON' if auto_backup else '🔴 OFF'}</b> · "
            f"Daily Digest: <b>{'🟢 ON' if daily_digest else '🔴 OFF'}</b>\n"
            "Run DB/full backups, Selcom SMS monitor, system health, or audit logs.</blockquote>"
        ),
    }
    key = cat if cat in titles else "store"
    return titles[key], admin_category_kb(
        key,
        locked=locked,
        auto_backup=auto_backup,
        unread_support=unread_support,
        daily_digest=daily_digest,
    )


async def _render_admin_home(db: Database, settings: Settings, is_owner: bool = True) -> str:
    rep = await db.get_sales_report()
    locked = (await db.get_setting("locked", "0")) == "1"
    if not is_owner:
        return (
            f"🧑‍💼 <b>Staff Panel — {esc(settings.store_name)}</b>\n\n"
            "<blockquote>"
            f"🎟️ <b>Available QR Stock:</b> {rep['avail_stock_total']}\n"
            f"⏳ <b>Active Pending Orders:</b> {rep['pending_count']}\n"
            f"🚨 <b>Paid Awaiting Stock:</b> {rep['no_stock_count']}\n"
            f"🕵️ <b>Manual Approvals Waiting:</b> {rep['awaiting_count']}\n\n"
            f"{'🔒 <b>Store:</b> LOCKED' if locked else '🔓 <b>Store:</b> open'}"
            "</blockquote>"
        )
    auto = (await db.get_setting("auto_backup", "1")) == "1"
    last = await db.get_setting("last_auto_backup", "")
    hour = getattr(settings, "auto_backup_hour_utc", 21)
    return (
        f"⚙️ <b>Admin Panel — {esc(settings.store_name)}</b>\n\n"
        "<blockquote>"
        f"👥 <b>Users:</b> {rep['users_total']}\n"
        f"🎟️ <b>Total Available QR Stock:</b> {rep['avail_stock_total']} (🔒 reserved: {rep['reserved_total']})\n"
        f"⏳ <b>Active Pending Orders:</b> {rep['pending_count']}\n"
        f"🚨 <b>Paid Awaiting Stock:</b> {rep['no_stock_count']}\n"
        f"🕵️ <b>Manual Approvals Waiting:</b> {rep['awaiting_count']}\n\n"
        f"💵 <b>Today:</b> {rep['today_count']} orders ({rep['today_usdt']:.2f} USDT)\n"
        f"📈 <b>All-Time:</b> {rep['all_count']} orders ({rep['all_usdt']:.2f} USDT)\n"
        + (
            f"🇹🇿 <b>Mobile Money (TZS):</b> {rep['tzs_today_count']} today ({fmt_tzs(rep['tzs_today'])} TZS) / "
            f"{rep['tzs_all_count']} total ({fmt_tzs(rep['tzs_all'])} TZS)\n"
            if any(m in settings.enabled_payment_methods() for m in ("SELCOM_LIPA", "DALIPAY")) or rep["tzs_all_count"]
            else ""
        )
        +
        f"🎟️ <b>Redeemed:</b> {rep['redeem_today']} today / {rep['redeem_count']} total\n\n"
        f"{'🔒 <b>Store:</b> LOCKED (no new purchases)' if locked else '🔓 <b>Store:</b> open'}\n"
        f"⏰ <b>Auto backup:</b> {'daily ' + format(hour, '02d') + ':00 UTC' if auto else 'OFF'}"
        f"{' · last ' + esc(last) if last else ''}"
        "</blockquote>"
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db, settings, _ = _deps(context)
    user = update.effective_user
    if not user or not update.effective_message:
        return
    if update.effective_chat and update.effective_chat.type != "private":
        return
    if not _is_admin(user.id, settings):
        await update.effective_message.reply_text("⛔ Access denied.")
        return

    clear_all_admin_states(context)
    is_owner = _is_owner(user.id, settings)
    text = await _render_admin_home(db, settings, is_owner=is_owner)
    from app.guards import replace_ui_msg
    sent_adm = await update.effective_message.reply_text(
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=await _home_kb(db, is_owner=is_owner),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if update.effective_chat:
        await replace_ui_msg(context.bot, context, update.effective_chat.id, getattr(sent_adm, "message_id", None))


async def _delete_order_xui_clients(xui_c, order: dict, default_inbound_id: int = 0) -> int:
    """Best-effort delete all 3x-ui clients attached to an order (falls back to disable if needed)."""
    if xui_c is None or not getattr(xui_c, "configured", False):
        return 0
    raw_em = str(order.get("xui_client_email") or "").strip()
    if not raw_em:
        return 0
    import asyncio as _del_aio
    emails = [e.strip() for e in raw_em.split(",") if e.strip()]
    uuids = [u.strip() for u in str(order.get("xui_client_uuid") or "").split(",") if u.strip()]
    ib_id = int(order.get("xui_inbound_id") or default_inbound_id or 0)
    revoked = 0
    for idx, em in enumerate(emails):
        uid = uuids[idx] if idx < len(uuids) else (uuids[0] if uuids else "")
        deleted = False
        if hasattr(xui_c, "delete_client"):
            try:
                try:
                    await _del_aio.to_thread(
                        xui_c.delete_client, em, inbound_id=ib_id, client_uuid=uid, keep_traffic=False
                    )
                except TypeError:
                    await _del_aio.to_thread(xui_c.delete_client, em)
                deleted = True
                revoked += 1
            except Exception as _dexc:  # noqa: BLE001
                logger.warning("3x-ui delete_client failed for %s: %s (falling back to disable)", em, _dexc)
        if not deleted and ib_id > 0 and uid and hasattr(xui_c, "set_client_enabled"):
            try:
                await _del_aio.to_thread(
                    xui_c.set_client_enabled, inbound_id=ib_id, client_uuid=uid, email=em, enable=False
                )
                revoked += 1
            except Exception:  # noqa: BLE001
                pass
    return revoked


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    db, settings, verifier = _deps(context)
    if not _is_admin(user.id, settings):
        await query.answer("⛔ Access denied.", show_alert=True)
        return
    if query.message and query.message.chat.type != "private":
        await query.answer("Use /admin in a private chat with the bot.", show_alert=True)
        return

    data = query.data or ""
    is_owner = _is_owner(user.id, settings)
    if not is_owner and not _staff_allowed_cb(data):
        await query.answer("⛔ Owner only / Ruhusa ya Mmiliki pekee.", show_alert=True)
        return

    # ---- Owner-only Selcom Wallet Top-Up Approvals (a:wt:*) ----
    if data.startswith("a:wt:"):
        from app.handlers.topup import handle_admin_topup_callback
        await handle_admin_topup_callback(query, user, context)
        return

    # ---- Cancel Input State ----
    if data.startswith("a:can:"):
        context.user_data.pop("admin_state", None)
        target = data[len("a:can:"):]
        await query.answer("Cancelled.")
        if target == "a:prods" and is_owner:
            products = await db.list_products(include_inactive=True)
            await _safe_edit(query, "📦 <b>Manage Products</b>", admin_products_kb(products))
        elif target == "a:res" and is_owner:
            resellers = await db.list_resellers()
            await _safe_edit(query, "👑 <b>VIP Resellers</b>", admin_resellers_kb(resellers))
        elif target == "a:cp" and is_owner:
            coupons = await db.list_coupons()
            await _safe_edit(query, "🏷️ <b>Promo Codes / Coupons</b>", admin_coupons_kb(coupons))
        elif target == "a:stock":
            products = await db.list_products(include_inactive=True)
            await _safe_edit(query, "🎟️ <b>QR Stock Manager</b>", admin_stock_list_kb(products, settings.low_stock_threshold))
        else:
            await _safe_edit(query, await _render_admin_home(db, settings, is_owner=is_owner), await _home_kb(db, is_owner=is_owner))
        return

    # ---- Admin 3x-ui Client Inspector (State, Remaining Time, GB Usage, Enable/Disable, Reset) ----
    if data.startswith("a:xuic:"):
        import asyncio as _x_asyncio, time as _x_time
        parts_x = data.split(":")
        sub_x = parts_x[2] if len(parts_x) > 2 else "view"
        oid_x = int(parts_x[3]) if len(parts_x) > 3 and parts_x[3].isdigit() else 0
        ord_x = await db.get_order(oid_x) if oid_x else None
        xui_c = context.application.bot_data.get("xui")
        if not ord_x or not ord_x.get("xui_client_email"):
            await query.answer("⚠️ Oda hii haina client wa 3x-ui.", show_alert=True)
            return
        if xui_c is None or not getattr(xui_c, "configured", False):
            await query.answer("⚠️ 3x-ui haijasanidiwa.", show_alert=True)
            return
        em_x = str(ord_x["xui_client_email"]).split(",")[0].strip()
        cid_x = str(ord_x.get("xui_client_uuid") or "").split(",")[0].strip()
        prod_x = await db.get_product(int(ord_x["product_id"])) or {}
        ib_x = int(ord_x.get("xui_inbound_id") or prod_x.get("xui_inbound_id") or settings.xui_inbound_id or 0)
        is_refunded_x = str(ord_x.get("status") or "").upper() == "REFUNDED" or bool(ord_x.get("refunded_at"))
        try:
            if sub_x in ("tog", "rst", "rnw") and is_refunded_x:
                await query.answer("🚫 Oda hii ilisharefundiwa — huwezi kufanya kitendo hiki.", show_alert=True)
                return
            if sub_x == "tog":
                cur_u = await _x_asyncio.to_thread(xui_c.get_client_usage, em_x)
                if not cur_u:
                    await query.answer("🗑️ Client huyu hayupo tena kwenye 3x-ui (alishafutwa).", show_alert=True)
                    return
                next_en = not bool((cur_u or {}).get("enable", True))
                await _x_asyncio.to_thread(
                    xui_c.set_client_enabled, inbound_id=ib_x, client_uuid=cid_x, email=em_x, enable=next_en
                )
                await record_audit(db, settings, user, "XUI_TOGGLE", ord_x["order_code"], f"enable={next_en}")
                await query.answer("🟢 Client Enabled" if next_en else "🔴 Client Disabled")
            elif sub_x == "rst":
                await _x_asyncio.to_thread(xui_c.reset_client_traffic, inbound_id=ib_x, email=em_x)
                await record_audit(db, settings, user, "XUI_RESET_TRAFFIC", ord_x["order_code"], em_x)
                await query.answer("♻️ Traffic reset to 0!")
            elif sub_x == "rnw":
                from app.handlers.totp_admin import check_tfa_gate
                if not await check_tfa_gate(query, user, context):
                    return
                cur_rnw = await _x_asyncio.to_thread(xui_c.get_client_usage, em_x)
                if not cur_rnw:
                    await query.answer("🗑️ Client huyu alishafutwa kwenye 3x-ui — hawezi kurenew.", show_alert=True)
                    return
                await _x_asyncio.to_thread(
                    xui_c.renew_client,
                    inbound_id=ib_x,
                    client_uuid=cid_x,
                    email=em_x,
                    total_gb=float(prod_x.get("xui_gb_limit") or 0),
                    validity_days=int(prod_x.get("validity_days") or 0),
                    protocol=str(prod_x.get("xui_protocol") or settings.xui_protocol or "vmess"),
                )
                await record_audit(db, settings, user, "XUI_RENEW", ord_x["order_code"], em_x)
                await query.answer("🔄 Client renewed!")
            elif sub_x == "delask":
                await query.answer()
                from telegram import InlineKeyboardButton as _XB, InlineKeyboardMarkup as _XM
                await _safe_edit(
                    query,
                    f"🗑️ <b>Thibitisha Kufuta Client wa 3x-ui?</b>\n\n"
                    "<blockquote>"
                    f"🧾 <b>Oda:</b> <code>#{esc(ord_x['order_code'])}</code>\n"
                    f"👤 <b>Client:</b> <code>{esc(em_x)}</code>\n"
                    f"🔑 <b>UUID:</b> <code>{esc(cid_x or '-')}</code>\n"
                    f"📥 <b>Inbound ID:</b> <code>{ib_x}</code>\n\n"
                    "⚠️ Client huyu atafutwa <b>moja kwa moja</b> kwenye panel ya 3x-ui na hatoweza kuunganisha tena."
                    "</blockquote>",
                    _XM([
                        [
                            _XB(text="🗑️ Ndiyo, Futa Client", callback_data=f"a:xuic:delgo:{oid_x}"),
                            _XB(text="❌ Cancel", callback_data=f"a:xuic:view:{oid_x}"),
                        ]
                    ]),
                )
                return
            elif sub_x == "delgo":
                from app.handlers.totp_admin import check_tfa_gate
                if not await check_tfa_gate(query, user, context):
                    return
                if not hasattr(xui_c, "delete_client"):
                    await query.answer("⚠️ 3x-ui client haisupport kufuta moja kwa moja.", show_alert=True)
                    return
                emails_d = [e.strip() for e in str(ord_x["xui_client_email"]).split(",") if e.strip()]
                uuids_d = [u.strip() for u in str(ord_x.get("xui_client_uuid") or "").split(",") if u.strip()]
                for idx_d, em_d in enumerate(emails_d):
                    uid_d = uuids_d[idx_d] if idx_d < len(uuids_d) else cid_x
                    try:
                        await _x_asyncio.to_thread(
                            xui_c.delete_client, em_d, inbound_id=ib_x, client_uuid=uid_d, keep_traffic=False
                        )
                    except TypeError:
                        await _x_asyncio.to_thread(xui_c.delete_client, em_d)
                await record_audit(db, settings, user, "XUI_DELETE", ord_x["order_code"], ", ".join(emails_d))
                await query.answer("🗑️ Client amefutwa kwenye 3x-ui!")
                from telegram import InlineKeyboardButton as _XB, InlineKeyboardMarkup as _XM
                await _safe_edit(
                    query,
                    f"🗑️ <b>Client Amefutwa Kwenye 3x-ui!</b>\n\n"
                    "<blockquote>"
                    f"🧾 <b>Oda:</b> <code>#{esc(ord_x['order_code'])}</code>\n"
                    f"👤 <b>Client:</b> <code>{esc(', '.join(emails_d))}</code>\n"
                    f"📥 <b>Inbound ID:</b> <code>{ib_x}</code>\n"
                    "✅ Ameondolewa kabisa kwenye panel ya 3x-ui."
                    "</blockquote>",
                    _XM([[_XB(text="⬅️ Admin Panel", callback_data="a:home")]]),
                )
                return
            else:
                await query.answer()

            fetch_err_x = ""
            try:
                u_info = await _x_asyncio.to_thread(xui_c.get_client_usage, em_x)
            except Exception as _fexc:  # noqa: BLE001
                u_info = None
                fetch_err_x = str(_fexc)[:120]

            client_exists_x = bool(u_info)
            if fetch_err_x:
                is_en = False
                used_gb = 0.0
                tot_s = "-"
                rem_s = "-"
                time_s = "-"
                state_s = f"⚠️ 3x-ui API Error ({esc(fetch_err_x[:60])})"
            elif not client_exists_x:
                is_en = False
                used_gb = 0.0
                tot_s = "-"
                rem_s = "-"
                time_s = "-"
                state_s = "💸 REFUNDED / DELETED" if is_refunded_x else "🗑️ DELETED (Hayupo 3x-ui)"
            else:
                is_en = bool(u_info.get("enable", True))
                used_gb = int(u_info.get("used_bytes") or 0) / (1024 ** 3)
                tot_b = int(u_info.get("total_bytes") or 0)
                tot_s = f"{tot_b / (1024 ** 3):.2f} GB" if tot_b > 0 else "Unlimited"
                rem_b = u_info.get("rem_bytes")
                rem_s = f"{int(rem_b) / (1024 ** 3):.2f} GB" if rem_b is not None else "Unlimited"
                exp_ts = u_info.get("expiry_ts")
                now_i = int(_x_time.time())
                if exp_ts:
                    rem_sec = int(exp_ts) - now_i
                    if rem_sec > 0:
                        d_left = rem_sec // 86400
                        h_left = (rem_sec % 86400) // 3600
                        time_s = f"{d_left}d {h_left}h"
                        state_s = "🟢 ACTIVE" if is_en else "🔴 DISABLED"
                    else:
                        time_s = "Expired (0s)"
                        state_s = "⌛ EXPIRED"
                else:
                    time_s = "Unlimited"
                    state_s = "🟢 ACTIVE" if is_en else "🔴 DISABLED"

            from telegram import InlineKeyboardButton as _XB, InlineKeyboardMarkup as _XM
            if fetch_err_x:
                kb_x = _XM([
                    [_XB(text="🔄 Retry / Jaribu Tena", callback_data=f"a:xuic:view:{oid_x}")],
                    [_XB(text="⬅️ Admin Panel", callback_data="a:home")],
                ])
            elif not client_exists_x or is_refunded_x:
                kb_x = _XM([[_XB(text="⬅️ Admin Panel", callback_data="a:home")]])
            else:
                kb_x = _XM([
                    [
                        _XB(text=("🔴 Disable" if is_en else "🟢 Enable"), callback_data=f"a:xuic:tog:{oid_x}"),
                        _XB(text="♻️ Reset Traffic", callback_data=f"a:xuic:rst:{oid_x}"),
                    ],
                    [
                        _XB(text="🔄 Renew Now", callback_data=f"a:xuic:rnw:{oid_x}"),
                        _XB(text="🔄 Refresh", callback_data=f"a:xuic:view:{oid_x}"),
                    ],
                    [_XB(text="🗑️ Delete Client (3x-ui)", callback_data=f"a:xuic:delask:{oid_x}")],
                    [_XB(text="🏠 Admin Home", callback_data="a:home")],
                ])
            txt_x = (
                f"🛰️ <b>3x-ui Client Inspector — #{esc(ord_x['order_code'])}</b>\n\n"
                "<blockquote>"
                f"📌 <b>State:</b> <b>{state_s}</b>\n"
                f"🏷️ <b>Email/ID:</b> <code>{esc(em_x)}</code>\n"
                f"⏳ <b>Time Left:</b> <b>{esc(time_s)}</b>\n"
                f"📊 <b>Used:</b> <b>{used_gb:.2f} GB</b> / {esc(tot_s)}\n"
                f"📉 <b>Remaining:</b> <b>{esc(rem_s)}</b>\n"
                f"🔢 <b>IP Limit:</b> <b>1</b> (enforced)"
                "</blockquote>"
            )
            await _safe_edit(query, txt_x, kb_x)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"⚠️ {str(exc)[:180]}", show_alert=True)
        return

    # ---- Clear All Stock / Files for a Product (with confirmation first) ----
    if data.startswith("a:p:clr:"):
        pid_c = _arg(data, 3)
        prod_c = await db.get_product(pid_c) if pid_c else None
        if not prod_c:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        from telegram import InlineKeyboardButton as _CB, InlineKeyboardMarkup as _CM
        stk_cnt = int(prod_c.get("stock_count") or 0)
        kb_c = _CM([
            [_CB(text=f"✅ Ndiyo, Futa Zote ({stk_cnt})", callback_data=f"a:p:clrc:{pid_c}")],
            [_CB(text="❌ Ghairi", callback_data=f"a:p:v:{pid_c}")],
        ])
        await _safe_edit(
            query,
            f"🧹 <b>Futa Faili / Stoo Zote za {esc(prod_c['name_en'])}?</b>\n\n"
            "<blockquote>"
            f"📦 Idadi ya faili/stoo zitakazofutwa (AVAILABLE): <b>{stk_cnt}</b>\n"
            "ℹ️ Risiti na faili ambazo tayari zimeuzwa (SOLD) <b>hazitafutwa</b>."
            "</blockquote>",
            kb_c,
        )
        return

    if data.startswith("a:p:clrc:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        pid_c = _arg(data, 3)
        prod_c = await db.get_product(pid_c) if pid_c else None
        if not prod_c:
            await query.answer("Product not found.", show_alert=True)
            return
        deleted_n = await db.clear_product_stock(int(pid_c))
        await record_audit(db, settings, user, "STOCK_CLEAR", f"prod:{pid_c}", f"removed={deleted_n}")
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await query.answer(f"🧹 Zimefutwa: {deleted_n}", show_alert=True)
        prod_ref = await db.get_product(int(pid_c))
        if prod_ref:
            bot_un = getattr(context.bot, "username", "") or ""
            card_txt = await _render_product_card(db, settings, prod_ref, bot_username=bot_un)
            await _safe_edit(query, f"🧹 <i>Faili/Stoo {deleted_n} zimefutwa!</i>\n\n" + card_txt, admin_product_detail_kb(prod_ref))
        return

    # ---- Order / SSH User Search & Order Actions ----
    if data == "a:osrc":
        await query.answer()
        context.user_data["admin_state"] = {"action": "search_order"}
        await _safe_edit(
            query,
            "🔍 <b>Tafuta Oda au SSH WS User</b>\n\n"
            "<blockquote>Tuma <b>Order Code</b> (mf. <code>ORD123</code>), <b>SSH User</b> (mf. <code>john01</code>), au jina la faili:</blockquote>",
            admin_cancel_input_kb("a:home"),
        )
        return

    if data.startswith("a:ord:v:"):
        oid_v = _arg(data, 3)
        card = await _render_order_admin_card(db, int(oid_v)) if oid_v else None
        if not card:
            await query.answer("Order not found.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, card[0], card[1])
        return

    # ---- Owner Emergency Force Approve & Deliver (PENDING / AWAITING_APPROVAL / EXPIRED) ----
    if data.startswith("a:fapp:ask:"):
        oid_fa = _arg(data, 3)
        ord_fa = await db.get_order(int(oid_fa)) if oid_fa else None
        if not ord_fa or str(ord_fa.get("status") or "").upper() not in ("PENDING", "AWAITING_APPROVAL", "EXPIRED"):
            await query.answer("⚠️ Oda hii tayari imekamilika au haiwezi kupitishwa.", show_alert=True)
            return
        await query.answer()
        buyer_fa = await db.get_user(int(ord_fa["user_id"])) or {}
        b_lbl_fa = str(buyer_fa.get("full_name") or ord_fa["user_id"])
        from telegram import InlineKeyboardButton as _FAB, InlineKeyboardMarkup as _FAM
        kb_fa = _FAM([
            [_FAB(text="✅ Ndiyo, Thibitisha & Tuma Sasa", callback_data=f"a:fapp:go:{oid_fa}")],
            [_FAB(text="❌ Ghairi", callback_data=f"a:ord:v:{oid_fa}")],
        ])
        await _safe_edit(
            query,
            f"✅ <b>Thibitisha Manual Approval — Oda #{esc(ord_fa['order_code'])}</b>\n\n"
            "<blockquote>"
            f"👤 <b>Mteja:</b> {esc(b_lbl_fa)} (<code>{ord_fa['user_id']}</code>)\n"
            f"📦 <b>Bidhaa:</b> {esc(ord_fa['product_name_snapshot'])}\n"
            f"💰 <b>Kiasi:</b> <b>{esc(order_amount_text(ord_fa))}</b> ({esc(ord_fa.get('payment_method') or '')})\n"
            f"📌 <b>Hali ya Sasa:</b> <b>{esc(ord_fa['status'])}</b>\n\n"
            "⚠️ <i>Hakikisha umeona muamala umeingia kwenye simu/akaunti yako kabla ya kubonyeza Ndiyo. "
            "Bidhaa itatumwa kwa mteja papo hapo.</i>"
            "</blockquote>",
            kb_fa,
        )
        return

    if data.startswith("a:fapp:go:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        oid_fa = _arg(data, 3)
        res_fa = await verifier.force_approve_order(context.bot, int(oid_fa), user.id) if oid_fa else None
        if not res_fa:
            await query.answer("⚠️ Oda hii tayari ilishapitishwa au haipatikani.", show_alert=True)
            return
        ord_done = res_fa["order"]
        await record_audit(db, settings, user, "ORDER_FORCE_APPROVE", ord_done["order_code"], f"user={ord_done['user_id']} method={ord_done['payment_method']}")
        try:
            await close_review_messages(context.bot, db, ord_done, decision_line(ord_done, admin_label(user)))
        except Exception:  # noqa: BLE001
            pass
        await query.answer("✅ Oda imepitishwa & kutumwa!" if res_fa.get("delivered") else "⚠️ Imepitishwa (angalia stoo/delivery).")
        card_done = await _render_order_admin_card(db, int(oid_fa))
        if card_done:
            banner_fa = (
                "✅ <b>Manual Approval Imekamilika &amp; Bidhaa Imetumwa!</b>"
                if res_fa.get("delivered")
                else ("🚨 <b>Imepitishwa (OUT OF STOCK — pakia stoo kisha Deliver)!</b>" if res_fa.get("out_of_stock") else "✅ <b>Imepitishwa (delivery inajaribiwa tena).</b>")
            )
            await _safe_edit(query, banner_fa + "\n\n" + card_done[0], card_done[1])
        return

    # ---- Recent Expired Orders (24h) for Manual Fallback Approval ----
    if data == "a:pend:exp":
        await query.answer()
        exp_list = await db.get_recent_expired_orders(hours=24, limit=12)
        from telegram import InlineKeyboardButton as _EB, InlineKeyboardMarkup as _EM
        if not exp_list:
            await _safe_edit(
                query,
                "🕒 <b>Oda Zilizoisha Muda (Masaa 24)</b>\n\n<blockquote>Hakuna oda iliyoisha muda ndani ya masaa 24 yaliyopita ✅</blockquote>",
                _EM([[_EB(text="⬅️ Rudi Queue", callback_data="a:pend")]]),
            )
            return
        e_lines, e_rows = [], []
        for eo in exp_list:
            amt_e = order_amount_text(eo)
            e_lines.append(f"• <code>#{esc(eo['order_code'])}</code> | {esc(amt_e)} | {esc(eo['product_name_snapshot'][:22])} | User <code>{eo['user_id']}</code>")
            e_rows.append([_EB(text=f"✅ Approve #{eo['order_code']} ({amt_e})", callback_data=f"a:ord:v:{eo['id']}")])
        e_rows.append([_EB(text="🔄 Refresh", callback_data="a:pend:exp"), _EB(text="⬅️ Rudi Queue", callback_data="a:pend")])
        await _safe_edit(
            query,
            f"🕒 <b>Oda Zilizoisha Muda (Masaa 24 — {len(exp_list)})</b>\n\n<blockquote>"
            + "\n".join(e_lines)
            + "</blockquote>\n<i>Bonyeza oda hapa chini kama umeona muamala wake umeingia ili uipitishe na kutuma bidhaa:</i>",
            _EM(e_rows),
        )
        return

    # ---- Owner Clear Sales Data (Weekly 7d / All-Time / Restore) ----
    if data.startswith("a:sclr:"):
        parts_sc = data.split(":")
        act_sc = parts_sc[2] if len(parts_sc) > 2 else "menu"
        scope_sc = parts_sc[3] if len(parts_sc) > 3 else ""
        from telegram import InlineKeyboardButton as _SB, InlineKeyboardMarkup as _SM
        if act_sc == "menu":
            await query.answer()
            clr_cnt = await db.count_cleared_sales_stats()
            sc_rows = [
                [_SB(text="🧹 Clear Mauzo ya Wiki (Siku 7)", callback_data="a:sclr:ask:week")],
                [_SB(text="🧹 Clear Mauzo Yote (All-Time)", callback_data="a:sclr:ask:all")],
            ]
            if clr_cnt > 0:
                sc_rows.append([_SB(text=f"♻️ Rudisha Data Zilizosafishwa ({clr_cnt})", callback_data="a:sclr:ask:restore")])
            sc_rows.append([_SB(text="📊 Rudi Sales Report", callback_data="a:rep"), _SB(text="🏠 Admin Panel", callback_data="a:home")])
            sc_txt = (
                "🧹 <b>Safisha Data za Mauzo (Clear Sales Stats)</b>\n\n"
                "<blockquote>"
                "• <b>Wiki (Siku 7):</b> Inasafisha mauzo ya siku 7 za mwisho (Chart 7d, Today, Weekly).\n"
                "• <b>All-Time:</b> Inasafisha ripoti zote za mauzo (Today, Month, All-Time, Charts, Profit, CSV) kurudi <b>0</b>.\n\n"
                "🛡️ <i>Oda za wateja (My Orders, Resend QR/File, VPN hai za 3x-ui na salio la Wallet) <b>HAZITAFUTWA</b>.</i>"
                "</blockquote>"
            )
            if query.message and getattr(query.message, "photo", None):
                await context.bot.send_message(chat_id=user.id, text=sc_txt, parse_mode=ParseMode.HTML, reply_markup=_SM(sc_rows))
            else:
                await _safe_edit(query, sc_txt, _SM(sc_rows))
            return
        if act_sc == "ask" and scope_sc in ("week", "all", "restore"):
            await query.answer()
            lbl_map = {
                "week": "🧹 Clear Mauzo ya Wiki (Siku 7)",
                "all": "🧹 Clear Mauzo Yote (All-Time)",
                "restore": "♻️ Rudisha Data Zote Zilizosafishwa",
            }
            await _safe_edit(
                query,
                f"⚠️ <b>Thibitisha: {lbl_map[scope_sc]}?</b>\n\n"
                "<blockquote>Ripoti za Mauzo, Charts (7d/14d/30d), Profit, Digest na CSV zitasasishwa papo hapo. "
                "Oda na huduma za wateja zitabaki salama.</blockquote>",
                _SM([
                    [_SB(text="✅ Ndiyo, Tekeleza Sasa", callback_data=f"a:sclr:go:{scope_sc}")],
                    [_SB(text="❌ Ghairi", callback_data="a:sclr:menu")],
                ]),
            )
            return
        if act_sc == "go" and scope_sc in ("week", "all", "restore"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
            affected = await db.clear_sales_stats(scope_sc)
            await record_audit(db, settings, user, "SALES_STATS_CLEAR", scope_sc, f"rows={affected}")
            await query.answer(f"✅ Imekamilika ({affected} rekodi)!")
            done_verb = "zimerudishwa" if scope_sc == "restore" else "zimesafishwa"
            await _safe_edit(
                query,
                f"✅ <b>Data za Mauzo ({esc(scope_sc.upper())}) {done_verb}!</b>\n\n"
                f"<blockquote>📊 Rekodi zilizoguswa: <b>{affected}</b>\n"
                "🛡️ Oda za wateja, VPN hai, na salio la Wallet zimebaki salama 100%.</blockquote>",
                _SM([
                    [_SB(text="📊 Sales Report", callback_data="a:rep"), _SB(text="📈 7d Chart", callback_data="ch:7")],
                    [_SB(text="🏠 Admin Panel", callback_data="a:home")],
                ]),
            )
            return
        await query.answer()
        return

    # ---- Cross-Product Replacement (Pick -> Confirmation Prompt -> Execute) ----
    if data.startswith("a:rpl:pick:"):
        oid_r = _arg(data, 3)
        ord_r = await db.get_order(int(oid_r)) if oid_r else None
        if not ord_r:
            await query.answer("Order not found.", show_alert=True)
            return
        await query.answer()
        prods_r = await db.list_products(include_inactive=True)
        from telegram import InlineKeyboardButton as _RB, InlineKeyboardMarkup as _RM
        rows_r = []
        for pr_r in prods_r[:25]:
            pt_r = str(pr_r.get("product_type") or "ESIM").upper()
            stk_r = "∞" if pt_r == "XUI" else str(pr_r.get("stock_count") or 0)
            same_mark = " ⭐" if int(pr_r["id"]) == int(ord_r["product_id"]) else ""
            rows_r.append([
                _RB(
                    text=f"📦 {pr_r['name_en'][:24]}{same_mark} [{pt_r} · {stk_r}]",
                    callback_data=f"a:rpl:ask:{oid_r}:{pr_r['id']}",
                )
            ])
        rows_r.append([_RB(text="⬅️ Rudi Kwenye Oda", callback_data=f"a:ord:v:{oid_r}")])
        await _safe_edit(
            query,
            f"🔁 <b>Chagua Bidhaa ya Ku-replace — Oda #{esc(ord_r['order_code'])}</b>\n\n"
            "<blockquote>Unaweza kuchagua bidhaa ileile (⭐) au bidhaa nyingine yoyote. Utapata hatua ya uthibitisho kabla ya kutuma:</blockquote>",
            _RM(rows_r),
        )
        return

    if data.startswith("a:rpl:ask:"):
        parts_r = data.split(":")
        oid_r = int(parts_r[3]) if len(parts_r) > 3 and parts_r[3].isdigit() else 0
        npid_r = int(parts_r[4]) if len(parts_r) > 4 and parts_r[4].isdigit() else 0
        ord_r = await db.get_order(oid_r) if oid_r else None
        nprod_r = await db.get_product(npid_r) if npid_r else None
        if not ord_r or not nprod_r:
            await query.answer("Oda au bidhaa haikupatikana.", show_alert=True)
            return
        await query.answer()
        buyer_r = await db.get_user(int(ord_r["user_id"])) or {}
        b_lbl = str(buyer_r.get("full_name") or ord_r["user_id"])
        pt_n = str(nprod_r.get("product_type") or "ESIM").upper()
        stk_n = "Unlimited (Auto 3x-ui)" if pt_n == "XUI" else str(nprod_r.get("stock_count") or 0)
        from telegram import InlineKeyboardButton as _RB, InlineKeyboardMarkup as _RM
        kb_ask = _RM([
            [_RB(text="✅ Ndiyo, Replace & Tuma Sasa", callback_data=f"a:rpl:go:{oid_r}:{npid_r}")],
            [_RB(text="🔄 Chagua Bidhaa Nyingine", callback_data=f"a:rpl:pick:{oid_r}")],
            [_RB(text="❌ Ghairi", callback_data=f"a:ord:v:{oid_r}")],
        ])
        await _safe_edit(
            query,
            f"⚠️ <b>Thibitisha Replace — Oda #{esc(ord_r['order_code'])}</b>\n\n"
            "<blockquote>"
            f"👤 <b>Mteja:</b> {esc(b_lbl)} (<code>{ord_r['user_id']}</code>)\n"
            f"📦 <b>Bidhaa ya Zamani:</b> {esc(ord_r['product_name_snapshot'])}\n"
            f"➡️ <b>Bidhaa Mpya:</b> <b>{esc(nprod_r['name_en'])}</b> (<code>{esc(pt_n)}</code>)\n"
            f"📊 <b>Stoo Iliyopo:</b> {esc(stk_n)}\n\n"
            "Ukithibitisha, mteja atatumiwa bidhaa mpya ($0.00 replacement) papo hapo."
            "</blockquote>",
            kb_ask,
        )
        return

    if data.startswith("a:rpl:go:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        parts_r = data.split(":")
        oid_r = int(parts_r[3]) if len(parts_r) > 3 and parts_r[3].isdigit() else 0
        npid_r = int(parts_r[4]) if len(parts_r) > 4 and parts_r[4].isdigit() else 0
        res_r = await db.create_replacement_order_atomic(oid_r, npid_r, admin_id=user.id)
        if not res_r.get("ok"):
            err_r = res_r.get("error")
            msg_e = "⚠️ Bidhaa mpya haina stoo (Out of stock)!" if err_r == "out_of_stock" else f"⚠️ Imeshindikana: {err_r}"
            await query.answer(msg_e, show_alert=True)
            return

        orig_r = res_r["orig_order"]
        new_ord = res_r["order"]
        new_prod = res_r["new_product"]

        # Best-effort revoke ALL old 3x-ui clients if original order had any
        xui_c_r = context.application.bot_data.get("xui")
        await _delete_order_xui_clients(xui_c_r, orig_r, int(settings.xui_inbound_id or 0))

        delivered_ok = False
        u_lang_r = await db.get_user_lang(int(orig_r["user_id"]))
        if verifier is not None:
            if new_ord.get("fulfillment_mode") == "MANUAL":
                await verifier._notify_buyer_manual_pending(context.bot, new_ord, u_lang_r)
                delivered_ok = True
            else:
                delivered_ok = await verifier.deliver_and_mark(context.bot, new_ord, res_r["qr_items"])
        try:
            u_lang_r = await db.get_user_lang(int(orig_r["user_id"]))
            n_txt_r = (
                f"🔁 <b>Replacement Imekamilika!</b>\n\n"
                f"<blockquote>Oda yako <code>#{esc(orig_r['order_code'])}</code> imebadilishwa na bidhaa mpya: "
                f"<b>{esc(new_prod['name_en'])}</b> (Oda <code>#{esc(new_ord['order_code'])}</code>).</blockquote>"
                if u_lang_r == "sw"
                else f"🔁 <b>Order Replacement Complete!</b>\n\n"
                f"<blockquote>Your order <code>#{esc(orig_r['order_code'])}</code> has been replaced with "
                f"<b>{esc(new_prod['name_en'])}</b> (Order <code>#{esc(new_ord['order_code'])}</code>).</blockquote>"
            )
            await context.bot.send_message(chat_id=int(orig_r["chat_id"]), text=n_txt_r, parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001
            pass

        await record_audit(db, settings, user, "ORDER_REPLACE", orig_r["order_code"], f"new=#{new_ord['order_code']} prod={npid_r}")
        await query.answer("✅ Replacement imetumwa!" if delivered_ok else "⚠️ Oda imeundwa; utumaji unajaribiwa tena.")
        card_new = await _render_order_admin_card(db, int(new_ord["id"]))
        if card_new:
            await _safe_edit(query, "✅ <b>Replacement Imekamilika!</b>\n\n" + card_new[0], card_new[1])
        return

    # ---- Order Refund (Confirmation Prompt -> Wallet Credit or Manual Record) ----
    if data.startswith("a:ref:ask:"):
        oid_f = _arg(data, 3)
        ord_f = await db.get_order(int(oid_f)) if oid_f else None
        if not ord_f:
            await query.answer("Order not found.", show_alert=True)
            return
        if ord_f.get("refunded_at"):
            await query.answer("ℹ️ Oda hii tayari imerudishwa (Refunded).", show_alert=True)
            return
        if str(ord_f.get("status") or "").upper() != "PAID":
            await query.answer("⚠️ Oda hii haijalipwa (si PAID).", show_alert=True)
            return
        if str(ord_f.get("payment_method") or "").upper() == "REDEEM":
            await query.answer("⚠️ Oda ya bure (REDEEM) haiwezi kurefundiwa.", show_alert=True)
            return
        await query.answer()
        buyer_f = await db.get_user(int(ord_f["user_id"])) or {}
        b_lbl_f = str(buyer_f.get("full_name") or ord_f["user_id"])
        amt_f = str(ord_f.get("expected_amount") or "0.00")
        if str(ord_f.get("payment_method") or "").upper() in ("SELCOM_LIPA", "DALIPAY") and int(ord_f.get("expected_amount_tzs") or 0) > 0:
            _r_rt = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
            _eq_u = (Decimal(int(ord_f["expected_amount_tzs"])) / Decimal(max(1, int(_r_rt)))).quantize(Decimal("0.01"))
            try:
                _cap_u = Decimal(amt_f)
                if _cap_u > 0 and _eq_u > _cap_u:
                    _eq_u = _cap_u
            except InvalidOperation:
                pass
            amt_f = f"{max(Decimal('0.01'), _eq_u):.2f}"
        from telegram import InlineKeyboardButton as _FB, InlineKeyboardMarkup as _FM
        kb_f = _FM([
            [_FB(text=f"👛 Refund kwenda Wallet (${amt_f})", callback_data=f"a:ref:go:{oid_f}:wallet")],
            [_FB(text=f"💵 Record Manual Refund (${amt_f})", callback_data=f"a:ref:go:{oid_f}:manual")],
            [_FB(text="❌ Ghairi", callback_data=f"a:ord:v:{oid_f}")],
        ])
        await _safe_edit(
            query,
            f"💸 <b>Thibitisha Refund — Oda #{esc(ord_f['order_code'])}</b>\n\n"
            "<blockquote>"
            f"👤 <b>Mteja:</b> {esc(b_lbl_f)} (<code>{ord_f['user_id']}</code>)\n"
            f"📦 <b>Bidhaa:</b> {esc(ord_f['product_name_snapshot'])}\n"
            f"💰 <b>Kiasi cha Kurudisha:</b> <b>${esc(amt_f)} USDT</b>\n\n"
            "• <b>Wallet:</b> Inaongeza salio moja kwa moja kwenye wallet ya mteja ndani ya bot.\n"
            "• <b>Manual:</b> Inarekodi refund uliyotuma nje ya bot (M-Pesa/Selcom/Binance).\n"
            "<i>(Kama ni oda ya 3x-ui, client atazimwa kiotomatiki.)</i>"
            "</blockquote>",
            kb_f,
        )
        return

    if data.startswith("a:ref:go:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        parts_f = data.split(":")
        oid_f = int(parts_f[3]) if len(parts_f) > 3 and parts_f[3].isdigit() else 0
        mode_f = parts_f[4] if len(parts_f) > 4 else "wallet"
        res_f = await db.refund_order_atomic(oid_f, mode=mode_f, admin_id=user.id)
        if not res_f.get("ok"):
            await query.answer(f"⚠️ Refund imeshindikana: {res_f.get('error')}", show_alert=True)
            return

        ord_f = res_f["order"]
        amt_s_f = res_f["amount_usdt"]
        xui_c_f = context.application.bot_data.get("xui")
        _xui_del_cnt = await _delete_order_xui_clients(xui_c_f, ord_f, int(settings.xui_inbound_id or 0))

        try:
            u_lang_f = await db.get_user_lang(int(ord_f["user_id"]))
            if mode_f == "wallet":
                bal_note = f"\n👛 Salio Jipya la Wallet: <b>${esc(res_f['new_balance_usdt'])} USDT</b>" if res_f.get("new_balance_usdt") else ""
                c_msg_f = (
                    f"💸 <b>Refund Imekamilika — Oda #{esc(ord_f['order_code'])}</b>\n\n"
                    f"<blockquote>Kiasi cha <b>${esc(amt_s_f)} USDT</b> kimerudishwa kwenye Wallet yako ya bot.{bal_note}</blockquote>"
                    if u_lang_f == "sw"
                    else f"💸 <b>Refund Completed — Order #{esc(ord_f['order_code'])}</b>\n\n"
                    f"<blockquote><b>${esc(amt_s_f)} USDT</b> has been credited back to your bot wallet.{bal_note}</blockquote>"
                )
            else:
                c_msg_f = (
                    f"💸 <b>Refund Imerekodiwa — Oda #{esc(ord_f['order_code'])}</b>\n\n"
                    f"<blockquote>Refund yako ya <b>${esc(amt_s_f)} USDT</b> imethibitishwa na msimamizi (Manual Refund).</blockquote>"
                    if u_lang_f == "sw"
                    else f"💸 <b>Refund Recorded — Order #{esc(ord_f['order_code'])}</b>\n\n"
                    f"<blockquote>Your refund of <b>${esc(amt_s_f)} USDT</b> has been processed by admin.</blockquote>"
                )
            await context.bot.send_message(chat_id=int(ord_f["chat_id"]), text=c_msg_f, parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001
            pass

        await record_audit(db, settings, user, "ORDER_REFUND", ord_f["order_code"], f"${amt_s_f} mode={mode_f}")
        await query.answer(f"💸 Refund (${amt_s_f}) imekamilika!")
        card_f = await _render_order_admin_card(db, oid_f)
        if card_f:
            await _safe_edit(query, "✅ <b>Refund Imekamilika!</b>\n\n" + card_f[0], card_f[1])
        return

    # ---- Toggle Local Price Only (TZS Only, hides USDT even in English) ----
    if data.startswith("a:p:loc:"):
        pid_loc = _arg(data, 3)
        if not pid_loc:
            await query.answer()
            return
        new_loc = await db.toggle_product_local_price_only(int(pid_loc))
        if new_loc is None:
            await query.answer("Product not found.", show_alert=True)
            return
        await record_audit(db, settings, user, "PRODUCT_LOCAL_ONLY", f"prod:{pid_loc}", f"local_only={new_loc}")
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await query.answer("🇹🇿 Local Payment Only (TZS): ON" if new_loc else "🌐 USDT + TZS Mode: ON")
        prod_loc = await db.get_product(int(pid_loc))
        if prod_loc:
            bot_un = getattr(context.bot, "username", "") or ""
            card_l = await _render_product_card(db, settings, prod_loc, bot_username=bot_un)
            await _safe_edit(query, card_l, admin_product_detail_kb(prod_loc))
        return

    # ---- Admin Home ----
    if data == "a:home":
        clear_all_admin_states(context)
        await query.answer()
        await _safe_edit(query, await _render_admin_home(db, settings, is_owner=is_owner), await _home_kb(db, is_owner=is_owner))
        return

    if data.startswith("a:cat:"):
        if not is_owner:
            await query.answer("⛔ Owner only.", show_alert=True)
            return
        clear_all_admin_states(context)
        cat = data.split(":", 2)[2]
        await query.answer()
        txt, kb = await _render_admin_cat(db, settings, cat)
        await _safe_edit(query, txt, kb)
        return

    # ---- Products List ----
    if data == "a:prods":
        clear_all_admin_states(context)
        await query.answer()
        products = await db.list_products(include_inactive=True)
        await _safe_edit(
            query,
            "📦 <b>Manage Products</b>\n\n<blockquote>Tap a product to edit price, details, stock, or delete it.</blockquote>",
            admin_products_kb(products),
        )
        return

    # ---- Add Product Prompt ----
    if data == "a:p:add":
        await query.answer()
        context.user_data["admin_state"] = {"action": "add_product"}
        await _safe_edit(
            query,
            "➕ <b>Add New Product</b>\n\n"
            "<blockquote>"
            "Send product details separated by <code>|</code> in one message:\n\n"
            "<code>Name EN | Name SW | Price USDT | Desc EN | Desc SW | Category | Type</code>\n"
            "<i>(Category optional = Global. Type optional = ESIM; use CODE, FILE, MANUAL, XUI, XUI_FILE, or SSH_FILE)</i>\n\n"
            "<b>Example:</b>\n"
            "<code>Global eSIM — 60 Days | Global eSIM — Siku 60 | 18.00 | 60-day global roaming eSIM. | eSIM ya kimataifa siku 60.</code>"
            "</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Product View ----
    if data.startswith("a:p:v:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        bun = getattr(context.bot, "username", "") or ""
        text = await _render_product_card(db, settings, product, bot_username=bun)
        await _safe_edit(query, text, admin_product_detail_kb(product))
        return

    # ---- Featured product (the one blue product button customers see) ----
    if data.startswith("a:p:ft:"):
        pid = _arg(data, 3)
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        now_featured = await db.toggle_featured_product(pid)
        await query.answer(
            "⭐ Featured: customers see this product highlighted." if now_featured else "⭐ Featured removed.",
            show_alert=True,
        )
        await _safe_edit(query, await _render_product_card(db, settings, product, bot_username=getattr(context.bot, "username", "") or ""), admin_product_detail_kb(product))
        return

    # ---- Fixed TZS price of a product (Selcom) ----
    if data.startswith("a:p:tz:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        fixed = await db.get_product_tzs_price(pid)
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        auto = compute_tzs_amount(product["price_usdt"], rate, None)
        context.user_data["admin_state"] = {"action": "edit_tzs_price", "product_id": pid}
        await _safe_edit(
            query,
            "🇹🇿 <b>Selcom TZS Price</b>\n\n"
            "<blockquote>"
            f"Now: <b>{fmt_tzs(fixed) + ' TZS (fixed)' if fixed else fmt_tzs(auto) + ' TZS (auto: ' + esc(product['price_usdt']) + ' USDT × ' + str(rate) + ')'}</b>\n"
            "Send a fixed price in TZS (e.g. <code>25000</code>), or <code>-</code> to go back to "
            "USDT × rate.</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Toggle New-User Auto Redeem Code (ON/OFF & Source Control) ----
    if data == "a:newredeem" or data.startswith("a:nr:"):
        if data in ("a:nr:tg", "a:nr:res"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        if data == "a:nr:tg":
            cur_val = (await db.get_setting("new_user_auto_redeem", "0")).strip().lower()
            new_val = "0" if cur_val in ("1", "true", "on", "yes") else "1"
            await db.set_setting("new_user_auto_redeem", new_val)
            await record_audit(db, settings, user, "NEW_USER_REDEEM", f"enabled={new_val}")
            await query.answer(f"New-User Auto Redeem: {'ON' if new_val == '1' else 'OFF'}")
        elif data == "a:nr:fu":
            cur_fu = (await db.get_setting("welcome_followup_enabled", "1")).strip().lower()
            new_fu = "0" if cur_fu in ("1", "true", "on", "yes") else "1"
            await db.set_setting("welcome_followup_enabled", new_fu)
            await record_audit(db, settings, user, "NEW_USER_REDEEM", f"followup={new_fu}")
            await query.answer(f"12h Upsell Follow-up: {'ON' if new_fu == '1' else 'OFF'}")
        elif data == "a:nr:ch":
            ch_cfg = (await db.get_setting("welcome_channel_id", "")).strip() or (await db.get_setting("channel_board_chat_id", "")).strip()
            if not ch_cfg:
                await query.answer("Weka channel kwanza kwa amri: /gift_channel @ChannelYako", show_alert=True)
            else:
                cur_ch_on = (await db.get_setting("welcome_require_channel", "0")).strip().lower() in ("1", "true", "on", "yes")
                new_ch_on = "0" if cur_ch_on else "1"
                await db.set_setting("welcome_require_channel", new_ch_on)
                await record_audit(db, settings, user, "GIFT_CHANNEL_GATE", f"enabled={new_ch_on}")
                await query.answer(f"Channel-Join Gate: {'ON' if new_ch_on == '1' else 'OFF'}")
        elif data == "a:nr:res":
            cur_pid = int((await db.get_setting("new_user_redeem_product_id", "0")).strip() or "0")
            if cur_pid <= 0:
                await query.answer("Pick a specific product first before allowing non-reserved stock!", show_alert=True)
            else:
                cur_res = (await db.get_setting("new_user_redeem_reserved_only", "1")).strip().lower()
                new_res = "0" if cur_res in ("1", "true", "on", "yes") else "1"
                await db.set_setting("new_user_redeem_reserved_only", new_res)
                await record_audit(db, settings, user, "NEW_USER_REDEEM", f"reserved_only={new_res}")
                await query.answer(f"Reserved-Only: {'ON' if new_res == '1' else 'OFF'}")
        elif data.startswith("a:nr:p:"):
            try:
                chosen_pid = int(data.split(":")[3])
            except (IndexError, ValueError):
                chosen_pid = 0
            await db.set_setting("new_user_redeem_product_id", str(max(0, chosen_pid)))
            if chosen_pid <= 0:
                await db.set_setting("new_user_redeem_reserved_only", "1")
            await record_audit(db, settings, user, "NEW_USER_REDEEM", f"product_id={chosen_pid}")
            await query.answer("✅ Gift stock source updated!")
        else:
            await query.answer()

        info = await db.get_welcome_redeem_summary()
        fu_on = (await db.get_setting("welcome_followup_enabled", "1")).strip().lower() in ("1", "true", "on", "yes")
        ch_gate_on = (await db.get_setting("welcome_require_channel", "0")).strip().lower() in ("1", "true", "on", "yes")
        ch_gate_lbl = (await db.get_setting("welcome_channel_id", "")).strip() or (await db.get_setting("channel_board_chat_id", "")).strip() or "Not set"
        pending_gifts = await db.count_pending_welcome_gifts()
        st_lbl = "🟢 ON" if info["enabled"] else "🔴 OFF"
        res_lbl = "🔒 Reserved Only (Safe)" if info["reserved_only"] else "📦 All Stock in Chosen Product"
        prod_name = "Any Product (🔒 Reserved Only)"
        for pr in info["products"]:
            if pr["id"] == info["product_id"]:
                prod_name = pr["name_en"]
                break

        rows_kb = [
            [
                InlineKeyboardButton(
                    text=f"Power: {'🟢 ON -> Turn OFF' if info['enabled'] else '🔴 OFF -> Turn ON'}",
                    callback_data="a:nr:tg",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Mode: {'🔒 Reserved Only: ON' if info['reserved_only'] else '🔓 Reserved Only: OFF'}",
                    callback_data="a:nr:res",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"📣 12h Upsell Follow-up: {'🟢 ON' if fu_on else '🔴 OFF'}",
                    callback_data="a:nr:fu",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"📢 Channel-Join Gate: {'🟢 ON' if ch_gate_on else '🔴 OFF'} ({ch_gate_lbl[:16]})",
                    callback_data="a:nr:ch",
                )
            ],
            [
                InlineKeyboardButton(
                    text=("✅ " if info["product_id"] == 0 else "") + "🌐 Any Product (Reserved Only)",
                    callback_data="a:nr:p:0",
                )
            ],
        ]
        for pr in info["products"]:
            mark = "✅ " if pr["id"] == info["product_id"] else ""
            vis = "" if pr["is_active"] else " [Hidden]"
            rows_kb.append(
                [
                    InlineKeyboardButton(
                        text=f"{mark}📦 {pr['name_en'][:24]}{vis} (🔒{pr['reserved_ready']}/{pr['all_ready']})",
                        callback_data=f"a:nr:p:{pr['id']}",
                    )
                ]
            )
        rows_kb.append([InlineKeyboardButton(text="⬅️ Back to Admin", callback_data="a:home")])

        await _safe_edit(
            query,
            "🎁 <b>New-User Auto Redeem Settings</b>\n\n"
            "<blockquote>"
            f"⚡ <b>Status:</b> {st_lbl}\n"
            f"📦 <b>Source Product:</b> {esc(prod_name)}\n"
            f"🛡️ <b>Stock Filter:</b> {res_lbl}\n"
            f"🎟️ <b>Ready Gift Codes:</b> <b>{info['ready_count']}</b>"
            f"\n⏳ <b>Pending Unclaimed (24h Reclaim):</b> <b>{pending_gifts}</b>"
            f"\n📣 <b>12h Upsell Follow-up:</b> {'🟢 ON' if fu_on else '🔴 OFF'}"
            "</blockquote>\n"
            "<i>Only brand-new users pressing /start for the first time receive 1 code. "
            "Codes stay valid until redeemed and are locked from paid orders.</i>",
            InlineKeyboardMarkup(rows_kb),
        )
        return

    # ---- Toggle Product Type (ESIM <-> CODE) ----
    if data.startswith("a:p:tr:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        cur_on = bool(product.get("xui_trial_enabled"))
        new_on = not cur_on
        if new_on:
            if (product.get("product_type") or "").upper() != "XUI":
                await query.answer("⚠️ Badili Type ya bidhaa kuwa XUI kwanza.", show_alert=True)
                return
            if int(product.get("xui_inbound_id") or 0) <= 0:
                await query.answer("⚠️ Weka kwanza 3x-ui Inbound ID kwenye bidhaa hii.", show_alert=True)
                return
        await db.set_product_xui_trial(pid, new_on)
        await record_audit(db, settings, user, "PRODUCT_TRIAL", f"pid={pid} {'ON' if new_on else 'OFF'}")
        product = await db.get_product(pid)
        await query.answer("🎁 Free Trial: ON" if new_on else "🎁 Free Trial: OFF")
        await _safe_edit(
            query,
            await _render_product_card(db, settings, product),
            admin_product_detail_kb(product),
        )
        return

    if data.startswith("a:p:trl:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        cur_tgb = float(product.get("xui_trial_gb") or getattr(settings, "xui_trial_gb", 0.5) or 0.5)
        cur_thrs = int(product.get("xui_trial_hours") or getattr(settings, "xui_trial_hours", 24) or 24)
        context.user_data["admin_state"] = {"action": "set_xui_trial_prod", "product_id": pid}
        await _safe_edit(
            query,
            f"⏱️ <b>Free Trial Limit — {esc(product['name_en'])}</b>\n\n"
            "<blockquote>"
            f"📦 <b>Data:</b> <code>{cur_tgb:g} GB</code> · ⏳ <b>Muda:</b> <code>{cur_thrs}h</code>"
            "</blockquote>\n\n"
            "Tuma <code>GB | Masaa</code> kwa bidhaa hii (mfano <code>0.3 | 6</code> au <code>0.5 | 24</code>):\n"
            "• GB: <code>0.05 – 100</code>\n"
            "• Masaa: <code>1 – 720</code>\n"
            "• Tuma <code>DEFAULT</code> kurudisha chaguo la jumla.",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:p:v:{pid}")]]),
        )
        return

    if data.startswith("a:p:tp:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        cur_t = (product.get("product_type") or "ESIM").upper()
        if cur_t == "MANUAL" and product.get("vendor_id") is not None:
            await query.answer("⛔ Cannot switch type of a MANUAL vendor service.", show_alert=True)
            return
        _type_cycle = ("ESIM", "CODE", "FILE", "XUI", "XUI_FILE", "SSH_FILE", "MANUAL")
        new_t = _type_cycle[(_type_cycle.index(cur_t) + 1) % len(_type_cycle)] if cur_t in _type_cycle else "ESIM"
        await db.update_product_type(pid, new_t)
        await record_audit(db, settings, user, "PRODUCT_TYPE", f"pid={pid} {cur_t}->{new_t}")
        product = await db.get_product(pid)
        await query.answer(f"🏷️ Type switched to {new_t}!")
        if product:
            await _safe_edit(query, await _render_product_card(db, settings, product, bot_username=getattr(context.bot, "username", "") or ""), admin_product_detail_kb(product))
        return

    # ---- Edit Product Delivery Note ----
    if data.startswith("a:p:dn:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "edit_delivery_note", "product_id": pid}
        cur_dn = (product.get("delivery_note") or "").strip() or "(default)"
        await _safe_edit(
            query,
            f"📋 <b>Edit Delivery Note — {esc(product['name_en'])}</b>\n\n"
            f"<blockquote>Current: <i>{esc(cur_dn[:200])}</i>\n\n"
            "Send custom instructions shown at the bottom of the customer's delivery message "
            "(e.g. login steps, app link, or file guide).\n"
            "Send <code>-</code> to reset back to default.</blockquote>",
            admin_cancel_input_kb(f"a:p:v:{pid}"),
        )
        return

    # ---- F9: Edit Product Validity Days ----
    # ---- Generate 10 Branded Global eSIM UUIDs for .npvt/.npv4 files ----
    if data.startswith("a:xui:gen:"):
        pid_g = _arg(data, 3)
        from telegram import InlineKeyboardButton as _IB, InlineKeyboardMarkup as _IM
        from app.product_types import generate_global_esim_uuid
        uuids = [generate_global_esim_uuid() for _ in range(10)]
        raw_lines = "\n".join(f"{i}. <code>{u}</code>" for i, u in enumerate(uuids, 1))
        fn_lines = "\n".join(f"• <code>Global_eSIM_{u}.npvt</code>" for u in uuids[:5])
        await query.answer("🎲 UUID 10 mpya zimetengenezwa!")
        back_cb = f"a:p:v:{pid_g}" if pid_g else "a:prods"
        kb_g = _IM([
            [_IB(text="🎲 Zalisha 10 Nyingine", callback_data=f"a:xui:gen:{pid_g or 0}")],
            *([[_IB(text="📁 Pakia Mafaili (.npvt)", callback_data=f"a:s:up:{pid_g}")]] if pid_g else []),
            [_IB(text="⬅️ Rudi Kwenye Bidhaa", callback_data=back_cb)],
        ])
        await _safe_edit(
            query,
            "🎲 <b>Global eSIM UUIDs (Gusa Kunakili / Tap to Copy)</b>\n\n"
            f"<blockquote><b>1️⃣ Weka UUID hii ndani ya app ya NPV/Xray:</b>\n{raw_lines}</blockquote>\n\n"
            f"<blockquote><b>2️⃣ Hifadhi faili kwa jina lenye UUID yake (mfano):</b>\n{fn_lines}</blockquote>\n\n"
            "💡 <i>Kila UUID inaanza na <code>910ba1e5</code> (Global eS — halali 100% kwenye VMess/VLESS). Ukipakia faili kwenye bidhaa ya <code>XUI_FILE</code>, bot itasoma UUID na kuiwasha 3x-ui mteja akilipa!</i>",
            kb_g,
        )
        return

    if data.startswith("a:p:xui:"):
        pid = _arg(data, 3)
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        _st = context.application.bot_data["settings"]
        cur_ib = int(product.get("xui_inbound_id") or _st.xui_inbound_id or 1)
        cur_gb = float(product.get("xui_gb_limit") or 50)
        cur_pr = str((product.get("xui_protocol") if (product.get("product_type") or "").upper() in ("XUI", "XUI_FILE") else "") or _st.xui_protocol or "vmess")
        cur_h = str(product.get("xui_host") or _st.xui_host or "Default")
        cur_s = str(product.get("xui_sni") or "Auto")
        cur_pt = int(product.get("xui_port") or _st.xui_port or 443)
        context.user_data["admin_state"] = {"action": "set_xui_prod", "product_id": pid}
        await _safe_edit(
            query,
            f"🚀 <b>3x-ui Config — {esc(product['name_en'])}</b>\n\n"
            "<blockquote>"
            f"📥 <b>Inbound ID:</b> <code>{cur_ib}</code> · <b>GB:</b> <code>{cur_gb:g}</code> · <b>Proto:</b> <code>{esc(cur_pr)}</code>\n"
            f"📡 <b>Host:</b> <code>{esc(cur_h)}</code> · <b>SNI:</b> <code>{esc(cur_s)}</code> · <b>Port:</b> <code>{cur_pt}</code>"
            "</blockquote>\n\n"
            "Tuma kwa mpangilio huu (sehemu za mwisho ni hiari):\n"
            "<code>InboundID | GB | Protocol | Host | SNI | Port</code>\n\n"
            "• <b>Port 80 (WS bila TLS):</b> <code>101 | 50 | vmess | bug.com | g.rayoo.uk | 80</code>\n"
            "• <b>Port 443 (WS + TLS):</b> <code>101 | 50 | vmess | saily.com | g.rayoo.uk | 443</code>\n"
            "<i>Tumia <code>DEFAULT</code> kwenye Host/SNI/Port kurudisha chaguo la Setup.</i>",
            InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:p:v:{pid}")]]),
        )
        return

    if data.startswith("a:p:vd:"):
        pid = _arg(data, 3)
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        cur_v = int(product.get("validity_days") or 0)
        context.user_data["admin_state"] = {"action": "edit_validity_days", "product_id": pid}
        await _safe_edit(
            query,
            f"⏳ <b>Validity Days — {esc(product['name_en'])}</b>\n\n"
            f"<blockquote>Current: <b>{cur_v} days</b>\n"
            "Send number of days (e.g. <code>7</code>, <code>30</code>) to send automatic renewal reminders 1 day before expiry.\n"
            "Send <code>0</code> to disable renewal reminders for this product.</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Supplier Stock Batches (List & 1-Tap Disable) ----
    if data == "a:bat" or data.startswith("a:bat:"):
        import hashlib as _hashlib

        def _bkey(tag_val: str) -> str:
            return _hashlib.sha256(tag_val.encode("utf-8")).hexdigest()[:12]

        if data == "a:bat:prf":
            await query.answer()
            pr = await db.get_profit_report(default_tzs_rate=settings.usdt_to_tzs_rate)
            td, mo, al = pr["today"], pr["month"], pr["all"]
            b_lines = []
            for b in pr["batches"][:8]:
                if b["unit_cost"] > 0 or b["sold"] > 0:
                    b_lines.append(
                        f"• <code>{esc(b['batch_tag'])}</code> (${b['unit_cost']:.2f}/pc · sold {b['sold']})\n"
                        f"  Rev <b>${b['rev_usdt']:.2f}</b> − Cost ${b['cogs_usdt']:.2f} = <b>${b['profit_usdt']:.2f}</b>"
                    )
            batch_sec = "\n".join(b_lines) if b_lines else "<i>Weka 💰 Cost kwenye batches zako kuona faida kwa kila supplier.</i>"
            await _safe_edit(
                query,
                "📊 <b>Profit &amp; Margin Dashboard</b>\n\n"
                "<blockquote>"
                f"📅 <b>Leo ({td['costed_orders']}/{td['paid_orders']} costed):</b>\n"
                f"  Rev <b>${td['costed_rev_usdt']:.2f}</b> − COGS ${td['cogs_usdt']:.2f} = <b>${td['profit_usdt']:.2f}</b> ({td['margin_pct']}%)\n"
                f"🗓️ <b>Mwezi Huu ({mo['costed_orders']}/{mo['paid_orders']} costed):</b>\n"
                f"  Rev <b>${mo['costed_rev_usdt']:.2f}</b> − COGS ${mo['cogs_usdt']:.2f} = <b>${mo['profit_usdt']:.2f}</b> ({mo['margin_pct']}%)\n"
                f"📈 <b>Jumla ({al['costed_orders']}/{al['paid_orders']} costed):</b>\n"
                f"  Rev <b>${al['costed_rev_usdt']:.2f}</b> − COGS ${al['cogs_usdt']:.2f} = <b>${al['profit_usdt']:.2f}</b> ({al['margin_pct']}%)\n\n"
                f"🎁 <b>Gharama za Zawadi (Redeem COGS):</b> ${al['gift_cogs_usdt']:.2f} USDT\n"
                f"🏦 <b>Mtaji Kwenye Stoo Inayouzwa:</b> <b>${pr['inventory_cost_usdt']:.2f} USDT</b>\n"
                f"<i>(Selcom TZS imebadilishwa kwa rate {pr['tzs_rate']})</i>"
                "</blockquote>\n\n"
                f"🏷️ <b>Faida kwa Batch:</b>\n<blockquote>{batch_sec}</blockquote>",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton(text="🔄 Refresh", callback_data="a:bat:prf")],
                    [InlineKeyboardButton(text="⬅️ Stock Batches", callback_data="a:bat")],
                ]),
            )
            return

        if data.startswith("a:bat:cst:"):
            key = data.split(":", 3)[3] if len(data.split(":")) > 3 else ""
            batches = await db.list_stock_batches(limit=50)
            b = next((x for x in batches if _bkey(x["batch_tag"]) == key), None)
            if not b:
                await query.answer("Batch not found.", show_alert=True)
                return
            await query.answer()
            cur_c = Decimal(int(b.get("cost_units") or 0)) / Decimal(10000)
            context.user_data["admin_state"] = {"action": "set_batch_cost", "batch_tag": b["batch_tag"]}
            await _safe_edit(
                query,
                f"💰 <b>Set Unit Cost — Batch <code>{esc(b['batch_tag'])}</code></b>\n\n"
                f"<blockquote>Product: {esc(b['product_name'])}\n"
                f"Total items in batch: <b>{b['total']}</b> (🟢 {b['avail']} avail · ✅ {b['sold']} sold)\n"
                f"Current unit cost: <b>${cur_c:.2f} USDT</b>\n\n"
                "Send your purchase cost <b>per 1 item</b> in USDT (e.g. <code>0.75</code> or <code>2.50</code>).\n"
                "Send <code>0</code> to clear cost.</blockquote>",
                admin_cancel_input_kb("a:stock"),
            )
            return

        if data.startswith("a:bat:exp:"):
            key = data.split(":", 3)[3] if len(data.split(":")) > 3 else ""
            batches = await db.list_stock_batches(limit=50)
            b = next((x for x in batches if _bkey(x["batch_tag"]) == key), None)
            if not b:
                await query.answer("Batch not found.", show_alert=True)
                return
            await query.answer()
            context.user_data["admin_state"] = {"action": "set_batch_expiry", "batch_tag": b["batch_tag"]}
            await _safe_edit(
                query,
                f"⏰ <b>Set Stock Expiry — Batch <code>{esc(b['batch_tag'])}</code></b>\n\n"
                f"<blockquote>Product: {esc(b['product_name'])}\n"
                f"🟢 Available items affected: <b>{b['avail']}</b>\n\n"
                "Send days from today (e.g. <code>7</code>, <code>30</code>) OR exact UTC date "
                "(e.g. <code>2026-12-31</code>).\n"
                "Send <code>-</code> or <code>0</code> to clear expiry.\n"
                "<i>Expired unsold items auto-disable before sale; you get a 3-day warning.</i></blockquote>",
                admin_cancel_input_kb("a:stock"),
            )
            return

        if data.startswith("a:bat:dis:"):
            key = data.split(":", 3)[3] if len(data.split(":")) > 3 else ""
            batches = await db.list_stock_batches(limit=50)
            b = next((x for x in batches if _bkey(x["batch_tag"]) == key), None)
            if not b:
                await query.answer("Batch not found.", show_alert=True)
                return
            await query.answer()
            await _safe_edit(
                query,
                f"🚫 <b>Disable Entire Batch <code>{esc(b['batch_tag'])}</code>?</b>\n\n"
                f"<blockquote>Product: {esc(b['product_name'])}\n"
                f"🟢 Available items to disable: <b>{b['avail']}</b>\n"
                f"✅ Already sold (untouched): <b>{b['sold']}</b>\n\n"
                "All unsold items in this batch will be disabled immediately so they are never sold.</blockquote>",
                InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(text="✅ Yes, Disable Batch", callback_data=f"a:bat:disc:{key}"),
                        InlineKeyboardButton(text="❌ Cancel", callback_data="a:bat"),
                    ]
                ]),
            )
            return
        if data.startswith("a:bat:disc:"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
            key = data.split(":", 3)[3] if len(data.split(":")) > 3 else ""
            batches = await db.list_stock_batches(limit=50)
            b = next((x for x in batches if _bkey(x["batch_tag"]) == key), None)
            if not b:
                await query.answer("Batch not found.", show_alert=True)
                return
            tag = b["batch_tag"]
            n_dis = await db.disable_stock_batch(tag)
            await record_audit(db, settings, user, "BATCH_DISABLE", tag, f"disabled={n_dis}")
            await query.answer(f"🚫 Disabled {n_dis} unsold items in {tag}.", show_alert=True)
        else:
            await query.answer()

        batches = await db.list_stock_batches(limit=15)
        if not batches:
            body = "<i>Hakuna stock batches zilizowekewa tag bado. Tumia kitufe cha 🏷️ Set Batch Tag wakati wa kupakia stoo.</i>"
            rows_b = [
                [InlineKeyboardButton(text="📊 Profit & Margin Report", callback_data="a:bat:prf")],
                [InlineKeyboardButton(text="⬅️ Store & Stock", callback_data="a:cat:store")],
            ]
        else:
            lines_b = []
            rows_b = []
            for b in batches:
                bk = _bkey(b["batch_tag"])
                exp_s = (
                    f" · ⏰ {datetime.fromtimestamp(int(b['next_exp']), timezone.utc).strftime('%Y-%m-%d')}"
                    if b.get("next_exp")
                    else ""
                )
                c_u = int(b.get("cost_units") or 0)
                cost_s = f" · 💵 ${Decimal(c_u) / Decimal(10000):.2f}/pc" if c_u > 0 else ""
                lines_b.append(
                    f"• <code>{esc(b['batch_tag'])}</code> ({esc(b['product_name'][:24])})\n"
                    f"  🟢 {b['avail']} avail · ✅ {b['sold']} sold · 🚫 {b['dis']} dis{cost_s}{exp_s}"
                )
                if int(b["avail"] or 0) > 0:
                    rows_b.append([
                        InlineKeyboardButton(
                            text=f"🚫 {b['batch_tag'][:13]} ({b['avail']})",
                            callback_data=f"a:bat:dis:{bk}",
                        ),
                        InlineKeyboardButton(text="⏰ Exp", callback_data=f"a:bat:exp:{bk}"),
                        InlineKeyboardButton(text="💰 Cost", callback_data=f"a:bat:cst:{bk}"),
                    ])
                else:
                    rows_b.append([
                        InlineKeyboardButton(
                            text=f"💰 Set Cost: {b['batch_tag'][:20]}",
                            callback_data=f"a:bat:cst:{bk}",
                        )
                    ])
            body = "\n".join(lines_b)
            rows_b.append([InlineKeyboardButton(text="📊 Profit & Margin Report", callback_data="a:bat:prf")])
            rows_b.append([InlineKeyboardButton(text="⬅️ Store & Stock", callback_data="a:cat:store")])
        await _safe_edit(
            query,
            f"🏷️ <b>Supplier Stock Batches ({len(batches)})</b>\n\n<blockquote>{body}</blockquote>",
            InlineKeyboardMarkup(rows_b),
        )
        return

    # ---- Loyalty Tiers & Auto-Cashback Config (F10) ----
    if data == "a:loy" or data.startswith("a:loy:"):
        if data in ("a:loy:off", "a:loy:def", "a:loy:set"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        if data == "a:loy:off":
            await db.set_loyalty_tiers("")
            await record_audit(db, settings, user, "LOYALTY_SET", "OFF")
            await query.answer("🔴 Loyalty Cashback OFF")
        elif data == "a:loy:def":
            await db.set_loyalty_tiers("15:2,50:4,100:6")
            await record_audit(db, settings, user, "LOYALTY_SET", "15:2,50:4,100:6")
            await query.answer("🟢 Preset ON: $15→2%, $50→4%, $100→6%")
        elif data == "a:loy:set":
            await query.answer()
            context.user_data["admin_state"] = {"action": "edit_loyalty_tiers"}
            await _safe_edit(
                query,
                "🏆 <b>Custom Loyalty Cashback Tiers</b>\n\n"
                "<blockquote>Send tiers as <code>SPEND_USDT:CASHBACK_PCT,...</code> (max 15%)\n\n"
                "<b>Examples:</b>\n"
                "• <code>15:2,50:4,100:6</code> (Bronze $15+ → 2%, Silver $50+ → 4%, Gold $100+ → 6%)\n"
                "• <code>10:3,40:5,100:8</code>\n"
                "• <code>-</code> to turn OFF</blockquote>",
                admin_cancel_input_kb("a:home"),
            )
            return
        else:
            await query.answer()

        lsum = await db.get_loyalty_summary(default_tzs_rate=settings.usdt_to_tzs_rate)
        if lsum["enabled"]:
            badges = ("🥉 Bronze", "🥈 Silver", "🥇 Gold", "💎 Platinum")
            t_lines = [
                f"• <b>{badges[min(i, 3)]}:</b> ${sp:.2f}+ spend → <b>{pct}%</b> cashback"
                for i, (sp, pct) in enumerate(lsum["tiers"])
            ]
            tc = lsum["tier_counts"]
            mem_s = " · ".join(f"{k}: <b>{v}</b>" for k, v in tc.items()) if tc else "<i>Bado hakuna wateja waliofikia ngazi</i>"
            st_block = (
                "📌 <b>Status:</b> 🟢 <b>ON</b>\n"
                + "\n".join(t_lines)
                + f"\n\n👥 <b>Members:</b> {mem_s}\n"
                + f"💸 <b>Total Cashback Paid:</b> <b>${lsum['total_cashback_usdt']:.2f} USDT</b> ({lsum['cashback_tx_count']} payouts)"
            )
        else:
            st_block = (
                "📌 <b>Status:</b> 🔴 <b>OFF</b>\n\n"
                f"💸 <b>Historical Cashback Paid:</b> ${lsum['total_cashback_usdt']:.2f} USDT ({lsum['cashback_tx_count']} payouts)"
            )
        await _safe_edit(
            query,
            "🏆 <b>Loyalty Tiers &amp; Auto-Cashback</b>\n\n"
            f"<blockquote>{st_block}</blockquote>\n"
            "<i>Automatically rewards repeat buyers with Wallet cashback on new Binance Pay, BEP20 &amp; Selcom orders "
            "(excludes Redeem &amp; Wallet orders to prevent loops).</i>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton(text="🟢 Preset ($15:2%, $50:4%, $100:6%)", callback_data="a:loy:def")],
                [InlineKeyboardButton(text="✏️ Custom Tiers", callback_data="a:loy:set")],
                [InlineKeyboardButton(text="🔴 Turn OFF", callback_data="a:loy:off")],
                [InlineKeyboardButton(text="⬅️ Promo & Growth", callback_data="a:cat:promo")],
            ]),
        )
        return

    # ---- Scheduled Flash Sales Config (F9) ----
    if data == "a:fl" or data.startswith("a:fl:"):
        import time as _time
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        from app.pricing import format_flash_scope

        try:
            disp_tz = ZoneInfo(settings.display_timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            disp_tz = timezone.utc

        if data in ("a:fl:off", "a:fl:set") or data.startswith("a:fl:q:"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        if data == "a:fl:off":
            await db.set_flash_sale(None)
            await record_audit(db, settings, user, "FLASH_SALE_OFF")
            await query.answer("🔴 Flash Sale imezimwa.")
            from app.channel_board import expire_flash_sale_channel_posts, maybe_refresh_channel_board_debounced
            await expire_flash_sale_channel_posts(context.bot, db, settings, force=True)
            await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        elif data.startswith("a:fl:q:"):
            parts_fl = data.split(":")
            try:
                q_pct = max(1, min(75, int(parts_fl[3])))
                q_hrs = max(1, min(720, int(parts_fl[4])))
            except (IndexError, ValueError):
                await query.answer("Invalid preset.", show_alert=True)
                return
            now_s = int(_time.time())
            cfg_q = {
                "active": True,
                "pct": q_pct,
                "start_ts": now_s,
                "end_ts": now_s + q_hrs * 3600,
                "scope": "ALL",
                "title": f"Flash -{q_pct}%",
            }
            await db.set_flash_sale(cfg_q)
            await record_audit(db, settings, user, "FLASH_SALE_START", f"-{q_pct}% {q_hrs}h ALL")
            await query.answer(f"⚡ Flash Sale -{q_pct}% imewashwa kwa saa {q_hrs}!")
            from app.channel_board import maybe_refresh_channel_board_debounced
            await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        elif data == "a:fl:set":
            await query.answer()
            context.user_data["admin_state"] = {"action": "set_flash_sale"}
            tz_lbl = esc(settings.display_timezone)
            await _safe_edit(
                query,
                "🗓️ <b>Schedule Custom Flash Sale</b>\n\n"
                "<blockquote>Send ONE of these formats:\n\n"
                "<b>1) Start Now (Hours):</b>\n"
                "<code>PCT | HOURS</code>  au  <code>PCT | HOURS | SCOPE</code>\n"
                "Mfano: <code>15 | 24</code> au <code>20 | 48 | Global</code> au <code>25 | 12 | #3</code>\n\n"
                f"<b>2) Scheduled Window ({tz_lbl}):</b>\n"
                "<code>PCT | YYYY-MM-DD HH:MM | YYYY-MM-DD HH:MM | SCOPE</code>\n"
                "Mfano: <code>15 | 2026-11-27 18:00 | 2026-11-29 23:59 | ALL</code>\n\n"
                "<i>SCOPE hiari: ALL, jina la kategoria (mf. Global), au #ID ya bidhaa.</i></blockquote>",
                admin_cancel_input_kb("a:home"),
            )
            return
        else:
            await query.answer()

        cfg = await db.get_flash_sale()
        now_s = int(_time.time())
        if not cfg:
            st_block = "📌 <b>Status:</b> 🔴 <b>OFF</b>\n\n<i>Hakuna Flash Sale inayoendelea au iliyopangwa.</i>"
        else:
            s_ts, e_ts = int(cfg["start_ts"]), int(cfg["end_ts"])
            s_str = datetime.fromtimestamp(s_ts, disp_tz).strftime("%Y-%m-%d %H:%M %Z")
            e_str = datetime.fromtimestamp(e_ts, disp_tz).strftime("%Y-%m-%d %H:%M %Z")
            if now_s < s_ts:
                st_lbl = "🗓️ <b>SCHEDULED</b>"
            elif now_s < e_ts:
                rem_h = max(1, (e_ts - now_s) // 3600)
                st_lbl = f"🟢 <b>LIVE NOW</b> (~{rem_h}h left)"
            else:
                st_lbl = "⌛ <b>ENDED</b>"
            st_block = (
                f"📌 <b>Status:</b> {st_lbl}\n"
                f"💸 <b>Discount:</b> <b>-{cfg['pct']}%</b>\n"
                f"🎯 <b>Scope:</b> {esc(format_flash_scope(cfg.get('scope')))}\n"
                f"▶️ <b>Start:</b> <code>{esc(s_str)}</code>\n"
                f"⏹️ <b>End:</b> <code>{esc(e_str)}</code>"
            )
        await _safe_edit(
            query,
            "⚡ <b>Scheduled Flash Sales</b>\n\n"
            f"<blockquote>{st_block}</blockquote>\n"
            "<i>Applies automatically to USDT, Wallet &amp; Selcom TZS prices and reverts when time ends. "
            "VIP resellers automatically keep whichever discount is higher.</i>",
            InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(text="⚡ -10% (24h)", callback_data="a:fl:q:10:24"),
                    InlineKeyboardButton(text="⚡ -15% (48h)", callback_data="a:fl:q:15:48"),
                    InlineKeyboardButton(text="⚡ -20% (72h)", callback_data="a:fl:q:20:72"),
                ],
                [InlineKeyboardButton(text="🗓️ Custom Schedule / Scope", callback_data="a:fl:set")],
                *([[InlineKeyboardButton(text="📣 Tangaza Flash Sale Kwenye Channel", callback_data="cb:anfl")]] if cfg else []),
                [InlineKeyboardButton(text="🔴 Turn OFF / Clear", callback_data="a:fl:off")],
                [InlineKeyboardButton(text="⬅️ Promo & Growth", callback_data="a:cat:promo")],
            ]),
        )
        return

    # ---- Bundle Bulk Discounts Config ----
    if data == "a:bnd" or data.startswith("a:bnd:"):
        from app.pricing import format_bundle_tiers, parse_bundle_tiers
        if data in ("a:bnd:off", "a:bnd:def", "a:bnd:set"):
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        if data == "a:bnd:off":
            await db.set_setting("bundle_tiers", "")
            await record_audit(db, settings, user, "BUNDLE_TIERS_SET", "OFF")
            await query.answer("🔴 Bundle discounts OFF")
        elif data == "a:bnd:def":
            await db.set_setting("bundle_tiers", "3:5,5:10")
            await record_audit(db, settings, user, "BUNDLE_TIERS_SET", "3:5,5:10")
            await query.answer("🟢 Preset enabled: 3+ → 5%, 5+ → 10%")
        elif data == "a:bnd:set":
            await query.answer()
            context.user_data["admin_state"] = {"action": "edit_bundle_tiers"}
            await _safe_edit(
                query,
                "📦 <b>Custom Bundle Discount Tiers</b>\n\n"
                "<blockquote>Send tiers as <code>QTY:PERCENT,QTY:PERCENT</code>\n\n"
                "<b>Examples:</b>\n"
                "• <code>3:5,5:10,10:15</code> (3+ = 5% off, 5+ = 10% off, 10+ = 15% off)\n"
                "• <code>-</code> to turn OFF</blockquote>",
                admin_cancel_input_kb("a:home"),
            )
            return
        else:
            await query.answer()
        tiers = await db.get_bundle_tiers()
        status_s = (
            "🟢 <b>ON:</b> " + ", ".join(f"<b>{q}+</b> → -{p}%" for q, p in tiers)
            if tiers
            else "🔴 <b>OFF</b>"
        )
        await _safe_edit(
            query,
            "📦 <b>Bundle Bulk Discounts</b>\n\n"
            f"<blockquote>Status: {status_s}\n\n"
            "Automatic volume discount for all buyers choosing 2x–10x quantity "
            "(VIP resellers automatically get whichever discount is higher).</blockquote>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton(text="🟢 Enable Preset (3+:5%, 5+:10%)", callback_data="a:bnd:def")],
                [InlineKeyboardButton(text="✏️ Custom Tiers", callback_data="a:bnd:set")],
                [InlineKeyboardButton(text="🔴 Turn OFF", callback_data="a:bnd:off")],
                [InlineKeyboardButton(text="⬅️ Promo & Growth", callback_data="a:cat:promo")],
            ]),
        )
        return

    # ---- Post-Purchase Feedback & F9 Renew Controls ----
    if data == "a:lcy" or data.startswith("a:lcy:"):
        if data == "a:lcy:fb":
            cur_f = (await db.get_setting("feedback_enabled", "1")) == "1"
            await db.set_setting("feedback_enabled", "0" if cur_f else "1")
            await query.answer("Feedback OFF" if cur_f else "Feedback ON")
        elif data == "a:lcy:rn":
            cur_r = (await db.get_setting("renew_enabled", "1")) == "1"
            await db.set_setting("renew_enabled", "0" if cur_r else "1")
            await query.answer("Renew Reminders OFF" if cur_r else "Renew Reminders ON")
        else:
            await query.answer()
        fb_on = (await db.get_setting("feedback_enabled", "1")) == "1"
        rn_on = (await db.get_setting("renew_enabled", "1")) == "1"
        fstats = await db.get_feedback_stats()
        await _safe_edit(
            query,
            "⭐ <b>Post-Purchase Feedback &amp; Renewals</b>\n\n"
            "<blockquote>"
            f"⭐ <b>24h Feedback Check-In:</b> {'🟢 ON' if fb_on else '🔴 OFF'}\n"
            f"   👍 Positive: <b>{fstats['good']}</b> | ⚠️ Issues Reported: <b>{fstats['issue']}</b>\n\n"
            f"🔄 <b>Renewal Reminders (F9):</b> {'🟢 ON' if rn_on else '🔴 OFF'}\n"
            "   <i>Set Validity Days per product under Store &amp; Stock → Products.</i>"
            "</blockquote>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton(text=f"⭐ Feedback Check-In: {'🟢 ON' if fb_on else '🔴 OFF'}", callback_data="a:lcy:fb")],
                [InlineKeyboardButton(text=f"🔄 Renewal Reminders: {'🟢 ON' if rn_on else '🔴 OFF'}", callback_data="a:lcy:rn")],
                [InlineKeyboardButton(text="⬅️ Promo & Growth", callback_data="a:cat:promo")],
            ]),
        )
        return

    # ---- Set Upload Batch Tag ----
    if data.startswith("a:s:tag:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        cur_st = context.user_data.get("admin_state") or {}
        added_so_far = int(cur_st.get("added", 0)) if isinstance(cur_st, dict) else 0
        await query.answer()
        context.user_data["admin_state"] = {
            "action": "set_upload_batch_tag",
            "product_id": pid,
            "added": added_so_far,
        }
        await _safe_edit(
            query,
            "🏷️ <b>Set Supplier Batch Tag</b>\n\n"
            "<blockquote>Send a short tag name for this upload session (e.g. <code>SupplierA-Nov26</code>).\n"
            "Every item uploaded next will carry this tag so you can disable the whole batch in 1 tap if faulty.\n"
            "Send <code>-</code> to clear the tag.</blockquote>",
            admin_cancel_input_kb("a:stock"),
        )
        return

    # ---- Edit Product Category (2.6) ----
    # ---- Bulk Country Lock (All Products) & Promo Code Country Lock ----
    if data == "a:p:lkall" or data.startswith("a:pa:lk") or data.startswith("a:cp:lk"):
        from app.country_lock import REGION_LABELS, format_country_lock_label, normalize_prefixes, toggle_country_code
        from app.keyboards import admin_country_lock_kb, admin_country_page_kb, admin_country_regions_kb

        is_cp = data.startswith("a:cp:")
        prefix = "a:cp" if is_cp else "a:pa"
        parts = data.split(":")
        sub = "lk" if data == "a:p:lkall" else (parts[2] if len(parts) > 2 else "lk")
        tid = 0 if not is_cp else (_arg(data, 3) or 0)

        if is_cp:
            cp = await db.get_coupon_by_id(tid)
            if not cp:
                await query.answer("Promo code not found.", show_alert=True); return
            title = f"Promo {cp['code']}"
            cur_p = (cp.get("allowed_country_prefixes") or "").strip()
            back_cb, back_lbl = "a:cp", "⬅️ Rudi Promo Codes"
        else:
            title = "ALL Products (Bidhaa Zote)"
            cur_p = (await db.get_setting("bulk_country_lock", "")).strip()
            back_cb, back_lbl = "a:prods", "⬅️ Rudi Bidhaa"

        if sub == "lks":
            raw_val = parts[4] if len(parts) > 4 else ""
            norm = normalize_prefixes(raw_val)
            if norm is None:
                await query.answer("Invalid prefix.", show_alert=True); return
            if is_cp:
                await db.set_coupon_country_lock(tid, norm)
                await query.answer(f"🔒 {title}: {format_country_lock_label(norm, 'en')}", show_alert=True)
                coupons = await db.list_coupons()
                await _safe_edit(query, "🏷️ <b>Promo Codes / Coupons</b>", admin_coupons_kb(coupons))
            else:
                cnt = await db.set_all_products_country_lock(norm)
                await db.set_setting("bulk_country_lock", norm)
                await query.answer(f"🔒 Updated {cnt} products: {format_country_lock_label(norm, 'en')}", show_alert=True)
                products = await db.list_products(include_inactive=True)
                await _safe_edit(query, "📦 <b>Manage Products</b>", admin_products_kb(products))
            return

        if sub in ("lkc", "lkb"):
            await query.answer()
            is_blk = (sub == "lkb")
            act = ("edit_cp_country_block" if is_blk else "edit_cp_country_lock") if is_cp else ("edit_all_country_block" if is_blk else "edit_all_country_lock")
            context.user_data["admin_state"] = {"action": act, "target_id": tid}
            txt = (
                f"🚫 <b>Andika Nchi za Kuzuia (Except) — {esc(title)}</b>\n\n<blockquote>Tuma jina la nchi, kifupi, au msimbo (mf. <code>Tanzania</code>, <code>India, Nigeria</code>, au <code>+255</code>). Tuma <code>global</code> kuondoa lock.</blockquote>"
                if is_blk else
                f"🔒 <b>Andika Nchi Zinazoruhusiwa (Allow) — {esc(title)}</b>\n\n<blockquote>Tuma jina la nchi, kifupi, au msimbo (mf. <code>Tanzania</code>, <code>Kenya, Uganda</code>, au <code>+255</code>). Tuma <code>global</code> kuondoa lock.</blockquote>"
            )
            await _safe_edit(query, txt, admin_cancel_input_kb(back_cb))
            return

        if sub == "lkr":
            mode = parts[4] if len(parts) > 4 and parts[4] in ("a", "b") else "a"
            await query.answer()
            hdr = "🚫 <b>Zuia Nchi (Except) — Chagua Kanda</b>" if mode == "b" else "🔒 <b>Ruhusu Nchi (Allow Only) — Chagua Kanda</b>"
            await _safe_edit(
                query,
                f"{hdr}\n🎯 {esc(title)}\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\nChagua kanda kisha bonyeza nchi moja au nyingi:</blockquote>",
                admin_country_regions_kb(tid, mode, prefix=prefix),
            )
            return

        if sub in ("lkp", "lkt"):
            mode = parts[4] if len(parts) > 4 and parts[4] in ("a", "b") else "a"
            region = parts[5] if len(parts) > 5 else "af1"
            page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
            if sub == "lkt" and len(parts) > 7:
                new_p = toggle_country_code(cur_p, parts[7], mode)
                if is_cp:
                    await db.set_coupon_country_lock(tid, new_p)
                else:
                    await db.set_all_products_country_lock(new_p)
                    await db.set_setting("bulk_country_lock", new_p)
                cur_p = new_p
                await query.answer(f"Updated: {format_country_lock_label(cur_p, 'en')}")
            else:
                await query.answer()
            rtitle = REGION_LABELS.get(region, region)
            mlbl = "🚫 Zuia (Except)" if mode == "b" else "🔒 Ruhusu Pekee (Allow)"
            await _safe_edit(
                query,
                f"{mlbl} — <b>{esc(rtitle)}</b>\n🎯 {esc(title)}\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\nBonyeza nchi kuongeza au kuondoa:</blockquote>",
                admin_country_page_kb(tid, mode, region, page, cur_p, prefix=prefix),
            )
            return

        await query.answer()
        await _safe_edit(
            query,
            f"🔒 <b>Country Lock — {esc(title)}</b>\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\n\n• <b>🔒 Allow:</b> Nchi ulizochagua pekee.\n• <b>🚫 Except:</b> Dunia nzima ISIPOKUWA nchi ulizozuia.</blockquote>",
            admin_country_lock_kb(tid, cur_p, prefix=prefix, back_cb=back_cb, back_label=back_lbl),
        )
        return

    if data.startswith("a:p:lks:"):
        parts, pid = data.split(":"), _arg(data, 3)
        raw_val = parts[4] if len(parts) > 4 else ""
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True); return
        from app.country_lock import format_country_lock_label, normalize_prefixes
        norm = normalize_prefixes(raw_val)
        if norm is None:
            await query.answer("Invalid prefix.", show_alert=True); return
        await db.set_product_country_lock(pid, norm)
        product = await db.get_product(pid)
        await query.answer(f"🔒 Updated: {format_country_lock_label(norm, 'en')}", show_alert=True)
        if product:
            await _safe_edit(query, await _render_product_card(db, settings, product, bot_username=getattr(context.bot, "username", "") or ""), admin_product_detail_kb(product))
        return

    if data.startswith("a:p:lkr:"):
        parts, pid = data.split(":"), _arg(data, 3)
        mode = parts[4] if len(parts) > 4 and parts[4] in ("a", "b") else "a"
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True); return
        await query.answer()
        from app.country_lock import format_country_lock_label
        from app.keyboards import admin_country_regions_kb
        cur_p = (product.get("allowed_country_prefixes") or "").strip()
        hdr = "🚫 <b>Zuia Nchi (Except) — Chagua Kanda</b>" if mode == "b" else "🔒 <b>Ruhusu Nchi (Allow Only) — Chagua Kanda</b>"
        await _safe_edit(
            query,
            f"{hdr}\n📦 {esc(product['name_en'])}\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\nChagua kanda kisha bonyeza nchi moja au nyingi:</blockquote>",
            admin_country_regions_kb(pid, mode),
        )
        return

    if data.startswith("a:p:lkp:") or data.startswith("a:p:lkt:"):
        parts, pid = data.split(":"), _arg(data, 3)
        mode = parts[4] if len(parts) > 4 and parts[4] in ("a", "b") else "a"
        region = parts[5] if len(parts) > 5 else "af1"
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True); return
        from app.country_lock import REGION_LABELS, format_country_lock_label, toggle_country_code
        from app.keyboards import admin_country_page_kb
        cur_p = (product.get("allowed_country_prefixes") or "").strip()
        if data.startswith("a:p:lkt:") and len(parts) > 7:
            code = parts[7]
            new_p = toggle_country_code(cur_p, code, mode)
            await db.set_product_country_lock(pid, new_p)
            cur_p = new_p
            await query.answer(f"Updated: {format_country_lock_label(cur_p, 'en')}")
        else:
            await query.answer()
        rtitle = REGION_LABELS.get(region, region)
        mlbl = "🚫 Zuia (Except)" if mode == "b" else "🔒 Ruhusu Pekee (Allow)"
        await _safe_edit(
            query,
            f"{mlbl} — <b>{esc(rtitle)}</b>\n📦 {esc(product['name_en'])}\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\nBonyeza nchi kuongeza au kuondoa (unaweza kuchagua zaidi ya moja):</blockquote>",
            admin_country_page_kb(pid, mode, region, page, cur_p),
        )
        return

    if data.startswith("a:p:lkc:") or data.startswith("a:p:lkb:"):
        pid = _arg(data, 3)
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True); return
        await query.answer()
        is_blk = data.startswith("a:p:lkb:")
        context.user_data["admin_state"] = {"action": "edit_country_block" if is_blk else "edit_country_lock", "product_id": pid}
        txt = (
            f"🚫 <b>Andika Nchi za Kuzuia (Except) — {esc(product['name_en'])}</b>\n\n<blockquote>Tuma jina la nchi, kifupi, au msimbo (mf. <code>Tanzania</code>, <code>India, Nigeria</code>, au <code>+255,+234</code>). Tuma <code>global</code> kuondoa lock.</blockquote>"
            if is_blk else
            f"🔒 <b>Andika Nchi Zinazoruhusiwa (Allow) — {esc(product['name_en'])}</b>\n\n<blockquote>Tuma jina la nchi, kifupi, au msimbo (mf. <code>Tanzania</code>, <code>Kenya, Uganda</code>, <code>Germany, UAE</code>, au <code>+255</code>). Tuma <code>global</code> kuondoa lock.</blockquote>"
        )
        await _safe_edit(query, txt, admin_cancel_input_kb(f"a:p:v:{pid}"))
        return

    if data.startswith("a:p:lk:"):
        pid = _arg(data, 3)
        product = await db.get_product(pid) if pid is not None else None
        if not product:
            await query.answer("Product not found.", show_alert=True); return
        await query.answer()
        from app.country_lock import format_country_lock_label
        from app.keyboards import admin_country_lock_kb
        cur_p = (product.get("allowed_country_prefixes") or "").strip()
        await _safe_edit(
            query,
            f"🔒 <b>Country Lock — {esc(product['name_en'])}</b>\n\n<blockquote><b>Hali ya sasa:</b> {esc(format_country_lock_label(cur_p, 'en'))}\n\n• <b>🔒 Allow:</b> Nchi ulizochagua pekee ndizo zitanunua.\n• <b>🚫 Except:</b> Dunia nzima itanunua ISIPOKUWA nchi ulizozuia.</blockquote>",
            admin_country_lock_kb(pid, cur_p),
        )
        return

    if data.startswith("a:p:cat:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Product not found.", show_alert=True)
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "edit_category", "product_id": pid}
        cur_cat = product.get("category") or "Global"
        await _safe_edit(
            query,
            f"🌍 <b>Edit Category — {esc(product['name_en'])}</b>\n\n"
            f"<blockquote>Current: <b>{esc(cur_cat)}</b>\n"
            "Send the new category name (e.g. <code>Global</code>, <code>Africa</code>, <code>Europe</code>, <code>USA</code>, <code>Asia</code>).</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Edit Price Prompt ----
    if data.startswith("a:p:ep:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "edit_price", "product_id": pid}
        await _safe_edit(
            query,
            "💵 <b>Edit Product Price</b>\n\n<blockquote>Send the new price in USDT (e.g. <code>2.50</code> or <code>10</code>):</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Edit Name Prompt ----
    if data.startswith("a:p:en:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "edit_name", "product_id": pid}
        await _safe_edit(
            query,
            "✏️ <b>Edit Product Name</b>\n\n"
            "<blockquote>Send: <code>English Name | Swahili Name</code>\n"
            "(Or send a single name to use for both languages.)</blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Edit Description Prompt ----
    if data.startswith("a:p:ed:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "edit_desc", "product_id": pid}
        await _safe_edit(
            query,
            "📝 <b>Edit Product Description</b>\n\n"
            "<blockquote>Send: <code>English Description | Swahili Description</code>\n"
            "<i>(Or send one description for both languages — up to 3,500 chars supported.)</i></blockquote>",
            admin_cancel_input_kb("a:prods"),
        )
        return

    # ---- Toggle Product Active ----
    if data.startswith("a:p:tg:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        p_chk = await db.get_product(pid)
        if p_chk and p_chk.get("vendor_id") is not None and (p_chk.get("approval_status") or "APPROVED") != "APPROVED":
            await query.answer("⛔ Approve/reject vendor products under Marketplace (va:*).", show_alert=True)
            return
        new_state = await db.toggle_product_active(pid)
        if new_state is None:
            await query.answer("Product not found.", show_alert=True)
            return
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await query.answer("🟢 Activated" if new_state else "🔴 Hidden")
        product = await db.get_product(pid)
        if product:
            await _safe_edit(query, await _render_product_card(db, settings, product, bot_username=getattr(context.bot, "username", "") or ""), admin_product_detail_kb(product))
        return

    # ---- Delete Product Confirm ----
    if data.startswith("a:p:del:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Not found.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(
            query,
            f"🗑️ <b>Delete {esc(product['name_en'])}?</b>\n\n"
            "<blockquote>Past order receipts will be preserved, but this product will be removed from the store.</blockquote>",
            admin_delete_confirm_kb(pid),
        )
        return

    if data.startswith("a:p:delc:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        await db.delete_product(pid)
        await record_audit(db, settings, user, "PRODUCT_DELETE", f"prod:{pid}")
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await query.answer("🗑️ Product deleted.")
        products = await db.list_products(include_inactive=True)
        await _safe_edit(query, "📦 <b>Manage Products</b>", admin_products_kb(products))
        return

    # ---- Stock Overview ----
    if data == "a:stock" or data.startswith("a:stock:p:"):
        clear_all_admin_states(context)
        try:
            spage = max(0, int(data.split(":")[3])) if data.startswith("a:stock:p:") else 0
        except (IndexError, ValueError):
            spage = 0
        await query.answer()
        products = await db.list_products(include_inactive=True)
        await _safe_edit(
            query,
            "🎟️ <b>QR Stock Manager</b>\n\n<blockquote>Select a product to view or upload QR codes (photos, text/LPA lines, or .txt file).</blockquote>",
            admin_stock_list_kb(products, settings.low_stock_threshold, page=spage),
        )
        return

    if data.startswith("a:s:v:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Not found.", show_alert=True)
            return
        await query.answer()
        counts = await db.stock_counts(pid)
        await _safe_edit(
            query,
            f"🎟️ <b>Stock — {esc(product['name_en'])}</b>\n\n"
            "<blockquote>"
            f"🟢 <b>Available:</b> {counts['avail']}\n"
            f"🚫 <b>Disabled:</b> {counts['disabled']}\n"
            f"✅ <b>Sold:</b> {counts['sold']}\n"
            f"⚠️ <b>Low-stock alert:</b> &lt; {settings.low_stock_threshold}"
            "</blockquote>\n"
            "Tap a list to open a single eSIM (delete / disable / replace).",
            admin_stock_detail_kb(pid, counts),
        )
        return

    # ---- Single eSIM: list by state ----
    if data.startswith("a:s:ls:"):
        parts = data.split(":")
        try:
            pid, kind, page = int(parts[3]), parts[4], int(parts[5])
        except (IndexError, ValueError):
            await query.answer()
            return
        if kind not in _KIND_TITLES or pid <= 0 or page < 0:
            await query.answer()
            return
        if not is_owner and kind != "s":
            await query.answer("⛔ Owner only: Staff can only view SOLD items.", show_alert=True)
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Not found.", show_alert=True)
            return
        per_page = 8
        items, total = await db.list_stock_items(pid, kind, page * per_page, per_page)
        if not items and page > 0:
            page = max(0, (total - 1) // per_page)
            items, total = await db.list_stock_items(pid, kind, page * per_page, per_page)
        await query.answer()
        context.user_data["stock_back"] = f"a:s:ls:{pid}:{kind}:{page}"
        context.user_data.pop("admin_state", None)
        await _safe_edit(
            query,
            f"{_KIND_TITLES[kind]} — <b>{esc(product['name_en'])}</b>\n\n"
            f"<blockquote>Total: <b>{total}</b> · newest first. Tap one eSIM to manage it.</blockquote>",
            admin_stock_items_kb(items, pid, kind, page, total, per_page),
        )
        return

    # ---- Find (search prompt / re-run) ----
    if data == "a:find":
        await query.answer()
        context.user_data["admin_state"] = {"action": "search_stock"}
        await _safe_edit(query, _FIND_PROMPT, admin_cancel_input_kb("a:home"))
        return

    if data == "a:find:res":
        term = context.user_data.get("last_search")
        await query.answer()
        if not term:
            context.user_data["admin_state"] = {"action": "search_stock"}
            await _safe_edit(query, _FIND_PROMPT, admin_cancel_input_kb("a:home"))
            return
        await _show_search(query, db, term, context, edit=True, is_owner=is_owner)
        return

    # ---- Single eSIM: actions ----
    if data.startswith("a:i:"):
        parts = data.split(":")
        action = parts[2] if len(parts) > 2 else ""
        iid = _arg(data, 3)
        if iid is None:
            await query.answer()
            return
        back_cb = context.user_data.get("stock_back", "a:stock")

        if action in REDEEM_ACTIONS:
            await handle_item_redeem_action(
                query, context, db, action, iid, back_cb,
                _render_item, _safe_edit, settings.redeem_valid_days, user.id,
                settings=settings, user=user, verifier=verifier,
            )
            return

        if action == "v":
            item = await db.get_stock_item_detail(iid)
            if not item:
                await query.answer("eSIM not found.", show_alert=True)
                return
            if not is_owner and item["status"] != "SOLD":
                await query.answer("⛔ Owner only: Staff can only view SOLD items.", show_alert=True)
                return
            text, kb = await _render_item(db, iid, back_cb, is_owner=is_owner)
            await query.answer()
            await _safe_edit(query, text, kb)
            return

        if action == "tg":
            item = await db.get_stock_item_detail(iid)
            if not item or item["status"] == "SOLD":
                await query.answer("Only unsold eSIMs can be toggled.", show_alert=True)
                return
            now_disabled = not bool(item["disabled"])
            await db.set_stock_disabled(iid, now_disabled)
            await query.answer("🚫 Disabled — it will not be sold." if now_disabled else "✅ Re-enabled.")
            text, kb = await _render_item(db, iid, back_cb)
            await _safe_edit(query, text, kb)
            return

        if action == "del":
            item = await db.get_stock_item_detail(iid)
            if not item or item["status"] != "AVAILABLE":
                await query.answer("Only unsold eSIMs can be deleted.", show_alert=True)
                return
            await query.answer()
            await _safe_edit(
                query,
                f"🗑️ <b>Delete eSIM #{iid}?</b>\n\n"
                "<blockquote>Only this ONE eSIM is removed. All other stock stays untouched.\n"
                "Tip: <b>Disable</b> instead if you want to block this code from ever being uploaded again.</blockquote>",
                admin_item_delete_confirm_kb(iid),
            )
            return

        if action == "delc":
            ok = await db.delete_stock_item(iid)
            if ok:
                await record_audit(db, settings, user, "STOCK_DELETE", f"item:{iid}")
            await query.answer("🗑️ Deleted." if ok else "Could not delete (already sold or gone).", show_alert=not ok)
            await _safe_edit(
                query,
                f"🗑️ <b>eSIM #{iid} deleted.</b>" if ok else f"⚠️ eSIM #{iid} could not be deleted.",
                InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton(text="⬅️ Back to list", callback_data=back_cb)],
                        [InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")],
                    ]
                ),
            )
            return

        if action == "rep":
            item = await db.get_stock_item_detail(iid)
            if not item or item["status"] != "SOLD" or item.get("disabled") or not item.get("order_id"):
                await query.answer("This eSIM is not the current one of an order.", show_alert=True)
                return
            if not is_owner:
                if int(item.get("order_user_id") or 0) == int(user.id):
                    await query.answer("⛔ Huwezi kubadilisha oda yako mwenyewe.", show_alert=True)
                    return
                if await db.count_order_replacements(int(item["order_id"])) >= 1:
                    await query.answer("⛔ Kikomo cha Staff: oda hii ilishabadilishwa mara 1. Mmiliki pekee anaweza kuendelea.", show_alert=True)
                    return
            await query.answer()
            await _safe_edit(
                query,
                f"🔄 <b>Replace eSIM #{iid}?</b>\n\n"
                f"<blockquote>Order <code>#{esc(item['order_code'])}</code> · customer <code>{item['order_user_id']}</code>\n\n"
                "• A fresh eSIM from the SAME plan is sent to the customer now.\n"
                "• The faulty one is retired (never sold again).\n"
                "• Stock decreases by 1.</blockquote>",
                admin_item_replace_confirm_kb(iid),
            )
            return

        if action == "repc":
            item = await db.get_stock_item_detail(iid)
            if not item or item["status"] != "SOLD" or item.get("disabled") or not item.get("order_id"):
                await query.answer("Not eligible for replacement.", show_alert=True)
                return
            if not is_owner:
                if int(item.get("order_user_id") or 0) == int(user.id):
                    await query.answer("⛔ Huwezi kubadilisha oda yako mwenyewe.", show_alert=True)
                    return
                if await db.count_order_replacements(int(item["order_id"])) >= 1:
                    await query.answer("⛔ Kikomo cha Staff: oda hii ilishabadilishwa mara 1. Mmiliki pekee anaweza kuendelea.", show_alert=True)
                    return
            res = await db.replace_order_stock(int(item["order_id"]), old_item_id=iid)
            if res is None:
                await query.answer("Not eligible for replacement.", show_alert=True)
                return
            if res.get("error") == "no_stock":
                await query.answer("⚠️ No spare stock for this plan. Upload eSIMs first.", show_alert=True)
                return
            order = res["order"]
            lang = await db.get_user_lang(order["user_id"])
            try:
                await context.bot.send_message(
                    chat_id=order["chat_id"],
                    text=(
                        "🔄 Tumekubadilishia eSIM yako. Hii hapa mpya 👇"
                        if lang == "sw"
                        else "🔄 We replaced your eSIM. Here is your new one 👇"
                    ),
                )
            except TelegramError:
                pass
            delivered = await verifier.deliver_and_mark(context.bot, order, [res["qr_item"]])
            await record_audit(db, settings, user, "ESIM_REPLACE", order["order_code"], f"old:#{iid} new:#{res['qr_item']['id']}")
            if not is_owner:
                await verifier.alert_admins(
                    context.bot,
                    f"🛡️ <b>Staff Replaced eSIM</b>\n"
                    f"By: {admin_label(user)}\n"
                    f"Order: <code>#{esc(order['order_code'])}</code> | Old: #{iid} → New: #{res['qr_item']['id']}\n"
                    f"Remaining stock: <b>{res['remaining_stock']}</b>",
                )
            await query.answer(
                "✅ Replaced & delivered." if delivered else "⚠️ Replaced, but delivery failed — bot will retry.",
                show_alert=not delivered,
            )
            await _safe_edit(
                query,
                f"🔄 <b>Replaced</b> eSIM #{iid} → #{res['qr_item']['id']} for order "
                f"<code>#{esc(order['order_code'])}</code>.\n"
                f"Remaining stock: <b>{res['remaining_stock']}</b>.",
                await _home_kb(db, is_owner=_is_owner(user.id, settings)),
            )
            return

        if action in ("note", "act"):
            item = await db.get_stock_item_detail(iid)
            if not item:
                await query.answer("eSIM not found.", show_alert=True)
                return
            if not is_owner and item["status"] != "SOLD":
                await query.answer("⛔ Owner only: Staff can only edit SOLD items.", show_alert=True)
                return
            await query.answer()
            is_note = action == "note"
            context.user_data["admin_state"] = {
                "action": "edit_item_note" if is_note else "edit_item_act",
                "item_id": iid,
            }
            current = item.get("admin_note") if is_note else item.get("activation_code")
            cur_txt = f"\n\nCurrent: <code>{esc(current)}</code>" if current else ""
            if is_note:
                head = (
                    f"📝 <b>Admin Note — eSIM #{iid}</b>\n\n"
                    "<blockquote>Send the note now. <b>Only admins ever see it</b> — never the customer.\n"
                    "Send <code>-</code> to clear it.</blockquote>"
                )
            else:
                head = (
                    f"🔑 <b>Activation Code — eSIM #{iid}</b>\n\n"
                    "<blockquote>For eSIMs whose activation code is different from the LPA.\n"
                    "The <b>customer receives it</b> together with the QR / LPA.\n"
                    "Send <code>-</code> to clear it.</blockquote>"
                )
            await _safe_edit(
                query,
                head + cur_txt,
                InlineKeyboardMarkup([[InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:i:nc:{iid}")]]),
            )
            return

        if action == "nc":
            context.user_data.pop("admin_state", None)
            text, kb = await _render_item(db, iid, back_cb, is_owner=is_owner)
            await query.answer("Cancelled.")
            if text:
                await _safe_edit(query, text, kb)
            return

        if action == "img":
            item = await db.get_stock_item_detail(iid)
            if not item:
                await query.answer("Not found.", show_alert=True)
                return
            if not is_owner and item["status"] != "SOLD":
                await query.answer("⛔ Owner only: Staff cannot download unsold stock.", show_alert=True)
                return
            await query.answer()
            caption = f"🎟️ eSIM #{iid}"
            try:
                if item.get("doc_file_id"):
                    await context.bot.send_document(chat_id=user.id, document=item["doc_file_id"], caption=caption)
                elif item["item_type"] == "PHOTO" and item.get("photo_file_id"):
                    await context.bot.send_photo(chat_id=user.id, photo=item["photo_file_id"], caption=caption)
                elif item.get("qr_text"):
                    png = await asyncio.to_thread(generate_qr_png, item["qr_text"])
                    bio = io.BytesIO(png)
                    bio.name = f"esim_{iid}.png"
                    await context.bot.send_photo(chat_id=user.id, photo=bio, caption=caption)
            except TelegramError as exc:
                logger.error("Show QR failed for #%s: %s", iid, exc)
            return

        await query.answer()
        return

    # ---- Upload Stock Mode ----
    if data.startswith("a:s:up:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        product = await db.get_product(pid)
        if not product:
            await query.answer("Not found.", show_alert=True)
            return
        await query.answer()
        context.user_data["admin_state"] = {
            "action": "upload_qr",
            "product_id": pid,
            "added": 0,
        }
        ptype_up = (product.get("product_type") or "ESIM").upper()
        if ptype_up == "SSH_FILE":
            up_body = (
                f"🔐 <b>Upload SSH WS NPV Files (.npvt / .npv4 / .npvs) — {esc(product['name_en'])}</b>\n\n"
                "<blockquote>"
                "Tuma mafaili yako ya <b>.npvt / .npv4 / .npvs</b> (mf. <code>Global_eSIM_ssh_john01.npvs</code>):\n"
                "• Bot itasoma jina la faili / <code>ssh_user</code> (bila password) na kukupa alert ya mteja + user uka-edit kwenye VPS!\n\n"
                f"📦 Stoo iliyopo sasa: <b>{product['stock_count']}</b>"
                "</blockquote>\n"
            )
        elif ptype_up == "XUI_FILE":
            up_body = (
                f"📤 <b>Upload Locked VPN Files (.npvt / .npv4) — {esc(product['name_en'])}</b>\n\n"
                "<blockquote>"
                "Tuma mafaili yako ya <b>.npvt / .npv4</b> yenye <b>UUID kwenye jina la faili</b>:\n"
                "• Mfano: <code>Global_eSIM_910ba1e5-xxxx-4xxx-8xxx-xxxxxxxxxxxx.npvt</code>\n"
                "• Bot itachomoa UUID kiotomatiki, kuzuia nakala mbili, na kuiwasha kwenye <b>3x-ui</b> pindi mteja atakapolipa!\n"
                "• Bonyeza <b>🎲 Zalisha UUID 10</b> kwenye ukurasa wa bidhaa kupata UUID mpya.\n\n"
                f"📦 Stoo iliyopo sasa: <b>{product['stock_count']}</b>"
                "</blockquote>\n"
            )
        elif ptype_up == "FILE":
            up_body = (
                f"📤 <b>Upload File Stock — {esc(product['name_en'])}</b>\n\n"
                "<blockquote>"
                "Send your <b>Non-eSIM file(s)</b> now (1 file = 1 stock unit):\n"
                "• <b>Any File:</b> <code>.hc</code>, <code>.npvt</code>, <code>.ovpn</code>, <code>.conf</code>, <code>.json</code>, <code>.zip</code>, <code>.pdf</code>, <code>.txt</code>, etc. (send multiple files in a row!)\n"
                "• <b>Optional caption:</b> <code>Customer note | private admin note</code>\n"
                "• <b>Photo / Text</b> also supported if needed.\n\n"
                f"📦 Current stock: <b>{product['stock_count']}</b>"
                "</blockquote>\n"
                "Tap <b>✅ Done Uploading</b> when finished."
            )
        elif ptype_up == "CODE":
            up_body = (
                f"📤 <b>Upload Stock — {esc(product['name_en'])}</b>\n\n"
                "<blockquote>"
                "Send your stock using ANY of these methods:\n"
                "• <b>Text / Codes:</b> 1 code per line (bulk paste supported)\n"
                "• <b>.txt File:</b> bulk import (1 code per line)\n"
                "• <b>Any Other File</b> (<code>.hc</code>, <code>.conf</code>, <code>.zip</code>, <code>.pdf</code>, etc.): saved as 1 downloadable file\n"
                "• <b>Photo(s):</b> saved as 1 photo item each\n\n"
                f"📦 Current stock: <b>{product['stock_count']}</b>"
                "</blockquote>\n"
                "Tap <b>✅ Done Uploading</b> when finished."
            )
        else:
            up_body = (
                f"📤 <b>Upload QR Stock — {esc(product['name_en'])}</b>\n\n"
                "<blockquote>"
                "Send your QR stock now using ANY of these methods:\n"
                "• <b>Photo(s):</b> Send QR images. Add the <b>LPA as the caption</b> so the customer also gets a copyable Activation Code\n"
                "• <b>Text / LPA Codes:</b> Send 1 code per line (bulk paste supported!)\n"
                "• <b>Optional admin note</b> on any line or photo caption:\n"
                "<code>LPA | your private note</code>\n"
                "(the note is for admins only — customers never see it)\n"
                "• <b>.txt File:</b> Upload a plain text file with 1 code per line\n\n"
                f"📦 Current stock: <b>{product['stock_count']}</b>"
                "</blockquote>\n"
                "Tap <b>✅ Done Uploading</b> when finished."
            )
        await _safe_edit(query, up_body, admin_upload_done_kb(pid))
        return

    if data.startswith("a:s:done:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        state = context.user_data.pop("admin_state", None)
        added = state.get("added", 0) if isinstance(state, dict) else 0
        await query.answer(f"✅ Upload finished (+{added} added)")
        notified = 0
        if added > 0:
            notified = await verifier.notify_waitlist_for_product(context.bot, pid)
            from app.channel_board import maybe_refresh_channel_board_debounced
            await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        product = await db.get_product(pid)
        if product:
            wl_line = f"\n🔔 Waitlist notified: <b>{notified}</b>" if notified else ""
            done_kb = admin_stock_detail_kb(pid, await db.stock_counts(pid))
            if added > 0 and (await db.get_setting("channel_board_chat_id", "")).strip():
                done_kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(text="📣 Tangaza Stoo Mpya Kwenye Channel", callback_data=f"cb:anrs:{pid}:{added}")]]
                    + [list(r) for r in done_kb.inline_keyboard]
                )
            await _safe_edit(
                query,
                f"✅ <b>Upload Complete — {esc(product['name_en'])}</b>\n\n"
                f"<blockquote>➕ Added this session: <b>{added}</b>\n"
                f"📦 Total Available Stock: <b>{product['stock_count']}</b>{wl_line}</blockquote>",
                done_kb,
            )
        return

    # ---- Clear Unused Stock ----
    if data.startswith("a:s:clr:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        await query.answer()
        await _safe_edit(
            query,
            "🧹 <b>Clear All Unused QR Stock for This Product?</b>\n\n"
            "<blockquote>Sold QR codes remain intact in customer order history.</blockquote>",
            admin_clear_stock_confirm_kb(pid),
        )
        return

    if data.startswith("a:s:clrc:"):
        pid = _arg(data, 3)
        if pid is None:
            await query.answer()
            return
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        removed = await db.clear_available_stock(pid)
        await record_audit(db, settings, user, "STOCK_CLEAR", f"prod:{pid}", f"removed={removed}")
        await query.answer(f"🧹 Removed {removed} unused QR codes.")
        product = await db.get_product(pid)
        if product:
            await _safe_edit(
                query,
                f"🎟️ <b>Stock — {esc(product['name_en'])}</b>\n\n"
                f"<blockquote>📦 Available QR Codes: <b>{product['stock_count']}</b></blockquote>",
                admin_stock_detail_kb(pid, await db.stock_counts(pid)),
            )
        return

    # ---- Sales Report ----
    if data == "a:rep":
        await query.answer()
        rep = await db.get_sales_report()
        method_lines = []
        for m, (cnt, total) in rep["by_method"].items():
            method_lines.append(
                f"• {m}: <b>{cnt}</b> redeemed (free claims, not revenue)"
                if m == "REDEEM"
                else f"• {m}: <b>{cnt}</b> orders — <b>{total:.2f} USDT</b>"
            )
        methods_str = "\n".join(method_lines) if method_lines else "• No sales yet."

        top_lines = [f"• {esc(name)}: <b>{cnt}</b> sold" for name, cnt in rep["top_products"]]
        top_str = "\n".join(top_lines) if top_lines else "• No sales yet."

        text = (
            f"📊 <b>Sales &amp; Revenue Report ({esc(settings.display_timezone)})</b>\n\n"
            "<blockquote>"
            f"📅 <b>Today:</b> {rep['today_count']} orders — <b>{rep['today_usdt']:.2f} USDT</b>\n"
            f"🗓️ <b>This Month:</b> {rep['month_count']} orders — <b>{rep['month_usdt']:.2f} USDT</b>\n"
            f"🏆 <b>All-Time:</b> {rep['all_count']} orders — <b>{rep['all_usdt']:.2f} USDT</b>"
            "</blockquote>\n\n"
            "🇹🇿 <b>Mobile Money TZ (TZS — separate from USDT):</b>\n"
            "<blockquote>"
            f"📅 <b>Today:</b> {rep['tzs_today_count']} orders — <b>{fmt_tzs(rep['tzs_today'])} TZS</b>\n"
            f"🗓️ <b>This Month:</b> {rep['tzs_month_count']} orders — <b>{fmt_tzs(rep['tzs_month'])} TZS</b>\n"
            f"🏆 <b>All-Time:</b> {rep['tzs_all_count']} orders — <b>{fmt_tzs(rep['tzs_all'])} TZS</b>"
            "</blockquote>\n\n"
            + (
                f"\n\n🏪 <b>Marketplace Vendors ({rep['vendor_sales_count']} orders):</b>\n"
                f"<blockquote>GMV: {rep['vendor_gmv_usdt']:.2f} USDT / {fmt_tzs(rep['vendor_gmv_tzs'])} TZS · "
                f"<b>Your Commission: {rep['vendor_commission_usdt']:.2f} USDT</b></blockquote>"
                if rep.get("vendor_sales_count")
                else ""
            )
            + f"\n\n💳 <b>By Payment Method:</b>\n{methods_str}\n\n"
            f"🔥 <b>Top Plans:</b>\n{top_str}"
        )
        rep_rows = []
        if is_owner:
            rep_rows.append([
                InlineKeyboardButton(text="📈 Visual Chart (7d)", callback_data="ch:7"),
                InlineKeyboardButton(text="📈 30d Chart", callback_data="ch:30"),
            ])
        rep_rows.extend([
            [InlineKeyboardButton(text="📥 CSV Leo", callback_data="ex:csv:today"), InlineKeyboardButton(text="📥 CSV Mwezi Huu", callback_data="ex:csv:month")],
            [InlineKeyboardButton(text="📥 CSV Yote (All-Time)", callback_data="ex:csv:all")],
            *([[InlineKeyboardButton(text="🏪 Maduka & Mapato ya Vendors", callback_data="vrev:list:ALL:0")]] if is_owner else []),
            [InlineKeyboardButton(text="⬅️ Admin Panel", callback_data="a:home")],
        ])
        rep_kb = InlineKeyboardMarkup(rep_rows)
        await _safe_edit(query, text, rep_kb)
        return

    # ---- Pending & Paid-No-Stock Queue ----
    if data == "a:pend":
        await query.answer()
        pending = await db.get_pending_orders()
        no_stock = await db.get_paid_no_stock_orders()
        stuck = await db.get_stuck_delivery_orders()
        awaiting = await db.get_awaiting_approval_orders()
        awaiting_topups = await db.get_awaiting_approval_topups() if is_owner else []

        p_lines = [
            f"• <code>#{esc(o['order_code'])}</code> | {esc(order_amount_text(o))} | {o['payment_method']}"
            for o in pending[:10]
        ]
        a_lines = [
            f"• 🕵️ <code>#{esc(o['order_code'])}</code> | {esc(order_amount_text(o))} | "
            f"{esc(o['product_name_snapshot'])} | User <code>{o['user_id']}</code> | {_fmt_ts(o.get('proof_submitted_at'))}"
            for o in awaiting[:10]
        ]
        n_lines = [
            f"• 🚨 <code>#{esc(o['order_code'])}</code> | {esc(o['product_name_snapshot'])} | User <code>{o['user_id']}</code>"
            for o in no_stock[:10]
        ]

        text = (
            "⏳ <b>Pending & Fulfillment Queue</b>\n\n"
            f"<b>Manual Approvals — Selcom ({len(awaiting)}):</b>\n"
            + ("\n".join(a_lines) if a_lines else "• None")
            + f"\n\n<b>Active Pending ({len(pending)}):</b>\n"
            + ("\n".join(p_lines) if p_lines else "• None")
            + f"\n\n<b>Paid Awaiting Stock ({len(no_stock)}):</b>\n"
            + ("\n".join(n_lines) if n_lines else "• None")
            + f"\n\n<b>Paid, delivery failed ({len(stuck)}):</b>\n"
            + ("\n".join(
                f"• ⚠️ <code>#{esc(o['order_code'])}</code> | User <code>{o['user_id']}</code>" for o in stuck[:10]
            ) if stuck else "• None")
        )
        if awaiting_topups:
            tp_lines = [
                f"• 👛 <code>#{esc(tp['topup_code'])}</code> | +{esc(tp['amount_usdt'])} USDT ({fmt_tzs(tp.get('expected_amount_tzs'))} TZS) | User <code>{tp['user_id']}</code>"
                for tp in awaiting_topups[:10]
            ]
            text += f"\n\n<b>Wallet Top-Ups — Selcom ({len(awaiting_topups)}):</b>\n" + "\n".join(tp_lines)
        pend_kb = admin_pending_kb(no_stock, stuck, awaiting)
        if awaiting_topups:
            extra_rows = [
                [InlineKeyboardButton(text=f"👛 Review Top-Up #{tp['topup_code']} (+{tp['amount_usdt']} USDT)", callback_data=f"a:wt:v:{tp['id']}")]
                for tp in awaiting_topups[:8]
            ]
            pend_kb = InlineKeyboardMarkup(extra_rows + [list(r) for r in pend_kb.inline_keyboard])
        await _safe_edit(query, text, pend_kb)
        return

    # ---- Fulfill Paid-No-Stock Order ----
    if data.startswith("a:ful:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        res = await db.fulfill_pending_no_stock_order(oid)
        if not res:
            await query.answer("⚠️ Still no available stock for this product! Upload QR first.", show_alert=True)
            return
        order = res["order"]
        delivered = await verifier.deliver_and_mark(context.bot, order, res.get("qr_items") or res.get("qr_item") or [])
        await record_audit(db, settings, user, "ORDER_FULFILL", order["order_code"], f"delivered={delivered}")
        if delivered:
            await verifier._reward_referrer(context.bot, order)
            await verifier._reward_loyalty(context.bot, order)
            await verifier._credit_vendor(context.bot, order)
            from app.channel_board import maybe_notify_channel_on_sale
            await maybe_notify_channel_on_sale(context.bot, db, settings, order, res["remaining_stock"])
        if delivered:
            await query.answer(f"✅ Delivered #{order['order_code']}!")
        else:
            await query.answer(
                "⚠️ Send failed (user may have blocked the bot). The eSIM stays reserved and the bot will retry automatically.",
                show_alert=True,
            )

        no_stock = await db.get_paid_no_stock_orders()
        stuck = await db.get_stuck_delivery_orders()
        verdict = (
            f"✅ Order <b>#{esc(order['order_code'])}</b> delivered!"
            if delivered
            else f"⚠️ Order <b>#{esc(order['order_code'])}</b> got an eSIM but delivery FAILED — it stays reserved and the bot retries."
        )
        await _safe_edit(
            query,
            f"{verdict} Remaining stock: <b>{res['remaining_stock']}</b>.",
            admin_pending_kb(no_stock, stuck, await db.get_awaiting_approval_orders()),
        )
        return

    # ---- F4: Owner Refund PAID_NO_STOCK Order to Buyer Wallet ----
    if data.startswith("a:rfw:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        order = await db.get_order(oid)
        if not order or order["status"] != "PAID_NO_STOCK" or order.get("refunded_at"):
            await query.answer("Order is no longer refundable.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(
            query,
            f"💸 <b>Refund Order #{esc(order['order_code'])} to Buyer's Wallet?</b>\n\n"
            "<blockquote>"
            f"👤 <b>Buyer:</b> <code>{order['user_id']}</code>\n"
            f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
            f"💰 <b>Paid:</b> {esc(order_amount_text(order))}\n\n"
            "The order will be cancelled and its full value credited to the buyer's Bot Wallet."
            "</blockquote>",
            InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(text="✅ Confirm Refund", callback_data=f"a:rfwc:{oid}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data="a:pend"),
                ]
            ]),
        )
        return

    if data.startswith("a:rfwc:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        rres = await db.refund_paid_no_stock_to_wallet_atomic(oid, default_tzs_rate=settings.usdt_to_tzs_rate)
        if not rres:
            await query.answer("Already fulfilled or refunded.", show_alert=True)
            return
        order = rres["order"]
        await record_audit(
            db, settings, user, "ORDER_REFUND_WALLET", order["order_code"], f"+{rres['refund_usdt']:.2f} USDT"
        )
        try:
            u_lang = await db.get_user_lang(order["user_id"])
            u_msg = (
                f"💸 <b>Malipo Yamerudishwa Kwenye Wallet — Oda #{esc(order['order_code'])}</b>\n\n"
                f"<blockquote>Kwa kuwa stoo ilichelewa, tumeingiza <b>+{rres['refund_usdt']:.2f} USDT</b> kwenye Wallet yako "
                f"(Salio jipya: <b>{rres['new_balance_usdt']:.2f} USDT</b>). Unaweza kununua kifurushi chochote papo hapo!</blockquote>"
                if u_lang == "sw"
                else f"💸 <b>Refund Credited to Your Wallet — Order #{esc(order['order_code'])}</b>\n\n"
                f"<blockquote>Since stock was unavailable, we credited <b>+{rres['refund_usdt']:.2f} USDT</b> to your Wallet "
                f"(New balance: <b>{rres['new_balance_usdt']:.2f} USDT</b>). You can purchase any plan anytime!</blockquote>"
            )
            await context.bot.send_message(chat_id=order["chat_id"], text=u_msg, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
        await query.answer(f"✅ Refunded +{rres['refund_usdt']:.2f} USDT to wallet.")
        no_stock = await db.get_paid_no_stock_orders()
        stuck = await db.get_stuck_delivery_orders()
        await _safe_edit(
            query,
            f"💸 Order <b>#{esc(order['order_code'])}</b> refunded <b>+{rres['refund_usdt']:.2f} USDT</b> "
            f"to user <code>{order['user_id']}</code>'s Wallet.",
            admin_pending_kb(no_stock, stuck, await db.get_awaiting_approval_orders()),
        )
        return

    # ---- L7: Owner Unmatched Deposits Queue ----
    if data == "a:unm" or data.startswith("a:unm:d:"):
        if data.startswith("a:unm:d:"):
            rid = _arg(data, 3)
            if rid:
                gone = await db.dismiss_unmatched_deposit(rid)
                if gone:
                    await record_audit(db, settings, user, "UNMATCHED_DISMISS", gone["raw_tx_id"], f"{gone['amount']} USDT")
                    await query.answer("✅ Dismissed.")
                else:
                    await query.answer("Already dismissed.")
            else:
                await query.answer()
        else:
            await query.answer()
        items = await db.list_unmatched_deposits(limit=15)
        if not items:
            body = "<i>Hakuna malipo ya Binance yasiyokuwa na oda kwa sasa ✅</i>"
        else:
            lines = []
            for it in items:
                s_info = f" · {esc(it['sender_info'][:24])}" if it.get("sender_info") else ""
                lines.append(
                    f"• <b>{esc(it['amount'])} USDT</b> ({esc(it['source'])}){s_info}\n"
                    f"  🔑 <code>{esc(it['raw_tx_id'][:48])}</code> · {_fmt_ts(it['first_seen_at'])}"
                )
            body = "\n".join(lines)
        kb_rows = [
            [
                InlineKeyboardButton(
                    text=f"✅ Dismiss {it['amount']} USDT ({it['raw_tx_id'][:14]}…)",
                    callback_data=f"a:unm:d:{it['rid']}",
                )
            ]
            for it in items[:10]
        ]
        kb_rows.append([InlineKeyboardButton(text="🔄 Refresh", callback_data="a:unm")])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Sales & Reports", callback_data="a:cat:sales")])
        await _safe_edit(
            query,
            f"📥 <b>Unmatched Binance Deposits ({len(items)})</b>\n\n"
            f"<blockquote>{body}</blockquote>\n"
            "<i>Kuweka salio kwenye wallet ya mteja tumia: Users &amp; Staff → User Wallet, kisha bonyeza Dismiss hapa.</i>",
            InlineKeyboardMarkup(kb_rows),
        )
        return

    # ---- Retry stuck delivery ----
    if data.startswith("a:rty:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        ord_rty = await db.get_order(oid)
        if not ord_rty or ord_rty.get("refunded_at") or ord_rty.get("status") != "PAID":
            await query.answer("⚠️ Oda hii tayari imerefundiwa au haiko PAID.", show_alert=True)
            return
        await db.reset_delivery_attempts(oid)
        await query.answer("🔁 Retrying delivery...")
        await verifier.retry_undelivered(context.bot)
        pending = await db.get_pending_orders()
        no_stock = await db.get_paid_no_stock_orders()
        stuck = await db.get_stuck_delivery_orders()
        await _safe_edit(
            query,
            "🔁 Retry done. Open ⏳ Pending / Queue to see the current state.",
            admin_pending_kb(no_stock, stuck, await db.get_awaiting_approval_orders()),
        )
        return

    # ---- F5: Owner Refund Stuck Delivery to Wallet & Release Stock ----
    if data.startswith("a:stkrf:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        order = await db.get_order(oid)
        if not order or order["status"] != "PAID" or order.get("delivered_at") or order.get("refunded_at") or order.get("payment_method") == "REDEEM":
            await query.answer("Order is already delivered or refunded.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(
            query,
            f"💸 <b>Refund Stuck Order #{esc(order['order_code'])} &amp; Free Stock?</b>\n\n"
            "<blockquote>"
            f"👤 <b>Buyer:</b> <code>{order['user_id']}</code>\n"
            f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
            f"💰 <b>Paid:</b> {esc(order_amount_text(order))}\n\n"
            "• Full value will be credited to the buyer's <b>Bot Wallet</b>.\n"
            "• Undelivered stock item(s) will be returned to <b>AVAILABLE</b> pool.\n"
            "• Order will be marked <b>CANCELLED</b>."
            "</blockquote>",
            InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(text="✅ Confirm Refund & Free Stock", callback_data=f"a:stkrfc:{oid}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data="a:pend"),
                ]
            ]),
        )
        return

    if data.startswith("a:stkrfc:"):
        oid = _arg(data, 2)
        if oid is None:
            await query.answer()
            return
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        rres = await db.refund_stuck_delivery_to_wallet_atomic(oid, default_tzs_rate=settings.usdt_to_tzs_rate)
        if not rres:
            await query.answer("Order already delivered, refunded, or partially delivered.", show_alert=True)
            return
        order = rres["order"]
        await _delete_order_xui_clients(
            context.application.bot_data.get("xui"), order, int(settings.xui_inbound_id or 0)
        )
        await record_audit(
            db, settings, user, "STUCK_REFUND_WALLET", order["order_code"],
            f"+{rres['refund_usdt']:.2f} USDT freed={rres['freed_stock']}",
        )
        await query.answer(f"✅ Refunded +{rres['refund_usdt']:.2f} USDT & freed {rres['freed_stock']} stock.")
        no_stock = await db.get_paid_no_stock_orders()
        stuck = await db.get_stuck_delivery_orders()
        await _safe_edit(
            query,
            f"💸 Stuck Order <b>#{esc(order['order_code'])}</b> refunded <b>+{rres['refund_usdt']:.2f} USDT</b> "
            f"to user <code>{order['user_id']}</code>'s Wallet and freed <b>{rres['freed_stock']}</b> stock item(s).",
            admin_pending_kb(no_stock, stuck, await db.get_awaiting_approval_orders()),
        )
        return

    # ---- Manual (Selcom Lipa) approvals ----
    if data.startswith("a:man:"):
        parts = data.split(":")
        action = parts[2] if len(parts) > 3 else ""
        oid = _arg(data, 3)
        if oid is None or action not in ("ok", "no", "bk", "rj", "rjc", "re", "msg", "v"):
            await query.answer()
            return
        order = await db.get_order(oid)
        if not order or order.get("payment_method") != "SELCOM_LIPA":
            await query.answer("Order not found.", show_alert=True)
            return

        if action == "v":
            if order["status"] != "AWAITING_APPROVAL" or (not order.get("proof_file_id") and not order.get("customer_sms_text")):
                await query.answer(f"Not waiting for approval anymore ({order['status']}).", show_alert=True)
                return
            await query.answer()
            await send_proof_to_admin(context.bot, db, order, user.id)
            return

        if action == "no":
            if order["status"] != "AWAITING_APPROVAL":
                await query.answer(f"Already decided ({order['status']}).", show_alert=True)
                await close_review_messages(context.bot, db, order, decision_line(order))
                return
            await query.answer("Chagua sababu ya kukataa:")
            try:
                await query.edit_message_reply_markup(reply_markup=admin_manual_reject_reasons_kb(oid))
            except TelegramError:
                pass
            return

        if action in ("msg", "rjc"):
            if order["status"] != "AWAITING_APPROVAL":
                await query.answer(f"Already decided ({order['status']}).", show_alert=True)
                await close_review_messages(context.bot, db, order, decision_line(order))
                return
            await query.answer()
            is_reopen = action == "msg"
            context.user_data["admin_state"] = {
                "action": "manual_custom_reopen" if is_reopen else "manual_custom_reject",
                "order_id": oid,
            }
            prompt = (
                f"✍️ <b>Andika ujumbe kwa mteja — Oda #{esc(order['order_code'])}</b>\n\n"
                "<blockquote>Mfano: <code>Umepungua TZS 1,000. Ongeza kiasi kilichobaki kisha tuma screenshot ya nyongeza.</code>\n\n"
                "Oda itabaki <b>WAZI</b> ili mteja atume screenshot nyingine.</blockquote>"
                if is_reopen
                else f"✍️ <b>Andika sababu ya kukataa — Oda #{esc(order['order_code'])}</b>\n\n"
                "<blockquote>Andika maelezo yatakayotumwa kwa mteja kisha oda ifungwe kama <b>REJECTED</b>.</blockquote>"
            )
            await context.bot.send_message(
                chat_id=user.id,
                text=prompt,
                parse_mode=ParseMode.HTML,
                reply_markup=admin_cancel_input_kb("a:pend"),
            )
            return

        if action == "bk":
            if order["status"] != "AWAITING_APPROVAL":
                await query.answer(f"Already decided ({order['status']}).", show_alert=True)
                await close_review_messages(context.bot, db, order, decision_line(order))
                return
            await query.answer()
            try:
                await query.edit_message_reply_markup(reply_markup=admin_manual_review_kb(oid))
            except TelegramError:
                pass
            return

        if action == "ok" and not is_owner and int(order["user_id"]) == user.id:
            await query.answer("⛔ Huwezi kuidhinisha oda yako mwenyewe / Cannot approve your own order.", show_alert=True)
            return
        if action == "ok" and not is_owner:
            raw_cap = (await db.get_setting("staff_max_approve_tzs", "")).strip() or os.getenv("STAFF_MAX_APPROVE_TZS", "50000")
            try:
                staff_cap = max(0, int(raw_cap))
            except ValueError:
                staff_cap = 50000
            amt_tzs = int(order.get("expected_amount_tzs") or 0)
            if staff_cap > 0 and amt_tzs > staff_cap:
                await query.answer(
                    f"⛔ Kiasi ({fmt_tzs(amt_tzs)} TZS) kinazidi kikomo cha Staff ({fmt_tzs(staff_cap)} TZS). Owner pekee anaweza kuidhinisha.",
                    show_alert=True,
                )
                await verifier.alert_admins(
                    context.bot,
                    f"🛡️ <b>Owner Approval Required (Above Staff Limit)</b>\n"
                    f"Order: <code>#{esc(order['order_code'])}</code> — <b>{fmt_tzs(amt_tzs)} TZS</b>\n"
                    f"Staff {admin_label(user)} tried to approve (limit: {fmt_tzs(staff_cap)} TZS).",
                )
                return

        await query.answer("⏳ ...")
        if action == "ok":
            res = await verifier.approve_manual(context.bot, oid, user.id, allow_self=is_owner)
            if res is None:
                current = await db.get_order(oid) or order
                if current["status"] != "AWAITING_APPROVAL":
                    await close_review_messages(context.bot, db, current, decision_line(current))
                return
            line = decision_line(res["order"], admin_label(user))
            if res["out_of_stock"]:
                line += "\n🚨 <b>OUT OF STOCK</b> — customer told to wait. Upload stock, then 🚀 Deliver from ⏳ Queue."
            elif not res.get("delivered"):
                line += "\n⚠️ Delivery to the customer FAILED — the eSIM stays reserved and the bot retries."
            await record_audit(db, settings, user, "SELCOM_APPROVE", res["order"]["order_code"], f"user={res['order']['user_id']}")
            await close_review_messages(context.bot, db, res["order"], line)
            return

        if action == "re":
            reopened = await verifier.request_new_proof(context.bot, oid, user.id)
            if reopened is None:
                current = await db.get_order(oid) or order
                await close_review_messages(context.bot, db, current, decision_line(current))
                return
            await record_audit(db, settings, user, "SELCOM_REPROOF", reopened["order_code"])
            await close_review_messages(context.bot, db, reopened, decision_line(reopened, admin_label(user)))
            await db.clear_review_messages(oid)
            return

        reason_code = parts[4] if len(parts) > 4 else ""
        rejected = await verifier.reject_manual(context.bot, oid, user.id, reason_code=reason_code)
        if rejected is None:
            current = await db.get_order(oid) or order
            await close_review_messages(context.bot, db, current, decision_line(current))
            return
        r_sw = reject_reason_label(reason_code, "sw")
        await record_audit(db, settings, user, "SELCOM_REJECT", rejected["order_code"], reason_code)
        await close_review_messages(context.bot, db, rejected, decision_line(rejected, admin_label(user), reason=r_sw))
        return

    # ---- VIP Resellers (2.6) ----
    # ---- User Wallet Credit / Debit / Lookup (3.1) ----
    if data == "a:wal":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "adjust_wallet"}
        await _safe_edit(
            query,
            "👛 <b>User Wallet Manager</b>\n\n"
            "<blockquote><b>1) Check balance &amp; history:</b> send <code>USER_ID</code>\n"
            "<b>2) Top-up / Credit:</b> <code>USER_ID | 5.00 | M-Pesa Top-up</code>\n"
            "<b>3) Deduct / Debit:</b> <code>USER_ID | -2.00 | Adjustment</code></blockquote>",
            admin_cancel_input_kb("a:home"),
        )
        return

    if data == "a:res":
        clear_all_admin_states(context)
        await query.answer()
        resellers = await db.list_resellers()
        await _safe_edit(
            query,
            "👑 <b>VIP Resellers (Automatic Discount)</b>\n\n"
            "<blockquote>VIP resellers automatically get a % discount on every eSIM order (including bulk 2x–10x).\n"
            "Tap a reseller below to remove their VIP discount, or tap ➕ to add/update one.</blockquote>",
            admin_resellers_kb(resellers),
        )
        return

    if data == "a:res:add":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "add_reseller"}
        await _safe_edit(
            query,
            "➕ <b>Add / Update VIP Reseller</b>\n\n"
            "<blockquote>Send: <code>USER_ID | DISCOUNT_PERCENT</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>123456789 | 15</code> (15% off all orders)\n"
            "• <code>123456789 | 0</code> (remove VIP discount)</blockquote>",
            admin_cancel_input_kb("a:res"),
        )
        return

    if data.startswith("a:res:ask:"):
        uid = _arg(data, 3)
        if not uid:
            await query.answer()
            return
        pct_r = await db.get_user_reseller_discount(uid)
        await query.answer()
        await _safe_edit(
            query,
            f"👑 <b>Ondoa Punguzo la VIP?</b>\n\n"
            f"<blockquote>User ID: <code>{uid}</code> (Sasa: <b>-{pct_r}%</b>)\n"
            "Ukithibitisha, punguzo la VIP litaondolewa mara moja.</blockquote>",
            InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(text="✅ Ndiyo, Ondoa VIP", callback_data=f"a:res:del:{uid}"),
                    InlineKeyboardButton(text="❌ Ghairi", callback_data="a:res"),
                ]
            ]),
        )
        return

    if data.startswith("a:res:del:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        uid = _arg(data, 3)
        if not uid:
            await query.answer()
            return
        await db.set_user_reseller_discount(uid, 0)
        await record_audit(db, settings, user, "RESELLER_REMOVE", str(uid))
        await query.answer("✅ VIP discount removed")
        resellers = await db.list_resellers()
        await _safe_edit(query, "👑 <b>VIP Resellers</b>", admin_resellers_kb(resellers))
        return

    # ---- Promo Codes / Coupons (2.5) ----
    if data == "a:cp":
        clear_all_admin_states(context)
        await query.answer()
        coupons = await db.list_coupons()
        await _safe_edit(
            query,
            "🏷️ <b>Promo Codes / Coupons</b>\n\n"
            "<blockquote>Tap a coupon to toggle 🟢/🔴, or 🗑️ to delete it.</blockquote>",
            admin_coupons_kb(coupons),
        )
        return

    if data == "a:cp:add":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        context.user_data["admin_state"] = {"action": "add_coupon"}
        await _safe_edit(
            query,
            "➕ <b>Create Promo Code</b>\n\n"
            "<blockquote>Send details separated by <code>|</code>:\n"
            "<code>CODE | PERCENT or FIXED | VALUE | MAX_USES | VALID_DAYS</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>KARIBU10 | PERCENT | 10 | 100 | 30</code> (10% off, 100 uses, 30 days)\n"
            "• <code>VIP2 | FIXED | 2.00 | 0 | 0</code> ($2 off, unlimited uses, never expires)</blockquote>",
            admin_cancel_input_kb("a:cp"),
        )
        return

    if data.startswith("a:cp:tg:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        cid = _arg(data, 3)
        if not cid:
            await query.answer()
            return
        if cid:
            st = await db.toggle_coupon(cid)
            await query.answer("🟢 Active" if st else "🔴 Disabled")
        coupons = await db.list_coupons()
        await _safe_edit(query, "🏷️ <b>Promo Codes / Coupons</b>", admin_coupons_kb(coupons))
        return

    if data.startswith("a:cp:del:"):
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        cid = _arg(data, 3)
        if not cid:
            await query.answer()
            return
        if cid:
            await db.delete_coupon(cid)
            await record_audit(db, settings, user, "COUPON_DELETE", f"coupon:{cid}")
            await query.answer("🗑️ Deleted")
        coupons = await db.list_coupons()
        await _safe_edit(query, "🏷️ <b>Promo Codes / Coupons</b>", admin_coupons_kb(coupons))
        return

    # ---- Referral Commission % (2.4) ----
    if data == "a:refpct":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        pct = await db.get_referral_pct()
        context.user_data["admin_state"] = {"action": "edit_ref_pct"}
        await _safe_edit(
            query,
            "🤝 <b>Referral Commission %</b>\n\n"
            f"<blockquote>Current: <b>{pct}%</b> (paid into referrer's Wallet on every completed order).\n"
            "Send a whole number <code>0</code>–<code>50</code> (<code>0</code> = disable rewards).</blockquote>",
            admin_cancel_input_kb("a:home"),
        )
        return

    # ---- USDT -> TZS rate ----
    if data == "a:rate":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate)
        context.user_data["admin_state"] = {"action": "edit_rate"}
        await _safe_edit(
            query,
            "💱 <b>USDT → TZS Rate</b>\n\n"
            f"<blockquote>Current: <b>1 USDT = {rate:,} TZS</b>\n"
            "Send the new rate (whole number, e.g. <code>2700</code>).\n"
            "Prices are rounded to the nearest 100 TZS. A product with its own fixed TZS price "
            "(Products → product → 🇹🇿 TZS Price) ignores this rate.</blockquote>",
            admin_cancel_input_kb("a:home"),
        )
        return

    # ---- Selcom Lipa QR picture ----
    if data == "a:sqr":
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer()
        has_qr = bool(await db.get_setting("selcom_qr_file_id", ""))
        context.user_data["admin_state"] = {"action": "upload_selcom_qr"}
        await _safe_edit(
            query,
            "🇹🇿 <b>Selcom Lipa QR</b>\n\n"
            f"<blockquote>Current: <b>{'uploaded ✅' if has_qr else 'none'}</b>\n"
            "Send the Selcom Lipa (TIPS) QR as a <b>photo</b> — customers see it under "
            "📷 Payment QR Code.\nSend <code>-</code> to remove it.</blockquote>",
            admin_cancel_input_kb("a:home"),
        )
        return

    # ---- Manual Global Binance Check ----
    if data == "a:scan":
        now_sc = time.monotonic()
        last_sc = float(context.bot_data.get("_last_manual_scan_ts", 0.0) or 0.0)
        if now_sc - last_sc < 30.0:
            rem_sc = int(30.0 - (now_sc - last_sc)) + 1
            await query.answer(f"⏳ Wait {rem_sc}s before scanning again.", show_alert=True)
            return
        context.bot_data["_last_manual_scan_ts"] = now_sc
        await query.answer("🔄 Scanning Binance...")
        res = await verifier.process_pending_orders(context.bot)
        err = f"\n⚠️ API Note: {esc(res['api_error'])}" if res["api_error"] else ""
        await _safe_edit(
            query,
            "🔄 <b>Manual Binance Scan Complete</b>\n\n"
            f"<blockquote>✅ Matched & Delivered: <b>{len(res['matched_ids'])}</b>\n"
            f"⌛ Expired: <b>{res['expired_count']}</b>{err}</blockquote>",
            await _home_kb(db, is_owner=_is_owner(user.id, settings)),
        )
        return

    # ---- Store lock & auto-backup toggles ----
    if data == "a:lock":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        now_locked = (await db.get_setting("locked", "0")) != "1"
        await db.set_setting("locked", "1" if now_locked else "0")
        await record_audit(db, settings, user, "STORE_LOCK" if now_locked else "STORE_UNLOCK")
        await query.answer("🔒 Store LOCKED" if now_locked else "🔓 Store OPEN")
        txt, kb = await _render_admin_cat(db, settings, "store")
        await _safe_edit(query, txt, kb)
        return

    if data == "a:abk":
        now_on = (await db.get_setting("auto_backup", "1")) != "1"
        await db.set_setting("auto_backup", "1" if now_on else "0")
        await record_audit(db, settings, user, "AUTO_BACKUP_TOGGLE", f"enabled={int(now_on)}")
        await query.answer("⏰ Auto backup ON" if now_on else "⏰ Auto backup OFF")
        txt, kb = await _render_admin_cat(db, settings, "sys")
        await _safe_edit(query, txt, kb)
        return

    if data == "a:dg":
        now_dg = (await db.get_setting("daily_digest", "1")) != "1"
        await db.set_setting("daily_digest", "1" if now_dg else "0")
        await record_audit(db, settings, user, "DAILY_DIGEST_TOGGLE", f"enabled={int(now_dg)}")
        await query.answer("📋 Daily Digest: ON" if now_dg else "📋 Daily Digest: OFF")
        txt, kb = await _render_admin_cat(db, settings, "sys")
        await _safe_edit(query, txt, kb)
        return

    if data == "a:guide":
        from pathlib import Path as _APath
        a_chat = query.message.chat_id if query.message else user.id
        a_file = None
        for cand in (
            _APath("/app/host_src/MWONGOZO_ADMIN_SW_EN.txt"),
            _APath("/app/MWONGOZO_ADMIN_SW_EN.txt"),
            _APath("MWONGOZO_ADMIN_SW_EN.txt"),
        ):
            if cand.is_file():
                a_file = cand
                break
        if a_file is None:
            await query.answer("⚠️ MWONGOZO_ADMIN_SW_EN.txt haijapatikana.", show_alert=True)
            return
        await query.answer("📖 Inatuma Admin Guide (.txt)...")
        try:
            with open(a_file, "rb") as _af:
                await context.bot.send_document(
                    chat_id=a_chat,
                    document=_af,
                    filename="MWONGOZO_ADMIN_SW_EN.txt",
                    caption=(
                        "📖 <b>DukaBot Complete Admin Guide (SW &amp; EN)</b>\n"
                        "<i>Ina maelezo yote ya bot + Muendelezo wa New Features (Changelog).</i>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
        except TelegramError as exc:
            logger.warning("Failed to send admin guide: %s", exc)
        return

    # ---- Full backup (Complete VPS-ready bundle) over Telegram ----
    if data == "a:bak:full":
        await query.answer()
        has_pass = bool((settings.backup_passphrase or "").strip())
        sec_line = (
            "• <code>env.enc</code> + <code>data/.redeem_secret.enc</code> (🔐 AES-256-GCM)"
            if has_pass
            else "• ⚠️ <b>.env na .redeem_secret HAZITAJUMUISHWA</b> (weka <code>BACKUP_PASSPHRASE</code> kwenye <code>.env</code>)"
        )
        await _safe_edit(
            query,
            "📦 <b>Full VPS Migration Backup</b>\n\n"
            "<blockquote>"
            "Inafunga kila kitu tayari kwa VPS mpya:\n"
            "• Code zote + Dockerfile + docker-compose.yml\n"
            "• install.sh + dukabotbackup.sh + README.md\n"
            "• Database (<code>data/esim_bot.db</code>)\n"
            f"{sec_line}"
            "</blockquote>\n"
            "🔒 <i>Siri hazitumwi kamwe bila usimbaji.</i>",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(text="♻️ Full Backup (Wateja + Data + env.enc)", callback_data="a:bak:fullc")],
                    [InlineKeyboardButton(text="🆕 New Install Bundle (Code Pekee)", callback_data="a:bak:newc")],
                    [InlineKeyboardButton(text="📄 Code Snapshot (.txt kwa AI)", callback_data="a:bak:txtc")],
                    [InlineKeyboardButton(text="❌ Cancel", callback_data="a:home")],
                ]
            ),
        )
        return

    if data == "a:bak:txtc":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        await query.answer("📄 Inaandaa file la .txt...")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        fd, out_path = tempfile.mkstemp(prefix=".dukabot_code_", suffix=".txt", dir="/tmp")
        os.close(fd)
        try:
            file_count, line_count = await asyncio.to_thread(_build_code_txt, out_path)
            fname = f"dukabot_code_{ts}.txt"
            with open(out_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=user.id,
                    document=f,
                    filename=fname,
                    caption=(
                        f"📄 <b>DukaBot Code Snapshot (.txt)</b> — {ts} UTC\n"
                        f"📁 Mafaili: <b>{file_count}</b> | Mistari: <b>{line_count:,}</b>\n"
                        f"🔒 <i>Salama: Haina .env wala database ya wateja.</i>\n\n"
                        f"🤖 Pakua faili hili kisha li-upload kwenye chat mpya ya Gemini ili tuendelee na marekebisho."
                    ),
                    parse_mode=ParseMode.HTML,
                )
        except TelegramError as exc:
            logger.warning("Code snapshot send failed: %s", exc)
            await context.bot.send_message(chat_id=user.id, text="⚠️ Imeshindwa kutuma Code Snapshot. Jaribu tena.")
        finally:
            if os.path.exists(out_path):
                os.remove(out_path)
        return

    if data in ("a:bak:fullc", "a:bak:newc"):
        is_full = data == "a:bak:fullc"
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        backup_lock = context.application.bot_data.setdefault("_backup_lock", asyncio.Lock())
        if backup_lock.locked():
            await query.answer("⏳ Backup nyingine inaendelea, subiri sekunde chache.", show_alert=True)
            return
        await query.answer("📦 Inaandaa bundle..." if is_full else "🆕 Inaandaa New Install bundle...")
        snap = None
        out_path = None
        try:
            async with backup_lock:
                snap = await db.create_online_backup() if is_full else None
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                tmp_dir = os.path.dirname(os.path.abspath(settings.db_path))
                fd, out_path = tempfile.mkstemp(prefix=".dukabot_full_", suffix=".tar.gz", dir=tmp_dir)
                os.close(fd)
                has_enc = await asyncio.to_thread(_build_full_backup, snap, out_path, settings.backup_passphrase, is_full)
                await record_audit(db, settings, user, "BACKUP_FULL" if is_full else "BACKUP_NEW", f"enc={has_enc}")
            size = await asyncio.to_thread(os.path.getsize, out_path)
            if size > 49 * 1024 * 1024:
                await context.bot.send_message(
                    chat_id=user.id,
                    text="⚠️ Backup inazidi 49 MB (kikomo cha Telegram). Chukua backup moja kwa moja kwenye VPS kwa: <code>bash dukabotbackup.sh</code>",
                    parse_mode=ParseMode.HTML,
                )
            else:
                fname = f"dukabot_full_{ts}.tar.gz" if is_full else f"dukabot_new_{ts}.tar.gz"
                if is_full:
                    sec_note = (
                        "🔐 <b>Imesimbwa (AES-256-GCM):</b> <code>env.enc</code> + <code>.redeem_secret.enc</code> + <code>esim_bot.db.enc</code>"
                        if has_enc
                        else "⚠️ <b>Secrets HAZIKUJUMUISHWA &amp; DB haijasimbwa</b> (weka <code>BACKUP_PASSPHRASE</code> kwenye <code>.env</code>)"
                    )
                    title = f"♻️ <b>DukaBot Full Migration Bundle</b>\n{sec_note}"
                else:
                    title = "🆕 <b>DukaBot New Install Bundle</b> (Code Pekee — Duka Jipya)"
                mode_hint = "Chagua <b>2 (Restore Backup)</b>" if is_full else "Chagua <b>1 (New Install)</b>"
                with open(out_path, "rb") as f:
                    await context.bot.send_document(
                        chat_id=user.id,
                        document=f,
                        filename=fname,
                        caption=(
                            f"{title}\n📅 {ts} UTC\n\n"
                            f"🚀 <b>Install kwenye VPS mpya ({mode_hint}):</b>\n"
                            f"<code>mkdir -p ~/dukabot &amp;&amp; tar -xzf /root/{fname} -C ~/dukabot &amp;&amp; cd ~/dukabot &amp;&amp; bash install.sh</code>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
        except TelegramError as exc:
            logger.warning("Full backup send failed: %s", exc)
            await context.bot.send_message(chat_id=user.id, text="⚠️ Imeshindwa kutuma backup kupitia Telegram. Jaribu tena.")
        finally:
            for pth in (snap, out_path):
                if pth and os.path.exists(pth):
                    os.remove(pth)
        await _safe_edit(query, await _render_admin_home(db, settings, is_owner=is_owner), await _home_kb(db, is_owner=is_owner))
        return

    # ---- Database Online Backup ----
    if data == "a:bak":
        from app.handlers.totp_admin import check_tfa_gate
        if not await check_tfa_gate(query, user, context):
            return
        backup_lock = context.application.bot_data.setdefault("_backup_lock", asyncio.Lock())
        if backup_lock.locked():
            await query.answer("⏳ Backup nyingine inaendelea, subiri sekunde chache.", show_alert=True)
            return
        await query.answer("💾 Creating SQLite snapshot...")
        backup_path = None
        send_path = None
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        clean_pass = (settings.backup_passphrase or "").strip()
        try:
            async with backup_lock:
                backup_path = await db.create_online_backup()
                if clean_pass:
                    tmp_dir = os.path.dirname(os.path.abspath(settings.db_path))
                    fd, send_path = tempfile.mkstemp(prefix=".db_bak_", suffix=".db.enc", dir=tmp_dir)
                    os.close(fd)
                    def _enc_snap(src_p: str, dst_p: str, pw: str) -> None:
                        with open(src_p, "rb") as rf:
                            blob = encrypt_bytes(rf.read(), pw)
                        with open(dst_p, "wb") as wf:
                            wf.write(blob)
                        os.chmod(dst_p, 0o600)
                    await asyncio.to_thread(_enc_snap, backup_path, send_path, clean_pass)
                else:
                    send_path = backup_path
                await record_audit(db, settings, user, "BACKUP_DB", f"enc={bool(clean_pass)}")
            size = await asyncio.to_thread(os.path.getsize, send_path)
            if size > 49 * 1024 * 1024:
                await context.bot.send_message(
                    chat_id=user.id,
                    text="⚠️ Database inazidi 49 MB (kikomo cha Telegram). Chukua backup kwenye VPS kwa: <code>bash dukabotbackup.sh</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            fname = f"esim_bot_backup_{ts}.db.enc" if clean_pass else f"esim_bot_backup_{ts}.db"
            cap = (
                f"💾 <b>Database Backup (🔐 AES-256-GCM)</b>\n📅 {ts} UTC"
                if clean_pass
                else f"💾 <b>Database Backup (⚠️ Unencrypted)</b>\n📅 {ts} UTC"
            )
            with open(send_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=user.id,
                    document=f,
                    filename=fname,
                    caption=cap,
                    parse_mode=ParseMode.HTML,
                )
        except TelegramError as exc:
            logger.warning("DB backup send failed: %s", exc)
            await context.bot.send_message(chat_id=user.id, text="⚠️ Imeshindwa kutuma Database backup. Jaribu tena.")
        finally:
            for pth in {backup_path, send_path}:
                if pth and os.path.exists(pth):
                    os.remove(pth)
        return


async def _send_new_codes(msg, codes: list[tuple[int, str]]) -> None:
    """Show the freshly generated redeem codes ONCE (the DB keeps only a hash + an encrypted copy)."""
    if not codes:
        return
    if len(codes) <= 5:
        body = "\n".join(f"#{i}  <code>{esc(c)}</code>" for i, c in codes)
        await msg.reply_text(
            f"🎟️ <b>Redeem codes</b> (one per eSIM)\n{body}", parse_mode=ParseMode.HTML
        )
        return
    buf = io.BytesIO("\n".join(f"#{i}\t{c}" for i, c in codes).encode("utf-8"))
    buf.name = f"redeem_codes_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.txt"
    await msg.reply_document(
        document=buf, caption=f"🎟️ {len(codes)} redeem codes (eSIM id → code). Delete this file after saving it."
    )


async def admin_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle admin text, photo, and .txt document inputs when an admin state is active."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    db, settings, verifier = _deps(context)
    if not _is_admin(user.id, settings):
        return
    if update.effective_chat and update.effective_chat.type != "private":
        return

    state = context.user_data.get("admin_state")
    if not isinstance(state, dict):
        # No active mode: an admin who sends a picture anywhere in the chat gets told if it is a known QR.
        if msg.photo:
            await _show_search(msg, db, f"photo:{msg.photo[-1].file_unique_id}", context, edit=False, is_owner=_is_owner(user.id, settings))
        return

    action = state.get("action")
    if not _is_owner(user.id, settings) and action not in _STAFF_ALLOWED_INPUTS:
        context.user_data.pop("admin_state", None)
        await msg.reply_text("⛔ Owner only / Ruhusa ya Mmiliki pekee.")
        return

    if action == "cfg_edit":
        from app.handlers.setup import handle_setup_input
        await handle_setup_input(update, context, state)
        return

    # ---- Upload QR Stock (Photos, Bulk Text, or .txt Document) ----
    if action == "upload_qr":
        pid = int(state["product_id"])

        if msg.photo:
            photo = msg.photo[-1]
            caption = msg.caption or ""
            new_id = await db.add_qr_photo(
                pid, photo.file_id, caption, user.id, unique_id=photo.file_unique_id,
                valid_days=settings.redeem_valid_days,
            )
            total = await db.count_available_stock(pid)
            if new_id is None:
                await msg.reply_text(
                    f"⚠️ This exact photo is already in stock — skipped (prevents selling the same eSIM twice). "
                    f"Total stock: <b>{total}</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
                )
                return
            if state.get("batch_tag"):
                await db.set_stock_batch_tag([new_id], state["batch_tag"])
            state["added"] = int(state.get("added", 0)) + 1
            await msg.reply_text(
                f"✅ Saved QR photo #{state['added']}! Total stock: <b>{total}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
            )
            code = await db.get_redeem_code_plain(new_id)
            if code:
                await msg.reply_text(
                    f"🎟️ eSIM #{new_id} redeem code: <code>{esc(code)}</code>", parse_mode=ParseMode.HTML
                )
            return

        if msg.document:
            prod_up = await db.get_product(pid)
            ptype_up = ((prod_up or {}).get("product_type") or "ESIM").upper()
            orig_name = (msg.document.file_name or "file").strip()
            fname = orig_name.lower()

            # Non-eSIM FILE products store EVERY uploaded file directly as 1 deliverable file item.
            # CODE products also accept any non-.txt file as a deliverable file (.txt remains bulk code import).
            if ptype_up in ("FILE", "XUI_FILE", "SSH_FILE") or (ptype_up == "CODE" and not fname.endswith(".txt")):
                extracted_u = ""
                if ptype_up in ("XUI_FILE", "SSH_FILE"):
                    from app.product_types import extract_uuid_from_filename, is_valid_npv_filename
                    if not is_valid_npv_filename(orig_name):
                        await msg.reply_text(
                            f"⚠️ Faili <code>{esc(orig_name)}</code> liwe na extension ya <code>.npvt</code>, <code>.npv4</code>, au <code>.npvs</code>!",
                            parse_mode=ParseMode.HTML,
                            reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
                        )
                        return
                    if ptype_up == "XUI_FILE":
                        extracted_u = extract_uuid_from_filename(orig_name) or ""
                        if not extracted_u:
                            await msg.reply_text(
                                f"⚠️ Faili <code>{esc(orig_name)}</code> <b>halina UUID kwenye jina lake</b> — limekataliwa!\n"
                                "Mfano: <code>Global_eSIM_910ba1e5-1234-4abc-8def-1234567890ab.npvs</code>",
                                parse_mode=ParseMode.HTML,
                                reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
                            )
                            return
                new_id = await db.add_qr_file(
                    pid,
                    msg.document.file_id,
                    orig_name,
                    msg.caption or "",
                    user.id,
                    unique_id=msg.document.file_unique_id,
                    valid_days=settings.redeem_valid_days,
                    xui_uuid=extracted_u,
                )
                total = await db.count_available_stock(pid)
                if new_id is None:
                    await msg.reply_text(
                        f"⚠️ File <code>{esc(orig_name)}</code> is already in stock — skipped (duplicate protection). "
                        f"Total stock: <b>{total}</b>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
                    )
                    return
                if state.get("batch_tag"):
                    await db.set_stock_batch_tag([new_id], state["batch_tag"])
                state["added"] = int(state.get("added", 0)) + 1
                await msg.reply_text(
                    f"✅ Saved file #{state['added']}: <code>{esc(orig_name)}</code>" + (f"\n🔑 UUID: <code>{esc(extracted_u)}</code>" if extracted_u else "") + f"\n📦 Total stock: <b>{total}</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
                )
                code = await db.get_redeem_code_plain(new_id)
                if code:
                    await msg.reply_text(
                        f"🎟️ Item #{new_id} redeem code: <code>{esc(code)}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                return

            if not fname.endswith(".txt"):
                await msg.reply_text(
                    "⚠️ For <b>ESIM</b> products, only <code>.txt</code> files (1 code per line) are supported.\n"
                    "To upload deliverable files (configs, PDF, ZIP, etc.), switch this product's <b>🏷️ Type</b> to <code>FILE</code> first.",
                    parse_mode=ParseMode.HTML,
                )
                return
            if (msg.document.file_size or 0) > MAX_TXT_BYTES:
                await msg.reply_text("⚠️ File too large (max 1 MB). Split it into smaller files.")
                return
            tg_file = await msg.document.get_file()
            raw_bytes = await tg_file.download_as_bytearray()
            lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()
            if len(lines) > MAX_TXT_LINES:
                await msg.reply_text(f"⚠️ Too many lines (max {MAX_TXT_LINES}). Split the file.")
                return
            added_now, skipped, codes = await db.add_qr_texts_bulk(
                pid, lines, user.id, valid_days=settings.redeem_valid_days
            )
            if codes and state.get("batch_tag"):
                await db.set_stock_batch_tag([sid for sid, _ in codes], state["batch_tag"])
            state["added"] = int(state.get("added", 0)) + added_now
            total = await db.count_available_stock(pid)
            skip_note = f"\n⚠️ Skipped duplicates/invalid: <b>{skipped}</b>" if skipped else ""
            await msg.reply_text(
                f"✅ Imported <b>{added_now}</b> QR codes from <code>{esc(msg.document.file_name)}</code>! "
                f"Total stock: <b>{total}</b>{skip_note}",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
            )
            await _send_new_codes(msg, codes)
            return

        if msg.text:
            lines = [ln.strip() for ln in msg.text.splitlines() if ln.strip()]
            added_now, skipped, codes = await db.add_qr_texts_bulk(
                pid, lines, user.id, valid_days=settings.redeem_valid_days
            )
            if codes and state.get("batch_tag"):
                await db.set_stock_batch_tag([sid for sid, _ in codes], state["batch_tag"])
            state["added"] = int(state.get("added", 0)) + added_now
            total = await db.count_available_stock(pid)
            skip_note = f"\n⚠️ Skipped duplicates/invalid: <b>{skipped}</b>" if skipped else ""
            await msg.reply_text(
                f"✅ Saved <b>{added_now}</b> text/LPA QR code(s)! Total stock: <b>{total}</b>{skip_note}",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_upload_done_kb(pid, state.get("batch_tag", "")),
            )
            await _send_new_codes(msg, codes)
            return

        return

    # ---- Search Order by Order Code or SSH Username ----
    if action == "search_order" and msg.text:
        q_term = msg.text.strip()
        context.user_data.pop("admin_state", None)
        txt_os, kb_os = await _render_order_search_results(db, q_term)
        await msg.reply_text(txt_os, parse_mode=ParseMode.HTML, reply_markup=kb_os)
        return

    # ---- Find by sending a QR photo (matches photo-type stock only) ----
    if action == "search_stock" and msg.photo:
        await _show_search(msg, db, f"photo:{msg.photo[-1].file_unique_id}", context, edit=False, is_owner=_is_owner(user.id, settings))
        return

    # ---- Selcom Lipa QR picture (photo, or "-" to remove) ----
    if action == "upload_selcom_qr":
        from app.handlers.totp_admin import check_tfa_gate_msg
        if not await check_tfa_gate_msg(msg, user, context):
            return
        if msg.photo:
            await db.set_setting("selcom_qr_file_id", msg.photo[-1].file_id)
            await record_audit(db, settings, user, "SELCOM_QR_UPDATE", "set")
            context.user_data.pop("admin_state", None)
            await msg.reply_text("✅ Selcom Lipa QR saved. Customers now see it under 📷 Payment QR Code.")
        elif msg.text and msg.text.strip() == "-":
            await db.set_setting("selcom_qr_file_id", "")
            await record_audit(db, settings, user, "SELCOM_QR_UPDATE", "removed")
            context.user_data.pop("admin_state", None)
            await msg.reply_text("✅ Selcom Lipa QR removed.")
        else:
            await msg.reply_text("⚠️ Send the QR as a photo, or <code>-</code> to remove it.", parse_mode=ParseMode.HTML)
        return

    # Text-only actions below
    if not msg.text:
        return
    raw = msg.text.strip()
    if action in (
        "edit_price", "edit_tzs_price", "add_reseller", "add_coupon",
        "edit_ref_pct", "edit_rate", "set_flash_sale", "edit_loyalty_tiers", "edit_bundle_tiers",
        "add_product", "set_xui_prod", "upload_qr",
    ):
        from app.handlers.totp_admin import check_tfa_gate_msg
        if not await check_tfa_gate_msg(msg, user, context):
            return

    if action in ("manual_custom_reopen", "manual_custom_reject"):
        oid = int(state["order_id"])
        note = raw[:500]
        context.user_data.pop("admin_state", None)
        if action == "manual_custom_reopen":
            reopened = await verifier.request_new_proof(context.bot, oid, user.id, custom_note=note)
            if reopened is None:
                await msg.reply_text("⚠️ Oda hii tayari ilishashughulikiwa au haipo tena kwenye AWAITING_APPROVAL.")
                return
            await record_audit(db, settings, user, "SELCOM_MSG", reopened["order_code"], note[:80])
            await close_review_messages(context.bot, db, reopened, decision_line(reopened, admin_label(user), reason=note))
            await db.clear_review_messages(oid)
            await msg.reply_text(
                f"✅ Ujumbe umetumwa kwa mteja na Oda <b>#{esc(reopened['order_code'])}</b> imefunguliwa tena kwa screenshot mpya.",
                parse_mode=ParseMode.HTML,
            )
        else:
            rejected = await verifier.reject_manual(context.bot, oid, user.id, custom_reason=note)
            if rejected is None:
                await msg.reply_text("⚠️ Oda hii tayari ilishashughulikiwa au haipo tena kwenye AWAITING_APPROVAL.")
                return
            await record_audit(db, settings, user, "SELCOM_REJECT", rejected["order_code"], note[:80])
            await close_review_messages(context.bot, db, rejected, decision_line(rejected, admin_label(user), reason=note))
            await msg.reply_text(
                f"❌ Oda <b>#{esc(rejected['order_code'])}</b> imekataliwa na mteja amepewa sababu uliyoandika.",
                parse_mode=ParseMode.HTML,
            )
        return

    if action == "edit_delivery_note":
        pid = int(state["product_id"])
        raw = (msg.text or "").strip()
        if not raw:
            await msg.reply_text("⚠️ Send text for the delivery note (or <code>-</code> to reset).", parse_mode=ParseMode.HTML)
            return
        note_val = "" if raw in ("-", "clear", "default") else raw[:500]
        await db.update_product_delivery_note(pid, note_val)
        await record_audit(db, settings, user, "PRODUCT_NOTE", f"pid={pid} len={len(note_val)}")
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        label = esc(note_val) if note_val else "<i>default</i>"
        await msg.reply_text(
            f"✅ Delivery note updated to: {label}",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "set_xui_trial_prod":
        pid = int(state["product_id"])
        if raw.strip().upper() in ("DEFAULT", "RESET", "CLEAR"):
            await db.update_product_xui_trial_limits(pid, None, None)
            context.user_data.pop("admin_state", None)
            product = await db.get_product(pid)
            await msg.reply_text(
                "✅ Free Trial limit imerudishwa kwenye chaguo la jumla.",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_product_detail_kb(product) if product else None,
            )
            return
        t_parts = [x.strip() for x in raw.split("|")]
        if len(t_parts) != 2:
            await msg.reply_text(
                "⚠️ Format: <code>GB | Masaa</code> (mfano <code>0.3 | 6</code> au <code>0.5 | 24</code>).",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            t_gb_v = float(t_parts[0].replace(",", "."))
        except ValueError:
            t_gb_v = -1.0
        if not (0.05 <= t_gb_v <= 100.0):
            await msg.reply_text("⚠️ GB lazima iwe kati ya <code>0.05</code> na <code>100</code>.", parse_mode=ParseMode.HTML)
            return
        if not t_parts[1].isdigit() or not (1 <= int(t_parts[1]) <= 720):
            await msg.reply_text("⚠️ Masaa lazima yawe namba kati ya <code>1</code> na <code>720</code>.", parse_mode=ParseMode.HTML)
            return
        t_hrs_v = int(t_parts[1])
        await db.update_product_xui_trial_limits(pid, t_gb_v, t_hrs_v)
        await record_audit(db, settings, user, "PRODUCT_TRIAL_LIMIT", f"pid={pid} gb={t_gb_v:g} h={t_hrs_v}")
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(
            f"✅ Free Trial ya bidhaa imesetwa: <b>{t_gb_v:g} GB</b> · <b>{t_hrs_v}h</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "set_xui_prod":
        pid = int(state["product_id"])
        parts = [x.strip() for x in raw.split("|")]
        if len(parts) < 2 or not parts[0].isdigit():
            await msg.reply_text(
                "⚠️ Format: <code>INBOUND | GB | PROTO | HOST | SNI</code>\n"
                "Mfano: <code>101 | 50 | vmess | bug.vodacom.co.tz | g.rayoo.uk</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        ib_v = int(parts[0])
        try:
            gb_v = float(parts[1].replace(",", "."))
        except ValueError:
            gb_v = -1.0
        if ib_v <= 0 or gb_v < 0 or gb_v > 10000:
            await msg.reply_text("⚠️ Inbound ID > 0 na GB kati ya 0 na 10000.", parse_mode=ParseMode.HTML)
            return
        _st = context.application.bot_data["settings"]
        pr_v = (parts[2] if len(parts) >= 3 and parts[2] else _st.xui_protocol or "vmess").lower()
        if pr_v not in ("vless", "vmess", "trojan"):
            await msg.reply_text("⚠️ Protocol: <code>vless</code>, <code>vmess</code> au <code>trojan</code>.", parse_mode=ParseMode.HTML)
            return
        cur_p_obj = await db.get_product(pid) or {}
        host_v = parts[3].strip() if len(parts) >= 4 else str(cur_p_obj.get("xui_host") or "")
        sni_v = parts[4].strip() if len(parts) >= 5 else str(cur_p_obj.get("xui_sni") or "")
        port_raw = parts[5].strip() if len(parts) >= 6 else ""
        if host_v.upper() in ("CLEAR", "DEFAULT", "-"):
            host_v = ""
        if sni_v.upper() in ("CLEAR", "AUTO", "DEFAULT", "-"):
            sni_v = ""
        if len(parts) < 6:
            port_v = int(cur_p_obj.get("xui_port") or 0)
        elif not port_raw or port_raw.upper() in ("CLEAR", "DEFAULT", "AUTO", "-"):
            port_v = 0
        else:
            if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
                await msg.reply_text("⚠️ Port lazima iwe namba kati ya 1 na 65535 (mfano <code>80</code> au <code>443</code>).", parse_mode=ParseMode.HTML)
                return
            port_v = int(port_raw)
        await db.update_xui_product_config(pid, ib_v, gb_v, pr_v, host=host_v, sni=sni_v, port=port_v)
        if str((cur_p_obj or {}).get("product_type") or "").upper() not in ("XUI", "XUI_FILE"):
            await db.update_product_type(pid, "XUI")
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        h_disp = host_v or _st.xui_host or "Default"
        s_disp = f" · SNI: <code>{esc(sni_v)}</code>" if sni_v else ""
        p_disp = f" · Port: <code>{port_v or int(_st.xui_port or 443)}</code>"
        await msg.reply_text(
            f"✅ 3x-ui saved: Inbound <code>{ib_v}</code> · <b>{gb_v:g} GB</b> · <code>{pr_v}</code>\n"
            f"📡 Host: <code>{esc(h_disp)}</code>{s_disp}{p_disp}",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "edit_validity_days":
        pid = int(state["product_id"])
        try:
            vdays = int(raw)
        except ValueError:
            vdays = -1
        if not 0 <= vdays <= 3650:
            await msg.reply_text("⚠️ Send a whole number between <code>0</code> and <code>3650</code>.", parse_mode=ParseMode.HTML)
            return
        await db.update_product_validity_days(pid, vdays)
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(
            f"✅ Validity updated to <b>{vdays} days</b>!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "edit_bundle_tiers":
        from app.pricing import format_bundle_tiers, parse_bundle_tiers
        if raw in ("-", "off", "0"):
            await db.set_setting("bundle_tiers", "")
            await record_audit(db, settings, user, "BUNDLE_TIERS_SET", "OFF")
            context.user_data.pop("admin_state", None)
            await msg.reply_text("✅ Bundle discounts turned <b>OFF</b>.", parse_mode=ParseMode.HTML)
            return
        tiers = parse_bundle_tiers(raw)
        if not tiers:
            await msg.reply_text("⚠️ Invalid format. Example: <code>3:5,5:10</code>", parse_mode=ParseMode.HTML)
            return
        formatted = format_bundle_tiers(tiers)
        await db.set_setting("bundle_tiers", formatted)
        await record_audit(db, settings, user, "BUNDLE_TIERS_SET", formatted)
        context.user_data.pop("admin_state", None)
        pretty = ", ".join(f"<b>{q}+</b> → -{p}%" for q, p in tiers)
        await msg.reply_text(f"✅ Bundle discounts saved: {pretty}", parse_mode=ParseMode.HTML)
        return

    if action == "edit_loyalty_tiers":
        from app.pricing import parse_loyalty_tiers
        if raw.lower() in ("-", "0", "off", "clear", "none"):
            await db.set_loyalty_tiers("")
            context.user_data.pop("admin_state", None)
            await record_audit(db, settings, user, "LOYALTY_SET", "OFF")
            await msg.reply_text("🔴 Loyalty Cashback turned OFF.")
            return
        tiers = parse_loyalty_tiers(raw)
        if not tiers:
            await msg.reply_text(
                "⚠️ Invalid format. Send like <code>15:2,50:4,100:6</code> (spend >= 1, cashback 1-15%) or <code>-</code> to turn OFF.",
                parse_mode=ParseMode.HTML,
            )
            return
        saved = await db.set_loyalty_tiers(raw)
        context.user_data.pop("admin_state", None)
        pretty = ", ".join(f"<b>${sp:.0f}+</b> → {pct}%" for sp, pct in saved)
        await record_audit(db, settings, user, "LOYALTY_SET", raw[:80])
        await msg.reply_text(f"🏆 Loyalty Cashback saved: {pretty}", parse_mode=ParseMode.HTML)
        return

    if action == "set_flash_sale":
        import time as _time
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        from app.pricing import format_flash_scope

        try:
            disp_tz = ZoneInfo(settings.display_timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            disp_tz = timezone.utc

        if raw.lower() in ("-", "0", "off", "clear", "none"):
            await db.set_flash_sale(None)
            context.user_data.pop("admin_state", None)
            await record_audit(db, settings, user, "FLASH_SALE_OFF")
            from app.channel_board import expire_flash_sale_channel_posts, maybe_refresh_channel_board_debounced
            await expire_flash_sale_channel_posts(context.bot, db, settings, force=True)
            await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
            await msg.reply_text("🔴 Flash Sale imezimwa.")
            return

        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 2 or not parts[0].isdigit():
            await msg.reply_text(
                "⚠️ Muundo si sahihi. Tuma mfano:\n<code>15 | 24</code>\nau\n"
                "<code>15 | 2026-11-27 18:00 | 2026-11-29 23:59 | ALL</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        pct = int(parts[0])
        if not (1 <= pct <= 75):
            await msg.reply_text("⚠️ Punguzo lazima liwe kati ya 1% na 75%.")
            return

        def _parse_scope(sc_raw: str) -> str:
            sc = (sc_raw or "ALL").strip()
            if not sc or sc.upper() == "ALL":
                return "ALL"
            if sc.startswith("#") and sc[1:].isdigit():
                return f"PROD:{int(sc[1:])}"
            if sc.upper().startswith(("PROD:", "CAT:")):
                return sc
            return f"CAT:{sc[:40]}"

        now_s = int(_time.time())
        if parts[1].isdigit():
            hrs = int(parts[1])
            if not (1 <= hrs <= 720):
                await msg.reply_text("⚠️ Saa lazima ziwe kati ya 1 na 720.")
                return
            start_ts = now_s
            end_ts = now_s + hrs * 3600
            scope = _parse_scope(parts[2] if len(parts) >= 3 else "ALL")
        else:
            if len(parts) < 3:
                await msg.reply_text("⚠️ Weka tarehe ya kuanza NA kuisha: <code>PCT | YYYY-MM-DD HH:MM | YYYY-MM-DD HH:MM</code>", parse_mode=ParseMode.HTML)
                return
            try:
                dt_s = datetime.strptime(parts[1], "%Y-%m-%d %H:%M").replace(tzinfo=disp_tz)
                dt_e = datetime.strptime(parts[2], "%Y-%m-%d %H:%M").replace(tzinfo=disp_tz)
            except ValueError:
                await msg.reply_text("⚠️ Tarehe si sahihi. Tumia <code>YYYY-MM-DD HH:MM</code> (mf. <code>2026-11-27 18:00</code>).", parse_mode=ParseMode.HTML)
                return
            start_ts, end_ts = int(dt_s.timestamp()), int(dt_e.timestamp())
            if end_ts <= start_ts or end_ts <= now_s:
                await msg.reply_text("⚠️ Muda wa kuisha lazima uwe baada ya muda wa kuanza na uwe wa baadaye.")
                return
            scope = _parse_scope(parts[3] if len(parts) >= 4 else "ALL")

        cfg = {
            "active": True,
            "pct": pct,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "scope": scope,
            "title": f"Flash -{pct}%",
        }
        await db.set_flash_sale(cfg)
        context.user_data.pop("admin_state", None)
        s_str = datetime.fromtimestamp(start_ts, disp_tz).strftime("%Y-%m-%d %H:%M %Z")
        e_str = datetime.fromtimestamp(end_ts, disp_tz).strftime("%Y-%m-%d %H:%M %Z")
        await record_audit(db, settings, user, "FLASH_SALE_SET", f"-{pct}% {scope}", f"{s_str} -> {e_str}")
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        fl_kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton(text="📣 Tangaza Flash Sale Kwenye Channel", callback_data="cb:anfl")]])
            if (await db.get_setting("channel_board_chat_id", "")).strip()
            else None
        )
        await msg.reply_text(
            f"⚡ <b>Flash Sale Imepangwa!</b>\n\n"
            f"<blockquote>💸 <b>Punguzo:</b> -{pct}%\n"
            f"🎯 <b>Scope:</b> {esc(format_flash_scope(scope))}\n"
            f"▶️ <b>Start:</b> <code>{esc(s_str)}</code>\n"
            f"⏹️ <b>End:</b> <code>{esc(e_str)}</code></blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=fl_kb,
        )
        return

    if action == "set_upload_batch_tag":
        pid = int(state["product_id"])
        added_so_far = int(state.get("added", 0))
        tag = "" if raw in ("-", "clear", "none") else raw[:48]
        context.user_data["admin_state"] = {
            "action": "upload_qr",
            "product_id": pid,
            "added": added_so_far,
            "batch_tag": tag,
        }
        note_t = f"🏷️ Batch tag set to <code>{esc(tag)}</code>. Send your stock files/photos/codes now!" if tag else "🏷️ Batch tag cleared. Continue uploading!"
        await msg.reply_text(note_t, parse_mode=ParseMode.HTML, reply_markup=admin_upload_done_kb(pid, tag))
        return

    if action == "set_batch_expiry":
        tag = str(state.get("batch_tag") or "").strip()
        if not tag:
            context.user_data.pop("admin_state", None)
            await msg.reply_text("⚠️ Missing batch tag.")
            return
        exp_ts: int | None = None
        if raw.lower() in ("-", "0", "clear", "none", "off"):
            exp_ts = None
        elif raw.isdigit():
            days = int(raw)
            if not (1 <= days <= 3650):
                await msg.reply_text("⚠️ Send days between 1 and 3650, or YYYY-MM-DD, or 0 to clear.")
                return
            exp_ts = int(datetime.now(timezone.utc).timestamp()) + days * 86400
        else:
            try:
                dt = datetime.strptime(raw.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
                exp_ts = int(dt.timestamp())
            except ValueError:
                await msg.reply_text("⚠️ Invalid format. Send days (e.g. <code>30</code>), date <code>2026-12-31</code>, or <code>0</code>.", parse_mode=ParseMode.HTML)
                return
        n_upd = await db.set_batch_expiry(tag, exp_ts)
        context.user_data.pop("admin_state", None)
        exp_lbl = datetime.fromtimestamp(exp_ts, timezone.utc).strftime("%Y-%m-%d UTC") if exp_ts else "Cleared (no expiry)"
        await record_audit(db, settings, user, "BATCH_EXPIRY", tag, f"{exp_lbl} count={n_upd}")
        await msg.reply_text(
            f"⏰ Batch <code>{esc(tag)}</code> updated ({n_upd} available items): <b>{esc(exp_lbl)}</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "set_batch_cost":
        tag = str(state.get("batch_tag") or "").strip()
        if not tag:
            context.user_data.pop("admin_state", None)
            await msg.reply_text("⚠️ Missing batch tag.")
            return
        try:
            cost_val = Decimal("0.00") if raw.lower() in ("-", "0", "clear", "none") else Decimal(raw.strip().replace(",", "."))
            if not cost_val.is_finite() or cost_val < Decimal("0") or cost_val > Decimal("100000"):
                raise InvalidOperation()
        except InvalidOperation:
            await msg.reply_text("⚠️ Invalid cost. Send a number in USDT (e.g. <code>0.85</code> or <code>0</code>).", parse_mode=ParseMode.HTML)
            return
        n_upd = await db.set_batch_cost(tag, cost_val)
        context.user_data.pop("admin_state", None)
        await record_audit(db, settings, user, "BATCH_COST", tag, f"${cost_val:.2f} count={n_upd}")
        await msg.reply_text(
            f"💰 Batch <code>{esc(tag)}</code> unit cost set to <b>${cost_val:.2f} USDT</b> ({n_upd} items updated).",
            parse_mode=ParseMode.HTML,
        )
        return

    if action in ("edit_country_lock", "edit_country_block"):
        pid = int(state["product_id"])
        from app.country_lock import format_country_lock_label, normalize_prefixes
        norm = normalize_prefixes(raw, force_block=(action == "edit_country_block"))
        if norm is None:
            await msg.reply_text("⚠️ Msimbo si sahihi. Tuma kama <code>+255</code>, <code>except +255</code>, au <code>global</code>.", parse_mode=ParseMode.HTML); return
        await db.set_product_country_lock(pid, norm)
        await record_audit(db, settings, user, "PRODUCT_COUNTRY_LOCK", f"pid={pid}", norm or "global")
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(f"✅ Country Lock updated to <b>{esc(format_country_lock_label(norm, 'en'))}</b>!", parse_mode=ParseMode.HTML, reply_markup=admin_product_detail_kb(product) if product else None)
        return

    if action in ("edit_all_country_lock", "edit_all_country_block", "edit_cp_country_lock", "edit_cp_country_block"):
        from app.country_lock import format_country_lock_label, normalize_prefixes
        is_blk = action.endswith("_block")
        norm = normalize_prefixes(raw, force_block=is_blk)
        if norm is None:
            await msg.reply_text("⚠️ Msimbo si sahihi. Tuma kama <code>+255</code>, <code>except +255</code>, au <code>global</code>.", parse_mode=ParseMode.HTML)
            return
        context.user_data.pop("admin_state", None)
        if action.startswith("edit_cp_"):
            cid = int(state.get("target_id") or 0)
            await db.set_coupon_country_lock(cid, norm)
            await record_audit(db, settings, user, "COUPON_COUNTRY_LOCK", f"cid={cid}", norm or "global")
            coupons = await db.list_coupons()
            await msg.reply_text(
                f"✅ Promo Country Lock updated to <b>{esc(format_country_lock_label(norm, 'en'))}</b>!",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_coupons_kb(coupons),
            )
        else:
            cnt = await db.set_all_products_country_lock(norm)
            await db.set_setting("bulk_country_lock", norm)
            await record_audit(db, settings, user, "BULK_COUNTRY_LOCK", f"count={cnt}", norm or "global")
            products = await db.list_products(include_inactive=True)
            await msg.reply_text(
                f"✅ Bulk Country Lock updated on <b>{cnt}</b> products: <b>{esc(format_country_lock_label(norm, 'en'))}</b>!",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_products_kb(products),
            )
        return

    if action == "edit_category":
        pid = int(state["product_id"])
        cat = raw[:40]
        if not cat:
            await msg.reply_text("⚠️ Category cannot be empty.")
            return
        await db.update_product_category(pid, cat)
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(
            f"✅ Category updated to <b>{esc(cat)}</b>!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "adjust_wallet":
        parts = [x.strip() for x in raw.split("|")]
        try:
            uid = int(parts[0].split(':')[-1].strip())
        except ValueError:
            await msg.reply_text("⚠️ First value must be a valid numeric <code>USER_ID</code>.", parse_mode=ParseMode.HTML)
            return
        if uid <= 0:
            await msg.reply_text("⚠️ Invalid USER_ID.")
            return
        if len(parts) == 1:
            bal = await db.get_wallet_balance_usdt(uid)
            txs = await db.get_wallet_transactions(uid, limit=8)
            hist = "\n".join(
                f"• {'+' if tx['amount_usdt'] >= 0 else ''}{tx['amount_usdt']:.2f} USDT ({esc(tx['tx_type'])}) {esc(tx.get('reference') or '')}"
                for tx in txs
            ) or "<i>No transactions</i>"
            context.user_data.pop("admin_state", None)
            await msg.reply_text(
                f"👛 <b>Wallet for</b> <code>{uid}</code>\n"
                f"💰 <b>Balance:</b> <code>{bal:.2f} USDT</code>\n\n{hist}",
                parse_mode=ParseMode.HTML,
                reply_markup=await _home_kb(db, is_owner=_is_owner(user.id, settings)),
            )
            return
        from app.handlers.totp_admin import check_tfa_gate_msg
        if not await check_tfa_gate_msg(msg, user, context):
            return
        try:
            from decimal import Decimal, InvalidOperation
            amt = Decimal(parts[1].replace(",", "."))
        except (InvalidOperation, ValueError):
            await msg.reply_text("⚠️ Amount must be a number (e.g. <code>5.00</code> or <code>-2.00</code>).", parse_mode=ParseMode.HTML)
            return
        if not amt.is_finite() or amt == 0 or abs(amt) > Decimal("10000"):
            await msg.reply_text("⚠️ Amount must be non-zero and within ±10,000 USDT.")
            return
        note = parts[2][:160] if len(parts) >= 3 and parts[2] else ("Admin Top-Up" if amt > 0 else "Admin Deduction")
        tx_type = "TOPUP" if amt > 0 else "DEBIT"
        wres = await db.adjust_wallet(uid, amt, tx_type, note)
        if wres:
            await record_audit(db, settings, user, f"WALLET_{tx_type}", str(uid), f"{amt:+.2f} USDT | {note}")
        if not wres:
            await msg.reply_text("⚠️ Cannot deduct: user wallet balance would go below 0.00 USDT.")
            return
        context.user_data.pop("admin_state", None)
        sign = "+" if amt > 0 else ""
        try:
            u_lang = await db.get_user_lang(uid)
            notice = (
                f"👛 <b>{'Salio la Wallet Limesasishwa' if u_lang == 'sw' else 'Wallet Balance Updated'}</b>\n\n"
                f"• {'Mabadiliko' if u_lang == 'sw' else 'Change'}: <b>{sign}{amt:.2f} USDT</b>\n"
                f"• {'Maelezo' if u_lang == 'sw' else 'Note'}: {esc(note)}\n"
                f"• {'Salio Jipya' if u_lang == 'sw' else 'New Balance'}: <b>{wres['new_balance_usdt']:.2f} USDT</b>"
            )
            await context.bot.send_message(chat_id=uid, text=notice, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await msg.reply_text(
            f"✅ Wallet updated for <code>{uid}</code>: <b>{sign}{amt:.2f} USDT</b>\n"
            f"💰 New Balance: <b>{wres['new_balance_usdt']:.2f} USDT</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=await _home_kb(db, is_owner=_is_owner(user.id, settings)),
        )
        return

    if action == "add_reseller":
        parts = [x.strip() for x in raw.split("|")]
        if len(parts) != 2:
            await msg.reply_text("⚠️ Format: <code>USER_ID | DISCOUNT_PERCENT</code>", parse_mode=ParseMode.HTML)
            return
        try:
            uid = int(parts[0].split(':')[-1].strip())
            pct = int(parts[1])
        except ValueError:
            await msg.reply_text("⚠️ USER_ID and DISCOUNT_PERCENT must be whole numbers.")
            return
        if uid <= 0 or not 0 <= pct <= 80:
            await msg.reply_text("⚠️ Discount must be between 0 and 80%.")
            return
        await db.set_user_reseller_discount(uid, pct)
        await record_audit(db, settings, user, "RESELLER_SET", str(uid), f"{pct}%")
        context.user_data.pop("admin_state", None)
        resellers = await db.list_resellers()
        status_msg = f"👑 User <code>{uid}</code> set to <b>-{pct}% VIP</b>!" if pct > 0 else f"✅ Removed VIP discount for <code>{uid}</code>."
        await msg.reply_text(status_msg, parse_mode=ParseMode.HTML, reply_markup=admin_resellers_kb(resellers))
        return

    if action == "edit_ref_pct":
        try:
            pct = int(raw)
        except ValueError:
            pct = -1
        if not 0 <= pct <= 50:
            await msg.reply_text("⚠️ Send a whole number between <code>0</code> and <code>50</code>.", parse_mode=ParseMode.HTML)
            return
        await db.set_setting("referral_pct", str(pct))
        await record_audit(db, settings, user, "REFERRAL_PCT_SET", f"{pct}%")
        context.user_data.pop("admin_state", None)
        await msg.reply_text(
            f"✅ Referral commission saved: <b>{pct}%</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "add_coupon":
        parts = [x.strip() for x in raw.split("|")]
        if len(parts) < 3:
            await msg.reply_text(
                "⚠️ Format: <code>CODE | PERCENT/FIXED | VALUE | MAX_USES | DAYS</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        code = parts[0].upper().replace(" ", "")[:32]
        dtype = parts[1].upper()
        val = _price_or_none(parts[2])
        if not code or dtype not in ("PERCENT", "FIXED") or val is None:
            await msg.reply_text("⚠️ Invalid code, type (PERCENT/FIXED), or value.")
            return
        if dtype == "PERCENT" and val > Decimal("95"):
            await msg.reply_text("⚠️ Percent discount cannot exceed 95%.")
            return
        try:
            max_uses = int(parts[3]) if len(parts) > 3 and parts[3] else 0
            valid_days = int(parts[4]) if len(parts) > 4 and parts[4] else 0
        except ValueError:
            await msg.reply_text("⚠️ MAX_USES and VALID_DAYS must be whole numbers.")
            return
        new_id = await db.create_coupon(code, dtype, val, max_uses=max_uses, valid_days=valid_days)
        if new_id is None:
            await msg.reply_text("⚠️ That promo code already exists.")
            return
        await record_audit(db, settings, user, "COUPON_ADD", code, f"{dtype}:{val}")
        context.user_data.pop("admin_state", None)
        coupons = await db.list_coupons()
        await msg.reply_text(
            f"✅ Created promo code <code>{esc(code)}</code>!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_coupons_kb(coupons),
        )
        return

    if action == "edit_rate":
        try:
            rate = int(raw.replace(",", "").replace(" ", ""))
        except ValueError:
            rate = 0
        if not 1 <= rate <= 100000:
            await msg.reply_text("⚠️ Invalid rate. Send a whole number, e.g. <code>2700</code>", parse_mode=ParseMode.HTML)
            return
        await db.set_setting("usdt_tzs_rate", str(rate))
        await record_audit(db, settings, user, "TZS_RATE_SET", str(rate))
        context.user_data.pop("admin_state", None)
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await msg.reply_text(
            f"✅ Rate saved: <b>1 USDT = {rate:,} TZS</b>. New Selcom orders use it right away.",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "edit_tzs_price":
        pid = int(state["product_id"])
        if raw == "-":
            await db.set_product_tzs_price(pid, None)
            context.user_data.pop("admin_state", None)
            await msg.reply_text("✅ Fixed TZS price removed (now USDT × rate).")
            return
        try:
            tzs = int(raw.replace(",", "").replace(" ", ""))
        except ValueError:
            tzs = 0
        if not 100 <= tzs <= 100_000_000:
            await msg.reply_text("⚠️ Invalid amount. Example: <code>25000</code>", parse_mode=ParseMode.HTML)
            return
        await db.set_product_tzs_price(pid, tzs)
        await record_audit(db, settings, user, "PRODUCT_TZS_PRICE", f"prod:{pid}", f"{tzs} TZS")
        context.user_data.pop("admin_state", None)
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await msg.reply_text(f"✅ Fixed Selcom price saved: <b>{tzs:,} TZS</b>.", parse_mode=ParseMode.HTML)
        return

    if action in ("edit_item_note", "edit_item_act"):
        iid = int(state["item_id"])
        caller_owner = _is_owner(user.id, settings)
        if not caller_owner:
            chk_item = await db.get_stock_item_detail(iid)
            if not chk_item or chk_item["status"] != "SOLD":
                context.user_data.pop("admin_state", None)
                await msg.reply_text("⛔ Owner only: Staff can only edit SOLD items.")
                return
        field = "admin_note" if action == "edit_item_note" else "activation_code"
        value = "" if raw == "-" else raw
        ok = await db.set_stock_field(iid, field, value)
        context.user_data.pop("admin_state", None)
        if not ok:
            await msg.reply_text("⚠️ eSIM not found.")
            return
        await record_audit(db, settings, user, f"STOCK_{field.upper()}", f"item:{iid}", value[:60])
        text, kb = await _render_item(db, iid, context.user_data.get("stock_back", "a:stock"), is_owner=caller_owner)
        label = "📝 Note" if field == "admin_note" else "🔑 Activation code"
        await msg.reply_text(
            f"✅ {label} {'cleared' if not value else 'saved'}.\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    if action == "search_stock":
        if len(raw) > 300:
            await msg.reply_text("⚠️ Search text too long.")
            return
        await _show_search(msg, db, raw, context, edit=False, is_owner=_is_owner(user.id, settings))
        return

    if action == "add_product":
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 3:
            await msg.reply_text(
                "⚠️ Invalid format. Use:\n<code>Name EN | Name SW | Price USDT | Desc EN | Desc SW</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        name_en = parts[0][:MAX_NAME_LEN]
        name_sw = (parts[1] or name_en)[:MAX_NAME_LEN]
        if not name_en:
            await msg.reply_text("⚠️ Product name cannot be empty.")
            return
        price = _price_or_none(parts[2])
        if price is None:
            await msg.reply_text("⚠️ Invalid price. Example: <code>5.00</code>", parse_mode=ParseMode.HTML)
            return
        raw_type = parts[6].strip() if len(parts) > 6 else ""
        ptype = parse_type(raw_type)
        default_desc = (
            "Manual / custom service delivery."
            if ptype == "MANUAL"
            else (
                "Instant digital file delivery."
                if ptype == "FILE"
                else ("Instant digital delivery." if ptype == "CODE" else "Instant Global eSIM QR code.")
            )
        )
        desc_en = (parts[3] if len(parts) > 3 and parts[3] else default_desc)[:MAX_DESC_LEN]
        desc_sw = (parts[4] if len(parts) > 4 and parts[4] else desc_en)[:MAX_DESC_LEN]
        category = (parts[5] if len(parts) > 5 and parts[5] else "Global")[:40]
        if ptype is None:
            valid = ", ".join(TYPES.keys())
            await msg.reply_text(
                f"⚠️ Unknown product type <code>{esc(raw_type)}</code>. Use one of: <code>{valid}</code> (or leave blank for ESIM).",
                parse_mode=ParseMode.HTML,
            )
            return
        new_id = await db.add_product(name_en, name_sw, desc_en, desc_sw, price, category=category, product_type=ptype)
        await record_audit(db, settings, user, "PRODUCT_ADD", f"prod:{new_id}", f"{name_en[:40]} ${price:.2f}")
        context.user_data.pop("admin_state", None)
        product = await db.get_product(new_id)
        await msg.reply_text(
            f"✅ Created product <b>{esc(name_en)}</b> ({price:.2f} USDT · Type: <code>{esc(ptype)}</code>)!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "edit_price":
        pid = int(state["product_id"])
        price = _price_or_none(raw)
        if price is None:
            await msg.reply_text("⚠️ Invalid USDT price. Try e.g. <code>3.50</code>", parse_mode=ParseMode.HTML)
            return
        await db.update_product_price(pid, price)
        await record_audit(db, settings, user, "PRODUCT_PRICE", f"prod:{pid}", f"{price:.2f} USDT")
        context.user_data.pop("admin_state", None)
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        product = await db.get_product(pid)
        await msg.reply_text(
            f"✅ Updated price to <b>{price:.2f} USDT</b>!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "edit_name":
        pid = int(state["product_id"])
        parts = [p.strip() for p in raw.split("|")]
        name_en = parts[0][:MAX_NAME_LEN]
        name_sw = (parts[1] if len(parts) > 1 and parts[1] else name_en)[:MAX_NAME_LEN]
        if not name_en:
            await msg.reply_text("⚠️ Name cannot be empty.")
            return
        await db.update_product_names(pid, name_en, name_sw)
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(
            f"✅ Updated product name to <b>{esc(name_en)}</b>!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return

    if action == "edit_desc":
        pid = int(state["product_id"])
        parts = [p.strip() for p in raw.split("|")]
        desc_en = parts[0][:MAX_DESC_LEN]
        desc_sw = (parts[1] if len(parts) > 1 and parts[1] else desc_en)[:MAX_DESC_LEN]
        await db.update_product_descriptions(pid, desc_en, desc_sw)
        context.user_data.pop("admin_state", None)
        product = await db.get_product(pid)
        await msg.reply_text(
            "✅ Updated product description!",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_detail_kb(product) if product else None,
        )
        return
