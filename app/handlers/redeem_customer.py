"""Customer side of the redeem-code system."""
from __future__ import annotations

import logging
import math

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.database import Database
from app.guards import replace_ui_msg, send_with_retry
from app.handlers.states import clear_await, set_await
from app.keyboards import cancel_await_kb
from app.locales import esc, t
from app.redeem import normalize_code
from app.verifier import PaymentVerifier

logger = logging.getLogger(__name__)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, Settings, PaymentVerifier]:
    bd = context.application.bot_data
    return bd["db"], bd["settings"], bd["verifier"]


async def prompt_redeem(context: ContextTypes.DEFAULT_TYPE, chat_id: int, lang: str) -> None:
    set_await(context, "redeem")
    sent = await send_with_retry(
        context.bot.send_message,
        chat_id=chat_id,
        text=t("ask_redeem", lang),
        parse_mode=ParseMode.HTML,
        reply_markup=cancel_await_kb(lang),
    )
    await replace_ui_msg(context.bot, context, chat_id, getattr(sent, "message_id", None))


async def redeem_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/redeem <CODE>  (or /redeem alone, then send the code)."""
    db, _settings, _ = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat or chat.type != "private":
        return
    if context.args:
        await process_redeem(update, context, " ".join(context.args))
        return
    record = await db.upsert_user(user.id, user.username, user.full_name)
    try:
        await msg.delete()
    except TelegramError:
        pass
    await prompt_redeem(context, chat.id, record["lang"])


async def process_redeem(update: Update, context: ContextTypes.DEFAULT_TYPE, raw: str, *, skip_delete: bool = False) -> None:
    db, settings, verifier = _deps(context)
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    if not user or not msg or not chat:
        return
    bot = context.bot

    # 1) the message that contains the code never stays in the chat
    if not skip_delete:
        try:
            await msg.delete()
        except TelegramError:
            pass
    clear_await(context)

    record = await db.upsert_user(user.id, user.username, user.full_name)
    lang = record["lang"]

    async def say(text: str) -> None:
        await send_with_retry(
            bot.send_message,
            chat_id=chat.id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # 2) brute-force lock
    remaining = await db.redeem_lock_remaining(user.id)
    if remaining > 0:
        await say(t("redeem_locked", lang, minutes=max(1, math.ceil(remaining / 60))))
        return

    # 3) atomic claim. Malformed input counts as a failure too (no free probing).
    canonical = normalize_code(raw)
    result = None
    if canonical:
        code_hash = db.redeem.hash_code(canonical)
        peek = await db.peek_redeem_product(code_hash, user_id=user.id)
        if peek and (peek.get("allowed_country_prefixes") or "").strip():
            from app.handlers.customer import ensure_product_country_access
            ok_geo = await ensure_product_country_access(
                context, user, chat.id, int(peek["product_id"]), lang,
                pending_action="redeem", redeem_code=canonical,
            )
            if not ok_geo:
                return
        result = await db.redeem_claim(code_hash, user.id, chat.id, lang)

    if not result:
        info = await db.redeem_record_failure(user.id)
        if info["locked_now"]:
            await verifier.alert_admins(
                bot,
                "🚨 <b>Redeem brute-force lock</b>\n"
                f"User <b>{esc(user.full_name)}</b> "
                f"({'@' + esc(user.username) if user.username else 'no username'}) "
                f"[<code>{user.id}</code>] failed {info['failures']} times and is locked for "
                f"{info['lock_seconds'] // 60} min.",
            )
            await say(t("redeem_locked", lang, minutes=info["lock_seconds"] // 60))
        else:
            set_await(context, "redeem")
            await send_with_retry(
                bot.send_message,
                chat_id=chat.id,
                text=t("redeem_bad", lang),
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_await_kb(lang),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        return

    await db.redeem_clear_failures(user.id)
    order, item = result["order"], result["qr_item"]
    await say(t("redeem_ok", lang))
    delivered = await verifier.deliver_and_mark(bot, order, item)  # failed sends are retried by the background job

    # 4) tell the admins
    text = (
        "🎟️ <b>Redeem code claimed</b>\n\n"
        "<blockquote>"
        f"👤 <b>Customer:</b> {esc(user.full_name)} "
        f"({'@' + esc(user.username) if user.username else 'no username'}) [<code>{user.id}</code>]\n"
        f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
        f"🎟️ <b>Item:</b> #{item['id']} ({'✅ Delivered' if delivered else '⏳ Retrying'})\n"
        f"🧾 <b>Order:</b> #{esc(order['order_code'])}\n"
        f"📦 <b>Sellable stock left:</b> {result['remaining_stock']}"
        + (f"\n🔒 <b>Admin note:</b> {esc(item['admin_note'])}" if item.get("admin_note") else "")
        + "</blockquote>"
    )
    await verifier.alert_admins(bot, text)
    if not item.get("reserve_for_redeem"):
        from app.channel_board import maybe_refresh_channel_board_debounced
        await maybe_refresh_channel_board_debounced(bot, db, settings)
    if (
        result["remaining_stock"] < settings.low_stock_threshold
        and not item.get("reserve_for_redeem")
        and (result.get("product") or {}).get("vendor_id") is None
    ):
        await verifier.alert_admins(
            bot,
            f"⚠️ <b>LOW STOCK</b> — {esc(order['product_name_snapshot'])}: "
            f"<b>{result['remaining_stock']}</b> left (threshold {settings.low_stock_threshold}).",
        )
