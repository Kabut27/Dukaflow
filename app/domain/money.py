"""Channel-agnostic USDT sub-cent unit and TZS currency helpers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP

UNITS_PER_USDT = Decimal("10000")
CENT = Decimal("0.01")


def to_units(amount: str | Decimal | int | float) -> int:
    dec = Decimal(str(amount))
    if not dec.is_finite():
        raise ValueError("Amount must be finite")
    return int((dec * UNITS_PER_USDT).to_integral_value(ROUND_HALF_UP))


def from_units_floor(units: int) -> Decimal:
    return (Decimal(int(units or 0)) / UNITS_PER_USDT).quantize(CENT, rounding=ROUND_DOWN)


def from_units_ceil(units: int) -> Decimal:
    return (Decimal(int(units or 0)) / UNITS_PER_USDT).quantize(CENT, rounding=ROUND_CEILING)


def format_usdt(amount: str | Decimal) -> str:
    try:
        dec = Decimal(str(amount)).quantize(CENT, rounding=ROUND_HALF_UP)
        return f"{dec:.2f}"
    except (InvalidOperation, ValueError):
        return "0.00"
