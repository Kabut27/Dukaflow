from __future__ import annotations
from datetime import datetime, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

@lru_cache(maxsize=32)
def _cached_tz(name: str) -> tuple[timezone | ZoneInfo, str]:
    try:
        tz = ZoneInfo(name)
        return tz, (datetime.now(tz).tzname() or name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return timezone.utc, "UTC"

def resolve_tz(tz_name: str = "Africa/Dar_es_Salaam") -> tuple[timezone | ZoneInfo, str]:
    return _cached_tz((tz_name or "UTC").strip() or "UTC")

def _safe_dt(ts: int | None, tz: timezone | ZoneInfo) -> datetime | None:
    if not ts:
        return None
    try:
        val = int(ts)
        if val > 10_000_000_000:
            val //= 1000
        return datetime.fromtimestamp(val, tz=tz)
    except (ValueError, TypeError, OverflowError, OSError):
        return None

def fmt_hm(ts: int | None, tz_name: str = "Africa/Dar_es_Salaam") -> tuple[str, str]:
    tz, label = resolve_tz(tz_name)
    dt = _safe_dt(ts, tz)
    if dt is None:
        return "-", "UTC"
    return dt.strftime("%H:%M"), (dt.tzname() or label)

def fmt_full(ts: int | None, tz_name: str = "Africa/Dar_es_Salaam", *, with_seconds: bool = False) -> tuple[str, str]:
    tz, label = resolve_tz(tz_name)
    dt = _safe_dt(ts, tz)
    if dt is None:
        return "-", "UTC"
    return dt.strftime("%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M"), (dt.tzname() or label)
