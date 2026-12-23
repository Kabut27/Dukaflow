"""Declarative capability registry for DukaBot product types (Telegram, Web API, WhatsApp)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.product_types import DEFAULT_TYPE, TYPES


@dataclass(frozen=True)
class ProductTypeSpec:
    kind: str
    label: str
    aliases: tuple[str, ...]
    uses_qr_stock: bool
    uses_xui_api: bool
    uses_ssh_file: bool
    is_manual_service: bool
    allows_gift: bool
    allows_bulk_reseller: bool
    allows_auto_renew: bool
    allows_server_switch: bool
    supports_usage_check: bool
    supports_resend: bool


_SPECS: dict[str, dict[str, Any]] = {
    "ESIM": {
        "uses_qr_stock": True,
        "uses_xui_api": False,
        "uses_ssh_file": False,
        "is_manual_service": False,
        "allows_gift": True,
        "allows_bulk_reseller": True,
        "allows_auto_renew": False,
        "allows_server_switch": False,
        "supports_usage_check": False,
        "supports_resend": True,
    },
    "CODE": {
        "uses_qr_stock": True,
        "uses_xui_api": False,
        "uses_ssh_file": False,
        "is_manual_service": False,
        "allows_gift": True,
        "allows_bulk_reseller": True,
        "allows_auto_renew": False,
        "allows_server_switch": False,
        "supports_usage_check": False,
        "supports_resend": True,
    },
    "FILE": {
        "uses_qr_stock": True,
        "uses_xui_api": False,
        "uses_ssh_file": False,
        "is_manual_service": False,
        "allows_gift": True,
        "allows_bulk_reseller": True,
        "allows_auto_renew": False,
        "allows_server_switch": False,
        "supports_usage_check": False,
        "supports_resend": True,
    },
    "MANUAL": {
        "uses_qr_stock": False,
        "uses_xui_api": False,
        "uses_ssh_file": False,
        "is_manual_service": True,
        "allows_gift": False,
        "allows_bulk_reseller": False,
        "allows_auto_renew": False,
        "allows_server_switch": False,
        "supports_usage_check": False,
        "supports_resend": False,
    },
    "XUI": {
        "uses_qr_stock": False,
        "uses_xui_api": True,
        "uses_ssh_file": False,
        "is_manual_service": False,
        "allows_gift": False,
        "allows_bulk_reseller": False,
        "allows_auto_renew": True,
        "allows_server_switch": True,
        "supports_usage_check": True,
        "supports_resend": True,
    },
    "XUI_FILE": {
        "uses_qr_stock": True,
        "uses_xui_api": True,
        "uses_ssh_file": False,
        "is_manual_service": False,
        "allows_gift": True,
        "allows_bulk_reseller": True,
        "allows_auto_renew": True,
        "allows_server_switch": False,
        "supports_usage_check": True,
        "supports_resend": True,
    },
    "SSH_FILE": {
        "uses_qr_stock": True,
        "uses_xui_api": False,
        "uses_ssh_file": True,
        "is_manual_service": False,
        "allows_gift": True,
        "allows_bulk_reseller": True,
        "allows_auto_renew": False,
        "allows_server_switch": False,
        "supports_usage_check": False,
        "supports_resend": True,
    },
}


def get_product_spec(ptype: str | None) -> ProductTypeSpec:
    key = (ptype or DEFAULT_TYPE).strip().upper()
    if key not in TYPES:
        key = DEFAULT_TYPE
    meta = TYPES[key]
    cfg = _SPECS.get(key) or _SPECS[DEFAULT_TYPE]
    return ProductTypeSpec(
        kind=key,
        label=str(meta.get("label") or key),
        aliases=tuple(meta.get("aliases") or ()),
        uses_qr_stock=bool(cfg["uses_qr_stock"]),
        uses_xui_api=bool(cfg["uses_xui_api"]),
        uses_ssh_file=bool(cfg["uses_ssh_file"]),
        is_manual_service=bool(cfg["is_manual_service"]),
        allows_gift=bool(cfg["allows_gift"]),
        allows_bulk_reseller=bool(cfg["allows_bulk_reseller"]),
        allows_auto_renew=bool(cfg["allows_auto_renew"]),
        allows_server_switch=bool(cfg["allows_server_switch"]),
        supports_usage_check=bool(cfg["supports_usage_check"]),
        supports_resend=bool(cfg["supports_resend"]),
    )


def has_unlimited_virtual_stock(ptype: str | None) -> bool:
    spec = get_product_spec(ptype)
    return spec.is_manual_service or (spec.uses_xui_api and not spec.uses_qr_stock)


def can_gift_product_type(ptype: str | None) -> bool:
    return get_product_spec(ptype).allows_gift


def can_bulk_resell_product_type(ptype: str | None) -> bool:
    return get_product_spec(ptype).allows_bulk_reseller
