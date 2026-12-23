"""Approximate multi-currency display hints based on verified buyer phone prefix.

Actual checkout settlement always stays in USDT / TZS (unchanged).
Rates can be overridden via bot_settings keys `fx_rate:<CURRENCY>`.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Mapping

# (prefix_digits, currency_code, default_per_usdt)
_PREFIX_FX_TABLE: tuple[tuple[str, str, int], ...] = (
    ("255", "TZS", 2700),
    ("254", "KES", 130),
    ("256", "UGX", 3700),
    ("250", "RWF", 1350),
    ("257", "BIF", 2950),
    ("260", "ZMW", 27),
    ("234", "NGN", 1550),
    ("27", "ZAR", 18),
)


def currency_for_phone(phone: str | None) -> tuple[str, int] | None:
    """Return (currency_code, default_rate_per_usdt) for a phone number, or None."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if not digits:
        return None
    for prefix, cur, default_rate in sorted(_PREFIX_FX_TABLE, key=lambda x: -len(x[0])):
        if digits.startswith(prefix):
            return cur, default_rate
    return None


def format_local_fx_hint(
    usdt_amount: Decimal | str | float,
    verified_phone: str | None,
    *,
    tzs_rate: int = 2700,
    overrides: Mapping[str, str] | None = None,
    exclude_currencies: tuple[str, ...] = (),
) -> str:
    """Format e.g. '≈ 650 KES' for a verified buyer's local currency, or '' if unavailable."""
    match = currency_for_phone(verified_phone)
    if not match:
        return ""
    cur, default_rate = match
    if cur in exclude_currencies:
        return ""
    rate_dec = Decimal(tzs_rate if cur == "TZS" and int(tzs_rate or 0) > 0 else default_rate)
    if overrides:
        raw_ov = str(overrides.get(f"fx_rate:{cur}") or overrides.get(cur) or "").strip()
        if raw_ov:
            try:
                cand = Decimal(raw_ov)
                if cand.is_finite() and cand > 0:
                    rate_dec = cand
            except InvalidOperation:
                pass
    try:
        amt = Decimal(str(usdt_amount))
    except (InvalidOperation, ValueError):
        return ""
    if not amt.is_finite() or amt <= 0:
        return ""
    local_val = (amt * rate_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"≈ {int(local_val):,} {cur}"
