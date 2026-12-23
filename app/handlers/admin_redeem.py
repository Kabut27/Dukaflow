"""Admin actions on a single eSIM's redeem code: show, regenerate, reserve."""
from __future__ import annotations

from typing import Awaitable, Callable

from telegram.constants import ParseMode
from telegram.error import TelegramError

from app.database import Database
from app.handlers.audit import record_audit
from app.keyboards import admin_item_regen_confirm_kb
from app.locales import esc

REDEEM_ACTIONS = ("rc", "rg", "rgc", "rs")

Render = Callable[[Database, int, str], Awaitable[tuple]]
Edit = Callable[..., Awaitable[None]]


async def handle_item_redeem_action(
    query, context, db: Database, action: str, iid: int, back_cb: str,
    render_item: Render, safe_edit: Edit, valid_days: int, admin_chat_id: int,
    *, settings=None, user=None, verifier=None,
) -> None:
    item = await db.get_stock_item_detail(iid)
    if not item:
        await query.answer("eSIM not found.", show_alert=True)
        return

    if action == "rs":
        if item["status"] != "AVAILABLE":
            await query.answer("Only unsold eSIMs can be reserved.", show_alert=True)
            return
        now_reserved = not bool(item.get("reserve_for_redeem"))
        ok_rs = await db.set_reserve_for_redeem(iid, now_reserved)
        if not ok_rs:
            await query.answer(
                "⚠️ Hii imefungwa kwa Gift Order au Welcome Gift — haiwezi kubadilishwa.",
                show_alert=True,
            )
            return
        if settings and user:
            await record_audit(db, settings, user, "REDEEM_RESERVE", f"item:{iid}", f"reserved={int(now_reserved)}")
        if not now_reserved:
            if verifier is not None and item.get("product_id"):
                await verifier.notify_waitlist_for_product(context.bot, int(item["product_id"]))
            if settings is not None:
                from app.channel_board import maybe_refresh_channel_board_debounced
                await maybe_refresh_channel_board_debounced(context.bot, db, settings, min_gap_s=0.0)
        await query.answer(
            "🔒 Reserved: removed from public shop sales." if now_reserved else "🔓 Back on public sale.",
            show_alert=False,
        )
        text, kb = await render_item(db, iid, back_cb)
        await safe_edit(query, text, kb)
        return

    if item["status"] != "AVAILABLE" or item.get("redeem_used_at"):
        await query.answer("This eSIM is already sold/redeemed.", show_alert=True)
        return

    if action in ("rg", "rgc") and (item.get("gift_order_id") or item.get("welcome_gifted_to")):
        await query.answer(
            "⚠️ Code hii tayari imetolewa kama Gift/Welcome Gift — haiwezi kugeuzwa.",
            show_alert=True,
        )
        return

    if action == "rc":
        if user is not None:
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        code = await db.get_redeem_code_plain(iid)
        await query.answer()
        if not code:
            try:
                await context.bot.send_message(
                    chat_id=admin_chat_id,
                    text="⚠️ Code cannot be decrypted (REDEEM_SECRET / REDEEM_ENC_KEY changed?). Use ♻️ Regenerate Code.",
                )
            except TelegramError:
                pass
            return
        if settings and user:
            await record_audit(db, settings, user, "REDEEM_SHOW_CODE", f"item:{iid}")
        gift_warn = ""
        if item.get("gift_order_id") or item.get("welcome_gifted_to"):
            gift_warn = "⚠️ <b>WARNING: Assigned to Paid Gift Order / Welcome Gift! Do NOT give to another buyer.</b>\n\n"
        try:
            await context.bot.send_message(
                chat_id=admin_chat_id,
                text=f"{gift_warn}🎟️ <b>Redeem code — Item #{iid}</b>\n<code>{esc(code)}</code>\n\n"
                     "<i>Delete this message after copying it.</i>",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    if action == "rg":
        await query.answer()
        await safe_edit(
            query,
            f"♻️ <b>Regenerate the code of eSIM #{iid}?</b>\n\n"
            "<blockquote>The old code stops working immediately.</blockquote>",
            admin_item_regen_confirm_kb(iid),
        )
        return

    if action == "rgc":
        if user is not None:
            from app.handlers.totp_admin import check_tfa_gate
            if not await check_tfa_gate(query, user, context):
                return
        code = await db.regenerate_redeem_code(iid, valid_days)
        if not code:
            await query.answer("Could not regenerate.", show_alert=True)
            return
        if settings and user:
            await record_audit(db, settings, user, "REDEEM_REGEN", f"item:{iid}")
        await query.answer("♻️ New code created.")
        try:
            await context.bot.send_message(
                chat_id=admin_chat_id,
                text=f"🎟️ <b>New redeem code — Item #{iid}</b>\n<code>{esc(code)}</code>",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        text, kb = await render_item(db, iid, back_cb)
        await safe_edit(query, text, kb)
