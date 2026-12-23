"""Channel-agnostic application services (used by Telegram, Web API, and WhatsApp)."""
from __future__ import annotations

from app.services.catalog_service import CatalogService, PriceQuote
from app.services.channel_adapters import (
    BaseChannelAdapter,
    ChannelEnvelope,
    TelegramChannelAdapter,
    WebApiChannelAdapter,
    WhatsAppChannelAdapter,
)
from app.services.checkout_service import CheckoutService
from app.services.gateway_service import StorefrontGatewayService
from app.services.ops_service import OpsService
from app.services.provisioning_service import ProvisioningService
from app.services.webhook_security_service import (
    extract_webhook_secret,
    legacy_query_secret_allowed,
    summarize_webhook_auth_decision,
    verify_webhook_secret,
)

__all__ = [
    "BaseChannelAdapter",
    "CatalogService",
    "ChannelEnvelope",
    "CheckoutService",
    "OpsService",
    "PriceQuote",
    "ProvisioningService",
    "StorefrontGatewayService",
    "TelegramChannelAdapter",
    "WebApiChannelAdapter",
    "WhatsAppChannelAdapter",
    "extract_webhook_secret",
    "legacy_query_secret_allowed",
    "summarize_webhook_auth_decision",
    "verify_webhook_secret",
]
