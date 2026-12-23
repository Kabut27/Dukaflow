"""Channel-agnostic catalog, pricing, country-lock, and capability evaluation service."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.config import Settings
from app.country_lock import parse_country_lock, phone_matches_prefixes
from app.database import Database
from app.domain.capabilities import ProductTypeSpec, get_product_spec
from app.domain.money import format_usdt, from_units_floor, to_units
from app.pricing import DiscountResolution, resolve_qty_pricing
from app.selcom import SELCOM, TZS_METHODS, compute_tzs_amount


@dataclass(frozen=True)
class PriceQuote:
    product_id: int
    ptype: str
    spec: ProductTypeSpec
    qty: int
    base_price_usdt: Decimal
    discount: DiscountResolution
    coupon_code: str | None
    coupon_discount_usdt: Decimal
    final_usdt: Decimal
    final_units: int
    tzs_amount: int | None
    tzs_rate: int
    is_fixed_tzs: bool
    is_local_only: bool


class CatalogService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    async def get_product(self, product_id: int) -> dict[str, Any] | None:
        return await self.db.get_product(int(product_id))

    async def list_products(self, include_inactive: bool = False, category: str | None = None) -> list[dict[str, Any]]:
        return await self.db.list_products(include_inactive=include_inactive, category=category)

    async def check_country_access(self, user_id: int, product: dict[str, Any]) -> tuple[bool, str, str]:
        """Return (allowed, reason, rule_str) where reason is 'ok' | 'phone_required' | 'country_blocked'."""
        rule = str(product.get("allowed_country_prefixes") or "").strip()
        mode, prefs = parse_country_lock(rule)
        if mode == "global" or not prefs:
            return True, "ok", rule
        vphone = await self.db.get_user_verified_phone(int(user_id))
        if not vphone:
            return False, "phone_required", rule
        if phone_matches_prefixes(vphone, rule):
            return True, "ok", rule
        return False, "country_blocked", rule

    async def quote_product(
        self,
        product: dict[str, Any],
        *,
        qty: int = 1,
        user_id: int | None = None,
        coupon_code: str | None = None,
    ) -> PriceQuote:
        pid = int(product["id"])
        ptype = str(product.get("product_type") or "ESIM").upper()
        spec = get_product_spec(ptype)
        stock = int(product.get("stock_count") or 0)
        q = max(1, min(int(qty), max(1, stock), 10))
        is_vendor = product.get("vendor_id") is not None
        vip_pct = 0 if is_vendor or user_id is None else await self.db.get_user_reseller_discount(int(user_id))
        fl_pct = 0 if is_vendor else await self.db.get_active_flash_pct(pid, product.get("category"))
        b_tiers = [] if is_vendor else await self.db.get_bundle_tiers()
        disc = resolve_qty_pricing(
            product["price_usdt"],
            q,
            vip_pct=vip_pct,
            bundle_tiers=b_tiers,
            flash_pct=fl_pct,
        )
        final_usdt = disc.subtotal_usdt
        cp_disc = Decimal("0.00")
        applied_code: str | None = None
        cp_info = None
        if coupon_code:
            cp_info, status = await self.db.validate_coupon(
                coupon_code,
                disc.subtotal_usdt,
                user_id=user_id,
                product_vendor_id=product.get("vendor_id"),
            )
            if status == "ok" and cp_info:
                final_usdt = Decimal(str(cp_info["final_price_usdt"]))
                cp_disc = Decimal(str(cp_info["discount_usdt"]))
                applied_code = str(cp_info["code"])

        is_local_only = bool(product.get("local_price_only"))
        has_selcom = any(m in self.settings.enabled_payment_methods() for m in TZS_METHODS)
        rate = (
            await self.db.get_tzs_rate(self.settings.usdt_to_tzs_rate)
            if (has_selcom or is_local_only)
            else self.settings.usdt_to_tzs_rate
        )
        fixed = (
            await self.db.get_product_tzs_price(pid)
            if (has_selcom or is_local_only)
            else None
        )
        tzs_val: int | None = None
        if has_selcom or is_local_only:
            if fixed:
                raw_tzs = Decimal(int(fixed)) * Decimal(q)
                if disc.effective_pct > 0:
                    raw_tzs = raw_tzs * disc.multiplier
                if applied_code and cp_info:
                    if cp_info["discount_type"] == "PERCENT":
                        raw_tzs = raw_tzs * (Decimal("100") - Decimal(str(cp_info["value"]))) / Decimal("100")
                    else:
                        raw_tzs = raw_tzs - (cp_disc * Decimal(int(rate)))
                tzs_val = compute_tzs_amount(max(Decimal("100"), raw_tzs), 1, None)
            else:
                tzs_val = compute_tzs_amount(final_usdt, rate, None)

        return PriceQuote(
            product_id=pid,
            ptype=ptype,
            spec=spec,
            qty=q,
            base_price_usdt=Decimal(format_usdt(product["price_usdt"])),
            discount=disc,
            coupon_code=applied_code,
            coupon_discount_usdt=cp_disc,
            final_usdt=final_usdt,
            final_units=to_units(final_usdt),
            tzs_amount=tzs_val,
            tzs_rate=int(rate),
            is_fixed_tzs=bool(fixed),
            is_local_only=is_local_only,
        )

    async def wallet_affordability(self, user_id: int, needed_units: int) -> tuple[bool, Decimal]:
        bal_units = await self.db.get_wallet_balance_units(int(user_id))
        return (bal_units >= int(needed_units)), from_units_floor(bal_units)
