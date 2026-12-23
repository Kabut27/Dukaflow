"""Unified channel-agnostic storefront gateway for Telegram, Web API, and WhatsApp."""
from __future__ import annotations

from typing import Any

from app.config import Settings
from app.database import Database
from app.domain.capabilities import get_product_spec
from app.domain.money import format_usdt, from_units_floor
from app.services.catalog_service import CatalogService
from app.services.checkout_service import CheckoutService


class StorefrontGatewayService:
    """Provides clean JSON-serializable catalog, quote, wallet, and order operations
    so any channel adapter (Telegram, Web REST API, WhatsApp) shares identical rules."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.catalog = CatalogService(db, settings)
        self.checkout = CheckoutService(db, settings, self.catalog)

    async def get_catalog_snapshot(self, category: str | None = None) -> list[dict[str, Any]]:
        products = await self.catalog.list_products(include_inactive=False, category=category)
        out: list[dict[str, Any]] = []
        for p in products:
            ptype = str(p.get("product_type") or "ESIM").upper()
            spec = get_product_spec(ptype)
            out.append(
                {
                    "id": int(p["id"]),
                    "name_en": str(p.get("name_en") or ""),
                    "name_sw": str(p.get("name_sw") or ""),
                    "category": str(p.get("category") or "Global"),
                    "product_type": ptype,
                    "price_usdt": format_usdt(p.get("price_usdt") or "0.00"),
                    "local_price_only": bool(p.get("local_price_only")),
                    "effective_tzs": p.get("effective_tzs"),
                    "stock_count": int(p.get("stock_count") or 0),
                    "capabilities": {
                        "allows_gift": spec.allows_gift,
                        "allows_bulk_reseller": spec.allows_bulk_reseller,
                        "allows_auto_renew": spec.allows_auto_renew,
                        "allows_server_switch": spec.allows_server_switch,
                        "supports_usage_check": spec.supports_usage_check,
                        "supports_resend": spec.supports_resend,
                    },
                }
            )
        return out

    async def get_user_wallet_summary(self, user_id: int) -> dict[str, Any]:
        bal_units = await self.db.get_wallet_balance_units(int(user_id))
        bal_usdt = from_units_floor(bal_units)
        txs = await self.db.get_wallet_transactions(int(user_id), limit=10)
        return {
            "user_id": int(user_id),
            "balance_units": int(bal_units),
            "balance_usdt": f"{bal_usdt:.2f}",
            "recent_transactions": [
                {
                    "id": int(tx["id"]),
                    "amount_usdt": f"{tx['amount_usdt']:.2f}",
                    "tx_type": str(tx.get("tx_type") or ""),
                    "reference": str(tx.get("reference") or ""),
                    "created_at": int(tx.get("created_at") or 0),
                }
                for tx in txs
            ],
        }

    async def quote_checkout(
        self,
        *,
        user_id: int,
        product_id: int,
        qty: int = 1,
        coupon_code: str | None = None,
    ) -> dict[str, Any]:
        prod = await self.catalog.get_product(int(product_id))
        if not prod or not prod.get("is_active"):
            return {"ok": False, "error": "not_found"}
        geo_ok, geo_reason, geo_rule = await self.catalog.check_country_access(int(user_id), prod)
        if not geo_ok:
            return {"ok": False, "error": geo_reason, "country_rule": geo_rule}
        q = await self.catalog.quote_product(prod, qty=qty, user_id=int(user_id), coupon_code=coupon_code)
        can_pay, bal_usdt = await self.catalog.wallet_affordability(int(user_id), q.final_units)
        return {
            "ok": True,
            "product_id": q.product_id,
            "qty": q.qty,
            "base_price_usdt": f"{q.base_price_usdt:.2f}",
            "discount_pct": q.discount.effective_pct,
            "discount_source": q.discount.source,
            "coupon_code": q.coupon_code,
            "coupon_discount_usdt": f"{q.coupon_discount_usdt:.2f}",
            "final_usdt": f"{q.final_usdt:.2f}",
            "final_units": q.final_units,
            "tzs_amount": q.tzs_amount,
            "tzs_rate": q.tzs_rate,
            "is_fixed_tzs": q.is_fixed_tzs,
            "is_local_only": q.is_local_only,
            "wallet_balance_usdt": f"{bal_usdt:.2f}",
            "wallet_can_pay": can_pay,
            "allowed_payment_methods": self.checkout.enabled_methods_for_product(prod),
        }
