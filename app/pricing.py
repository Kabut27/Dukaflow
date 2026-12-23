"""Pure pricing & tiered bundle discount helpers (R3 single source of truth)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP


def parse_bundle_tiers(raw: str | None) -> list[tuple[int, int]]:
    """Parse '3:5,5:10' -> sorted [(3, 5), (5, 10)]. Max tier discount capped at 50%."""
    out: dict[int, int] = {}
    for part in (raw or "").split(","):
        s = part.strip()
        if ":" not in s:
            continue
        q_s, p_s = s.split(":", 1)
        try:
            q = int(q_s.strip())
            p = int(p_s.strip())
        except ValueError:
            continue
        if 2 <= q <= 100 and 1 <= p <= 50:
            out[q] = p
    return sorted(out.items())


def format_bundle_tiers(tiers: list[tuple[int, int]]) -> str:
    return ",".join(f"{q}:{p}" for q, p in sorted(tiers))


def bundle_discount_pct(qty: int, tiers: list[tuple[int, int]]) -> int:
    """Return highest discount % whose minimum quantity <= qty (0 if none)."""
    best = 0
    for min_q, pct in tiers:
        if qty >= min_q and pct > best:
            best = pct
    return min(50, best)


def parse_flash_sale(raw: str | None) -> dict | None:
    """Parse JSON flash sale config stored in bot_settings('flash_sale_cfg')."""
    if not raw or not raw.strip():
        return None
    import json
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or not d.get("active"):
        return None
    try:
        pct = max(0, min(75, int(d.get("pct") or 0)))
        start_ts = int(d.get("start_ts") or 0)
        end_ts = int(d.get("end_ts") or 0)
    except (TypeError, ValueError):
        return None
    if pct <= 0 or end_ts <= start_ts:
        return None
    scope = str(d.get("scope") or "ALL").strip() or "ALL"
    title = str(d.get("title") or "Flash Sale").strip()[:48] or "Flash Sale"
    return {
        "active": True,
        "pct": pct,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "scope": scope,
        "title": title,
    }


def flash_sale_matches_scope(scope: str, product_id: int | None = None, category: str | None = None) -> bool:
    sc = (scope or "ALL").strip()
    if not sc or sc.upper() == "ALL":
        return True
    up = sc.upper()
    if up.startswith("PROD:"):
        try:
            target_pid = int(sc.split(":", 1)[1].strip().lstrip("#"))
        except ValueError:
            return False
        return product_id is not None and int(product_id) == target_pid
    if up.startswith("CAT:"):
        target_cat = sc.split(":", 1)[1].strip().lower()
        cur_cat = (category or "Global").strip().lower() or "global"
        return bool(target_cat) and cur_cat == target_cat
    return False


def active_flash_pct(
    flash_cfg: dict | None,
    product_id: int | None = None,
    category: str | None = None,
    now_ts: int | None = None,
) -> int:
    """Return active flash sale discount % for a product/category at now_ts (0 if inactive/out-of-scope)."""
    if not flash_cfg or not flash_cfg.get("active"):
        return 0
    import time as _t
    now = int(_t.time()) if now_ts is None else int(now_ts)
    if not (int(flash_cfg["start_ts"]) <= now < int(flash_cfg["end_ts"])):
        return 0
    if not flash_sale_matches_scope(str(flash_cfg.get("scope") or "ALL"), product_id, category):
        return 0
    return max(0, min(75, int(flash_cfg.get("pct") or 0)))


def format_flash_scope(scope: str | None) -> str:
    sc = (scope or "ALL").strip()
    if not sc or sc.upper() == "ALL":
        return "🌐 All Products"
    if sc.upper().startswith("PROD:"):
        return f"📦 Product #{sc.split(':', 1)[1].strip().lstrip('#')}"
    if sc.upper().startswith("CAT:"):
        return f"🌍 Category: {sc.split(':', 1)[1].strip()}"
    return sc


@dataclass(frozen=True)
class DiscountResolution:
    vip_pct: int
    bundle_pct: int
    effective_pct: int
    source: str  # "VIP" | "FLASH" | "BUNDLE" | ""
    multiplier: Decimal
    unit_usdt: Decimal
    raw_total_usdt: Decimal
    subtotal_usdt: Decimal
    flash_pct: int = 0


def resolve_qty_pricing(
    base_price_usdt: str | Decimal,
    qty: int,
    vip_pct: int = 0,
    bundle_tiers: list[tuple[int, int]] | None = None,
    flash_pct: int = 0,
) -> DiscountResolution:
    """Compute pre-coupon unit/subtotal price applying the best of VIP, Flash Sale, or Bundle discount."""
    q = max(1, int(qty))
    vip = max(0, min(80, int(vip_pct)))
    fl = max(0, min(75, int(flash_pct)))
    bnd = bundle_discount_pct(q, bundle_tiers or [])
    if vip >= fl and vip >= bnd and vip > 0:
        eff, src = vip, "VIP"
    elif fl >= bnd and fl > 0:
        eff, src = fl, "FLASH"
    elif bnd > 0:
        eff, src = bnd, "BUNDLE"
    else:
        eff, src = 0, ""

    raw_unit = Decimal(str(base_price_usdt)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    mult = (Decimal("100") - Decimal(eff)) / Decimal("100")
    unit = (
        max(Decimal("0.01"), (raw_unit * mult).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if eff > 0
        else raw_unit
    )
    raw_total = (raw_unit * Decimal(q)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    subtotal = (unit * Decimal(q)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return DiscountResolution(
        vip_pct=vip,
        bundle_pct=bnd,
        effective_pct=eff,
        source=src,
        multiplier=mult,
        unit_usdt=unit,
        raw_total_usdt=raw_total,
        subtotal_usdt=subtotal,
        flash_pct=fl,
    )


_LOYALTY_META = (
    ("🥉", "Bronze"),
    ("🥈", "Silver"),
    ("🥇", "Gold"),
    ("💎", "Platinum"),
)


def parse_loyalty_tiers(raw: str | None) -> list[tuple[Decimal, int]]:
    """Parse '15:2,50:4,100:6' -> sorted [(Decimal('15'), 2), ...]. Max cashback capped at 15%."""
    from decimal import InvalidOperation
    out: dict[Decimal, int] = {}
    for part in (raw or "").split(","):
        s = part.strip()
        if ":" not in s:
            continue
        sp_s, pct_s = s.split(":", 1)
        try:
            sp = Decimal(sp_s.strip().replace(",", ".")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            pct = int(pct_s.strip())
        except (InvalidOperation, ValueError):
            continue
        if sp.is_finite() and Decimal("1.00") <= sp <= Decimal("100000.00") and 1 <= pct <= 15:
            out[sp] = pct
    return sorted(out.items(), key=lambda x: x[0])


def format_loyalty_tiers(tiers: list[tuple[Decimal, int]]) -> str:
    parts = []
    for sp, pct in sorted(tiers, key=lambda x: x[0]):
        sp_s = str(int(sp)) if sp == sp.to_integral_value() else f"{sp:.2f}"
        parts.append(f"{sp_s}:{pct}")
    return ",".join(parts)


def resolve_loyalty_tier(spend_usdt: Decimal, tiers: list[tuple[Decimal, int]]) -> dict:
    """Resolve current Loyalty tier & progress toward next tier for a given lifetime spend."""
    spend = max(Decimal("0.00"), Decimal(str(spend_usdt)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    sorted_t = sorted(tiers, key=lambda x: x[0])
    idx = -1
    cur_pct = 0
    for i, (min_sp, pct) in enumerate(sorted_t):
        if spend >= min_sp:
            idx = i
            cur_pct = pct
        else:
            break
    if idx >= 0:
        badge, name = _LOYALTY_META[min(idx, len(_LOYALTY_META) - 1)]
    else:
        badge, name = "🌱", "Member"

    next_spend = None
    next_pct = 0
    remaining = Decimal("0.00")
    if idx + 1 < len(sorted_t):
        next_spend, next_pct = sorted_t[idx + 1]
        remaining = max(Decimal("0.00"), (next_spend - spend).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return {
        "tier_idx": idx,
        "badge": badge,
        "tier_name": name,
        "cashback_pct": cur_pct,
        "spend_usdt": spend,
        "next_spend": next_spend,
        "next_pct": next_pct,
        "remaining_usdt": remaining,
    }
