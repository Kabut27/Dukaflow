"""Tiny helpers for the 'bot is waiting for the customer to type something' state."""
from __future__ import annotations

import time
from typing import Any

from telegram.ext import ContextTypes

AWAIT_TTL_SECONDS = 15 * 60
_FLOW_TTLS: dict[str, int] = {
    "payment_proof": 60 * 60,
    "topup_proof": 60 * 60,
    "dalipay_phone": 60 * 60,
    "dalipay_topup_phone": 60 * 60,
    "support_msg": 30 * 60,
    "order_chat": 30 * 60,
    "vnd_stock": 30 * 60,
}
_KEY = "await"


def set_await(context: ContextTypes.DEFAULT_TYPE, kind: str, *, ttl: int | None = None, **extra: Any) -> None:
    eff_ttl = max(60, int(ttl if ttl is not None else _FLOW_TTLS.get(kind, AWAIT_TTL_SECONDS)))
    context.user_data[_KEY] = {**extra, "type": kind, "ts": time.time(), "ttl": eff_ttl}


def touch_await(context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.user_data.get(_KEY)
    if isinstance(state, dict):
        state["ts"] = time.time()


def get_await(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any] | None:
    state = context.user_data.get(_KEY)
    if not isinstance(state, dict):
        return None
    try:
        ts_val = float(state.get("ts", 0))
        ttl_val = max(60.0, float(state.get("ttl", AWAIT_TTL_SECONDS)))
    except (TypeError, ValueError):
        context.user_data.pop(_KEY, None)
        return None
    now = time.time()
    if (now - ts_val) > ttl_val or ts_val > (now + 60.0):
        context.user_data.pop(_KEY, None)
        return None
    return state


def clear_await(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(_KEY, None)
