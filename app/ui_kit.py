"""Clean UI formatting and service-capability helpers for DukaBot.

Keeps presentation and service capability metadata aligned with
`app.product_types.TYPES` while remaining isolated from payment,
database, and delivery execution logic.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.product_types import TYPES


@dataclass(frozen=True)
class ServiceCapability:
    kind: str
    label: str
    supports_usage: bool = False
    supports_renew: bool = False
    supports_switch: bool = False
    supports_resend: bool = False


_BASE_CAPABILITIES: dict[str, tuple[bool, bool, bool, bool]] = {
    "XUI": (True, True, True, True),
    "XUI_FILE": (True, True, False, True),
    "SSH_FILE": (False, False, False, True),
    "ESIM": (False, False, False, True),
    "CODE": (False, False, False, True),
    "FILE": (False, False, False, True),
    "MANUAL": (False, False, False, False),
}


def get_service_capability(kind: str | None) -> ServiceCapability:
    key = (kind or "").strip().upper()
    meta = TYPES.get(key, {})
    label = str(meta.get("label") or key or "UNKNOWN")
    usage, renew, switch, resend = _BASE_CAPABILITIES.get(key, (False, False, False, True))
    return ServiceCapability(
        kind=key or "UNKNOWN",
        label=label,
        supports_usage=usage,
        supports_renew=renew,
        supports_switch=switch,
        supports_resend=resend,
    )


def classify_order_bucket(order: dict[str, Any]) -> str:
    """Classify an order into a clear UI bucket without altering business rules."""
    if order.get("refunded_at"):
        return "ignored"
    status = str(order.get("status") or "").upper()
    if status == "PAID_NO_STOCK":
        return "waiting_stock"
    if status != "PAID":
        return "ignored"
    if str(order.get("xui_client_email") or "").strip():
        return "xui_active"
    if str(order.get("fulfillment_mode") or "").upper() == "MANUAL":
        if int(order.get("escrow_released") or 0) == 0:
            return "manual_active"
    return "other_paid"


def format_section_card(title: str, lines: list[str], footer: str | None = None) -> str:
    body = "\n".join(line for line in lines if line and line.strip())
    parts = [f"<b>{title}</b>"]
    if body:
        parts.append(f"<blockquote>{body}</blockquote>")
    if footer and footer.strip():
        parts.append(footer.strip())
    return "\n\n".join(parts)


def format_supported_product_types() -> list[dict[str, object]]:
    """Return structured capability metadata for all registered product types."""
    items: list[dict[str, object]] = []
    for ptype in TYPES:
        cap = get_service_capability(ptype)
        items.append(
            {
                "type": cap.kind,
                "label": cap.label,
                "usage": cap.supports_usage,
                "renew": cap.supports_renew,
                "switch": cap.supports_switch,
                "resend": cap.supports_resend,
            }
        )
    return items


def summarize_order_counts(orders: list[dict[str, Any]] | None) -> dict[str, int]:
    """Return clean order status counters without mutating input orders."""
    rows = orders or []
    paid_count = 0
    pending_count = 0
    for row in rows:
        status = str(row.get("status") or "").upper()
        if status == "PAID" and not row.get("refunded_at"):
            paid_count += 1
        elif status in ("PENDING", "PAID_NO_STOCK", "AWAITING_APPROVAL"):
            pending_count += 1
    return {
        "total": len(rows),
        "paid": paid_count,
        "pending": pending_count,
    }


def format_order_button_label(
    icon: str,
    order_code: str,
    product_name: str,
    amount_text: str,
    max_len: int = 60,
) -> str:
    """Format a compact, consistent inline button label for an order."""
    if max_len <= 0:
        return ""
    prefix = f"{icon} #{order_code} • "
    suffix = f" ({amount_text})"
    raw = f"{prefix}{product_name}{suffix}"
    if len(raw) <= max_len:
        return raw
    avail = max_len - len(prefix) - len(suffix)
    if avail >= 4:
        return f"{prefix}{product_name[:avail - 1]}…{suffix}"
    return raw[:max_len]


def format_orders_header(
    base_title: str,
    orders: list[dict[str, Any]] | None,
    lang: str = "en",
) -> str:
    """Append a compact paid/pending order summary line to the orders header."""
    counts = summarize_order_counts(orders)
    if lang == "sw":
        summary = f"✅ Zilizolipwa: {counts['paid']} · ⏳ Zinazosubiri: {counts['pending']}"
    else:
        summary = f"✅ Paid: {counts['paid']} · ⏳ Pending: {counts['pending']}"
    return f"{base_title}\n\n{summary}"


def format_product_types_line(sep: str = ", ") -> str:
    """Return a clean joined list of supported product type keys."""
    return sep.join(str(row["type"]) for row in format_supported_product_types())


def make_progress_bar(used: int | float, total: int | float, width: int = 10) -> str:
    """Render a compact Unicode usage progress bar, e.g. '▓▓▓▓▓▓░░░░ 60%'."""
    w = max(5, min(20, int(width)))
    try:
        u = max(0.0, float(used or 0))
        t = float(total or 0)
    except (TypeError, ValueError):
        return "░" * w + " 0%"
    if t <= 0:
        return "♾️"
    pct = max(0.0, min(100.0, (u / t) * 100.0))
    filled = int(round((pct / 100.0) * w))
    filled = max(0, min(w, filled))
    return ("▓" * filled) + ("░" * (w - filled)) + f" {int(round(pct))}%"


def wrap_expandable_quote(html_body: str, threshold: int = 240) -> str:
    """Wrap long HTML blocks in Telegram <blockquote expandable> for a cleaner mobile layout."""
    body = html_body or ""
    if len(body) >= int(threshold):
        return f"<blockquote expandable>{body}</blockquote>"
    return f"<blockquote>{body}</blockquote>"
