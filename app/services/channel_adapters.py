"""Channel adapter contracts & payloads for Telegram, Web Storefront REST API, and WhatsApp."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.config import Settings
from app.database import Database
from app.services.gateway_service import StorefrontGatewayService


@dataclass(frozen=True)
class ChannelEnvelope:
    channel: str          # "telegram" | "web" | "whatsapp"
    external_user_id: str
    lang: str = "en"
    payload: dict[str, Any] | None = None


class BaseChannelAdapter:
    channel_name: str = "base"

    def __init__(self, db: Database, settings: Settings, gateway: StorefrontGatewayService | None = None) -> None:
        self.db = db
        self.settings = settings
        self.gateway = gateway or StorefrontGatewayService(db, settings)

    async def catalog(self, category: str | None = None) -> list[dict[str, Any]]:
        return await self.gateway.get_catalog_snapshot(category=category)

    async def quote(self, *, user_id: int, product_id: int, qty: int = 1, coupon_code: str | None = None) -> dict[str, Any]:
        return await self.gateway.quote_checkout(
            user_id=int(user_id),
            product_id=int(product_id),
            qty=int(qty),
            coupon_code=coupon_code,
        )

    async def wallet_summary(self, user_id: int) -> dict[str, Any]:
        return await self.gateway.get_user_wallet_summary(int(user_id))


class TelegramChannelAdapter(BaseChannelAdapter):
    channel_name = "telegram"


class WebApiChannelAdapter(BaseChannelAdapter):
    channel_name = "web"

    async def build_storefront_payload(self, category: str | None = None) -> dict[str, Any]:
        items = await self.catalog(category=category)
        return {
            "channel": self.channel_name,
            "store_name": self.settings.store_name,
            "payment_methods": list(self.settings.enabled_payment_methods()),
            "products": items,
        }


class WhatsAppChannelAdapter(BaseChannelAdapter):
    channel_name = "whatsapp"

    async def build_menu_payload(self, *, user_id: int, lang: str = "en") -> dict[str, Any]:
        lg = "sw" if lang == "sw" else "en"
        items = await self.catalog()
        wal = await self.wallet_summary(int(user_id))
        return {
            "channel": self.channel_name,
            "lang": lg,
            "store_name": self.settings.store_name,
            "wallet_balance_usdt": wal["balance_usdt"],
            "products_count": len(items),
            "products": items[:15],
        }
