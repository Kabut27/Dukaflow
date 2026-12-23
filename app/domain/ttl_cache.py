"""Bounded timestamped entry helper for single-process rate-limit/cooldown maps."""
from __future__ import annotations

from typing import Any


def prune_expired_stamps(stamps: dict[Any, float], now_monotonic: float, max_age_s: float, max_entries: int = 500) -> dict[Any, float]:
    age_cap = max(1.0, float(max_age_s))
    expired_keys = [k for k, ts in stamps.items() if (now_monotonic - float(ts)) > age_cap]
    for k in expired_keys:
        stamps.pop(k, None)
    if len(stamps) > max_entries:
        overflow = len(stamps) - max_entries
        for k in list(stamps.keys())[:overflow]:
            stamps.pop(k, None)
    return stamps
