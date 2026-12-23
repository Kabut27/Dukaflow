"""Channel-agnostic order checkout, wallet purchase, and renewal orchestration."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.config import Settings
from app.database import Database
from app.domain.money import to_units
from app.selcom import SELCOM, TZS_METHODS
from app.services.catalog_service import CatalogService


class CheckoutService:
    def __init__(self, db: Database, settings: Settings, catalog: CatalogService | None = None) -> None:
        self.db = db
        self.settings = settings
        self.catalog = catalog or CatalogService(db, settings)

    def enabled_methods_for_product(self, product: dict[str, Any]) -> list[str]:
        methods = list(self.settings.enabled_payment_methods())
        if product.get("local_price_only"):
            return [m for m in ("DALIPAY", SELCOM) if m in methods][:1]
        return methods

    async def create_payment_order(
        self,
        *,
        user_id: int,
        chat_id: int,
        product_id: int,
        method: str,
        lang: str = "en",
        payer_id: str | None = None,
        coupon_code: str | None = None,
        quantity: int = 1,
        is_gift: bool = False,
        renew_target_order_id: int | None = None,
    ) -> dict[str, Any]:
        product = await self.db.get_product(int(product_id))
        if not product or not product.get("is_active"):
            return {"ok": False, "error": "out_of_stock"}
        allowed_methods = self.enabled_methods_for_product(product)
        if method not in allowed_methods:
            return {"ok": False, "error": "method_unavailable"}

        geo_ok, geo_reason, geo_rule = await self.catalog.check_country_access(int(user_id), product)
        if not geo_ok:
            return {
                "ok": False,
                "error": geo_reason,
                "country_rule": geo_rule,
                "product": product,
            }

        exp_min = (
            self.settings.selcom_order_expire_minutes
            if method in TZS_METHODS
            else self.settings.order_expire_minutes
        )
        order = await self.db.create_order(
            user_id=int(user_id),
            chat_id=int(chat_id),
            product_id=int(product_id),
            payment_method=method,
            expire_minutes=exp_min,
            lang=lang,
            grace_minutes=self.settings.late_payment_grace_minutes,
            payer_binance_id=payer_id,
            max_unpaid=self.settings.max_unpaid_orders,
            unpaid_window_minutes=self.settings.unpaid_window_minutes,
            default_tzs_rate=self.settings.usdt_to_tzs_rate,
            max_awaiting=self.settings.max_awaiting_approval,
            coupon_code=coupon_code,
            quantity=max(1, min(10, int(quantity))),
            is_gift=bool(is_gift),
            renew_target_order_id=renew_target_order_id,
        )
        if not order:
            return {"ok": False, "error": "out_of_stock"}
        return {"ok": True, "order": order, "product": product}

    async def prepare_wallet_confirmation(
        self,
        *,
        user_id: int,
        product_id: int,
        qty: int = 1,
        coupon_code: str | None = None,
        is_gift: bool = False,
    ) -> dict[str, Any]:
        product = await self.db.get_product(int(product_id))
        if not product or not product.get("is_active") or int(product.get("stock_count") or 0) <= 0:
            return {"ok": False, "error": "out_of_stock"}
        if product.get("local_price_only"):
            return {"ok": False, "error": "local_price_only"}

        geo_ok, geo_reason, geo_rule = await self.catalog.check_country_access(int(user_id), product)
        if not geo_ok:
            return {"ok": False, "error": geo_reason, "country_rule": geo_rule, "product": product}

        quote = await self.catalog.quote_product(
            product,
            qty=qty,
            user_id=int(user_id),
            coupon_code=coupon_code,
        )
        if coupon_code and not quote.coupon_code:
            return {"ok": False, "error": "coupon_invalid"}

        can_pay, bal_usdt = await self.catalog.wallet_affordability(int(user_id), quote.final_units)
        if not can_pay:
            short = max(quote.final_usdt - bal_usdt, Decimal("0.01"))
            return {
                "ok": False,
                "error": "insufficient_balance",
                "balance_usdt": bal_usdt,
                "needed_usdt": quote.final_usdt,
                "short_usdt": short,
            }

        gift_active = bool(is_gift and quote.spec.allows_gift)
        return {
            "ok": True,
            "product": product,
            "quote": quote,
            "balance_usdt": bal_usdt,
            "expected_units": to_units(quote.final_usdt),
            "is_gift": gift_active,
        }

    async def execute_wallet_purchase(
        self,
        *,
        user_id: int,
        chat_id: int,
        product_id: int,
        lang: str = "en",
        coupon_code: str | None = None,
        quantity: int = 1,
        expected_units: int | None = None,
        is_gift: bool = False,
        renew_target_order_id: int | None = None,
    ) -> dict[str, Any]:
        return await self.db.purchase_with_wallet_atomic(
            user_id=int(user_id),
            chat_id=int(chat_id),
            product_id=int(product_id),
            lang=lang,
            coupon_code=coupon_code,
            quantity=max(1, min(10, int(quantity))),
            expected_units=expected_units,
            is_gift=bool(is_gift),
            renew_target_order_id=renew_target_order_id,
        )
