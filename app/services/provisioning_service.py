"""Channel-agnostic fulfillment & post-payment settlement coordinator."""
from __future__ import annotations

from typing import Any

from app.domain.capabilities import get_product_spec


class ProvisioningService:
    """Routes fulfilled orders to the right fulfillment strategy (MANUAL, XUI, STOCK)
    and triggers post-settlement hooks in a deterministic order."""

    def __init__(self, verifier: Any) -> None:
        self.verifier = verifier

    @staticmethod
    def resolve_fulfillment_route(order: dict[str, Any], product_type: str | None) -> str:
        spec = get_product_spec(product_type)
        if order.get("renew_target_order_id") and spec.allows_auto_renew:
            return "XUI_RENEW"
        if spec.is_manual_service:
            return "MANUAL"
        if spec.uses_xui_api and not spec.uses_qr_stock and int(order.get("is_gift") or 0) != 1:
            return "XUI_AUTO"
        if spec.uses_xui_api and spec.uses_qr_stock and int(order.get("is_gift") or 0) != 1:
            return "XUI_FILE"
        if spec.uses_ssh_file and int(order.get("is_gift") or 0) != 1:
            return "SSH_FILE"
        return "STANDARD_STOCK"

    async def deliver_order(
        self,
        bot: Any,
        order: dict[str, Any],
        qr_items: Any,
        lang: str,
        product_type: str | None,
    ) -> bool:
        route = self.resolve_fulfillment_route(order, product_type)
        if route == "MANUAL":
            await self.verifier._notify_buyer_manual_pending(bot, order, lang)
            return True
        if route == "XUI_RENEW":
            return await self.verifier.renew_and_deliver_xui(bot, order, lang)
        if route == "XUI_AUTO":
            return await self.verifier.provision_and_deliver_xui(bot, order, lang)
        if route == "XUI_FILE":
            items = qr_items if isinstance(qr_items, list) else ([qr_items] if qr_items else [])
            return await self.verifier.provision_and_deliver_xui_file(bot, order, items, lang)
        if route == "SSH_FILE":
            items = qr_items if isinstance(qr_items, list) else ([qr_items] if qr_items else [])
            return await self.verifier.deliver_ssh_file(bot, order, items, lang)
        return await self.verifier.deliver_and_mark(bot, order, qr_items)

    async def run_post_settlement_rewards(self, bot: Any, order: dict[str, Any]) -> None:
        await self.verifier._reward_referrer(bot, order)
        await self.verifier._reward_loyalty(bot, order)
        await self.verifier._credit_vendor(bot, order)
