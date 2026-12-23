"""Small helpers that keep the bot responsive and safe under concurrent updates."""
from __future__ import annotations

import asyncio
import functools
import logging
import time
import weakref
from typing import Any, Awaitable, Callable

from telegram import Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[Any]]

ADMIN_TRANSIENT_KEYS = ("admin_state", "broadcast_state", "ban_await", "support_reply_uid", "staff_await", "tfa_await", "channel_state")
ADMIN_STATE_TTL_SECONDS = 1800  # 30 min idle auto-expire


def per_user(handler: Handler) -> Handler:
    """Updates from DIFFERENT users run in parallel (a slow payment check can no longer freeze
    /start for everybody), while updates from the SAME user still run strictly in order
    (no double-order races, no mixed-up admin upload state).

    Locks live in a WeakValueDictionary: a lock exists only while some handler holds or waits on it,
    so `bot_data` never grows with every user that ever wrote to the bot (no memory leak)."""

    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
        user = update.effective_user
        if user is None:
            return await handler(update, context)
        locks: weakref.WeakValueDictionary[int, asyncio.Lock] = context.application.bot_data.setdefault(
            "_user_locks", weakref.WeakValueDictionary()
        )
        lock = locks.get(user.id)  # strong reference kept in this frame until the handler ends
        if lock is None:
            lock = asyncio.Lock()
            locks[user.id] = lock
        async with lock:
            ud = context.user_data
            if isinstance(ud, dict):
                now_ts = time.time()
                prev_ts = ud.get("_last_act_ts")
                if (
                    isinstance(prev_ts, (int, float))
                    and ((now_ts - prev_ts) > ADMIN_STATE_TTL_SECONDS or prev_ts > now_ts + 60)
                ):
                    for _k in ADMIN_TRANSIENT_KEYS:
                        ud.pop(_k, None)
                ud["_last_act_ts"] = now_ts
            return await handler(update, context)

    return wrapper


def on_cooldown(context: ContextTypes.DEFAULT_TYPE, key: str, seconds: float) -> bool:
    """True if `key` was used less than `seconds` ago for this user (and does NOT refresh the timer).
    Otherwise records the use and returns False. Used for /start and bottom-keyboard taps."""
    ud = getattr(context, "user_data", None)
    if not isinstance(ud, dict):
        return False
    now = time.monotonic()
    stamps: dict[str, float] = ud.setdefault("_cooldowns", {})
    if len(stamps) > 40:
        for old_k in [k for k, ts in stamps.items() if (now - ts) > 300.0]:
            stamps.pop(old_k, None)
    last = stamps.get(key)
    if last is not None and 0 <= now - last < seconds:
        return True
    stamps[key] = now
    return False


async def send_with_retry(send: Callable[..., Awaitable[Any]], *args: Any, attempts: int = 3, **kwargs: Any) -> Any:
    """Retry a Telegram call on flood-wait / timeouts so a single network hiccup never means
    'the bot did not answer until I pressed /start again'."""
    eff_attempts = max(1, int(attempts))
    last_exc: Exception | None = None
    for attempt in range(eff_attempts):
        if attempt > 0:
            for val in (*args, *kwargs.values()):
                if hasattr(val, "seek") and callable(val.seek):
                    try:
                        val.seek(0)
                    except Exception:
                        pass
        try:
            return await send(*args, **kwargs)
        except RetryAfter as exc:
            last_exc = exc
            ra = exc.retry_after
            wait_s = (ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 0.5
            if wait_s > 25.0 or attempt + 1 >= eff_attempts:
                raise
            await asyncio.sleep(wait_s)
        except (TimedOut, NetworkError) as exc:
            last_exc = exc
            logger.warning("Telegram call failed (%s), attempt %s/%s", type(exc).__name__, attempt + 1, eff_attempts)
            if attempt + 1 < eff_attempts:
                await asyncio.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


UI_MSG_BUCKET = "_ui_msg_ids"
WELCOME_MSG_BUCKET = "_welcome_msg_ids"
_UI_BUCKET_MAX = 2000


def _ui_store(context: ContextTypes.DEFAULT_TYPE, bucket: str) -> dict[int, int]:
    bd = getattr(getattr(context, "application", None), "bot_data", None)
    if not isinstance(bd, dict):
        return {}
    store = bd.setdefault(bucket, {})
    if len(store) > _UI_BUCKET_MAX:
        for old_cid in list(store.keys())[:400]:
            store.pop(old_cid, None)
    return store


async def replace_ui_msg(
    bot: Any,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    new_msg_id: int | None,
    *,
    bucket: str = UI_MSG_BUCKET,
) -> None:
    """Delete the previous screen message in this chat and remember the new one."""
    store = _ui_store(context, bucket)
    cid = int(chat_id)
    old_id = store.pop(cid, None)
    if new_msg_id and int(new_msg_id) > 0:
        store[cid] = int(new_msg_id)
    if old_id and old_id != new_msg_id and hasattr(bot, "delete_message"):
        try:
            await bot.delete_message(chat_id=cid, message_id=int(old_id))
        except Exception:  # noqa: BLE001 — >48h old or already deleted by user
            pass


async def clear_ui_msg(
    bot: Any,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    *,
    bucket: str = UI_MSG_BUCKET,
) -> None:
    """Delete and clear any tracked screen message for this chat."""
    store = _ui_store(context, bucket)
    cid = int(chat_id)
    old_id = store.pop(cid, None)
    if old_id and hasattr(bot, "delete_message"):
        try:
            await bot.delete_message(chat_id=cid, message_id=int(old_id))
        except Exception:  # noqa: BLE001
            pass


def untrack_ui_msg(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None) -> None:
    """Protect a message (e.g. active payment invoice or paid receipt) from being auto-deleted later."""
    if not message_id:
        return
    store = _ui_store(context, UI_MSG_BUCKET)
    cid = int(chat_id)
    if store.get(cid) == int(message_id):
        store.pop(cid, None)
