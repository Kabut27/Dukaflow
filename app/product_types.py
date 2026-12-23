"""Product types: lets the bot sell things other than eSIMs.

Every product has a `product_type` (default 'ESIM', so existing products and behaviour do not change).
To add a new kind of product later, add one entry to TYPES and, if it needs a special delivery message,
one sender function. Stock rows are reused as they are: TEXT items (one code / account per line) and
PHOTO items (image + optional caption), so no table rebuild is needed.
"""
from __future__ import annotations

import html
import re
from typing import Any

DEFAULT_TYPE = "ESIM"

TYPES: dict[str, dict[str, Any]] = {
    "ESIM": {"label": "eSIM", "aliases": ("esim", "sim")},
    "CODE": {"label": "Digital code / account", "aliases": ("code", "key", "account", "giftcard", "voucher", "digital")},
    "FILE": {"label": "Digital file / config", "aliases": ("file", "doc", "document", "config", "non-esim", "nonesim", "pdf", "zip")},
    "MANUAL": {"label": "Manual / service delivery", "aliases": ("manual", "service", "custom", "hand")},
    "XUI": {"label": "3x-ui VPN / Proxy auto-provision", "aliases": ("xui", "vpn", "proxy", "vless", "vmess", "trojan")},
    "XUI_FILE": {"label": "3x-ui NPV File (.npvt/.npv4/.npvs)", "aliases": ("xui_file", "xuifile", "v2ray_file", "locked_file")},
    "SSH_FILE": {"label": "SSH WS NPV File (.npvt/.npv4/.npvs)", "aliases": ("ssh_file", "sshfile", "ssh", "ssh_ws", "npvs")},

}


def is_manual_delivery(ptype: str | None) -> bool:
    return (ptype or DEFAULT_TYPE).strip().upper() == "MANUAL"


def is_xui_product(ptype: str | None) -> bool:
    return (ptype or DEFAULT_TYPE).upper() == "XUI"


def is_xui_file_product(ptype: str | None) -> bool:
    return (ptype or DEFAULT_TYPE).upper() == "XUI_FILE"


def is_ssh_file_product(ptype: str | None) -> bool:
    return (ptype or DEFAULT_TYPE).upper() == "SSH_FILE"


NPV_ALLOWED_EXTS = (".npvt", ".npv4", ".npvs")


def is_valid_npv_filename(filename: str | None) -> bool:
    low = str(filename or "").strip().lower()
    return any(low.endswith(ext) for ext in NPV_ALLOWED_EXTS)


_SSH_USER_RE = re.compile(
    r"(?:^|[_-])ssh[_-]([a-zA-Z0-9][a-zA-Z0-9_.-]{1,30})(?=\.(?:npvt|npv4|npvs)$)",
    re.IGNORECASE,
)


def extract_ssh_user_from_filename(filename: str | None) -> str | None:
    """Extract SSH username from filename like Global_eSIM_ssh_john01.npvs, or fallback stem."""
    fn = str(filename or "").strip()
    if not fn:
        return None
    m = _SSH_USER_RE.search(fn)
    if m:
        u = m.group(1).strip("._-")
        if len(u) >= 2:
            return u
    stem = fn.rsplit(".", 1)[0].strip()
    return stem[:48] if stem else None


_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def extract_uuid_from_filename(filename: str | None) -> str | None:
    """Extract standard 36-char UUID from a filename like Global_eSIM_910ba1e5-....npvt."""
    m = _UUID_RE.search(str(filename or ""))
    return m.group(0).lower() if m else None


def generate_global_esim_uuid() -> str:
    """Generate a valid RFC 4122 v4 UUID branded with hex prefix 910ba1e5 (Global eS)."""
    import secrets
    p2 = secrets.token_hex(2)
    p3 = "4" + secrets.token_hex(2)[1:]
    p4 = secrets.choice("89ab") + secrets.token_hex(2)[1:]
    p5 = secrets.token_hex(6)
    return f"910ba1e5-{p2}-{p3}-{p4}-{p5}"


def fmt_gb_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "Unlimited"
    return f"{max(0.0, float(num_bytes) / float(1024 ** 3)):.2f} GB"


def parse_type(raw: str | None) -> str | None:
    """Strict parser for admin input: empty -> ESIM, known alias -> key, unrecognized typo -> None."""
    s = (raw or "").strip().lower()
    if not s:
        return DEFAULT_TYPE
    for key, meta in TYPES.items():
        if s == key.lower() or s in meta["aliases"]:
            return key
    return None


def normalize_type(raw: str | None) -> str:
    """Permissive normalizer for DB defaults: unknown or empty -> ESIM."""
    return parse_type(raw) or DEFAULT_TYPE


def is_esim(ptype: str | None) -> bool:
    return (ptype or DEFAULT_TYPE).strip().upper() == "ESIM"


def _esc_capped(raw: Any, max_escaped_len: int) -> str:
    """HTML-escape safely without ever slicing through an entity (&amp; / &lt;) or tag."""
    s = str(raw if raw is not None else "")
    escaped = html.escape(s)
    if len(escaped) <= max_escaped_len:
        return escaped
    # Shrink raw string until its escaped form fits cleanly
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(html.escape(s[:mid])) <= max(0, max_escaped_len - 1):
            lo = mid
        else:
            hi = mid - 1
    return html.escape(s[:lo]) + "…"


_TXT = {
    "en": {
        "title": "🎉 <b>Payment Confirmed! Here is Your Order</b>",
        "order": "🧾 <b>Order:</b>",
        "item": "📦 <b>Product:</b>",
        "paid": "💰 <b>Paid:</b>",
        "code": "🔑 <b>Your item:</b>",
        "act": "🧩 <b>Extra / Activation Code:</b>",
        "note": "📝 <b>Note:</b>",
        "keep": "Keep this message safe.",
    },
    "sw": {
        "title": "🎉 <b>Malipo Yamethibitishwa! Hii Hapa Oda Yako</b>",
        "order": "🧾 <b>Oda:</b>",
        "item": "📦 <b>Bidhaa:</b>",
        "paid": "💰 <b>Umelipa:</b>",
        "code": "🔑 <b>Bidhaa yako:</b>",
        "act": "🧩 <b>Kodi ya Ziada / Activation:</b>",
        "note": "📝 <b>Maelezo:</b>",
        "keep": "Hifadhi ujumbe huu vizuri.",
    },
}


async def send_generic_delivery(
    bot,
    chat_id: int,
    order: dict[str, Any],
    item: dict[str, Any],
    lang: str,
    part_label: str = "",
    delivery_note: str = "",
) -> str | None:
    """Deliver a non-eSIM item with guaranteed valid HTML and safe 1024-char photo caption split."""
    from telegram import LinkPreviewOptions
    from telegram.constants import ParseMode

    x = _TXT["sw" if lang == "sw" else "en"]
    if order.get("currency") == "TZS" or order.get("payment_method") in ("SELCOM_LIPA", "DALIPAY"):
        try:
            paid = f"{int(order.get('expected_amount_tzs') or 0):,} TZS"
        except (TypeError, ValueError):
            paid = f"{_esc_capped(order.get('expected_amount_tzs'), 32)} TZS"
    else:
        paid = f"{_esc_capped(order.get('expected_amount'), 32)} USDT"

    head = f"📦 <b>{_esc_capped(part_label, 32)}</b>\n\n" if part_label else ""
    short_receipt = (
        f"{head}{x['title']}\n\n"
        f"<blockquote>{x['order']} #{_esc_capped(order['order_code'], 40)}\n"
        f"{x['item']} {_esc_capped(order['product_name_snapshot'], 180)}\n"
        + (f"{x['paid']} {paid}\n" if order.get("payment_method") != "REDEEM" else "")
        + "</blockquote>"
    )

    extra_parts: list[str] = []
    is_doc = bool(item.get("doc_file_id"))
    is_photo = item.get("item_type") == "PHOTO" and bool(item.get("photo_file_id"))
    if item.get("item_type") == "TEXT" and item.get("qr_text"):
        extra_parts.append(f"{x['code']}\n<code>{_esc_capped(item['qr_text'], 2800)}</code>")
    elif (item.get("caption") or "").strip():
        extra_parts.append(f"{x['note']} {_esc_capped(item['caption'].strip(), 2000)}")

    act = (item.get("activation_code") or "").strip()
    if act:
        extra_parts.append(f"{x['act']}\n<code>{_esc_capped(act, 500)}</code>")

    # item["admin_note"] is admin-only and is never sent to customers
    note_clean = (delivery_note or "").strip()
    tail = f"📝 <i>{_esc_capped(note_clean, 400)}</i>" if note_clean else f"<i>{x['keep']}</i>"
    full_body = short_receipt + ("\n\n" + "\n\n".join(extra_parts) if extra_parts else "") + f"\n\n{tail}"

    if is_doc:
        if len(full_body) <= 1024:
            sent = await bot.send_document(
                chat_id=chat_id,
                document=item["doc_file_id"],
                caption=full_body,
                parse_mode=ParseMode.HTML,
            )
        else:
            sent = await bot.send_document(
                chat_id=chat_id,
                document=item["doc_file_id"],
                caption=short_receipt,
                parse_mode=ParseMode.HTML,
            )
            followup = ("\n\n".join(extra_parts) + f"\n\n{tail}") if extra_parts else tail
            await bot.send_message(
                chat_id=chat_id,
                text=followup,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        doc_obj = getattr(sent, "document", None)
        return doc_obj.file_unique_id if doc_obj else None
    if is_photo:
        if len(full_body) <= 1024:
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=item["photo_file_id"],
                caption=full_body,
                parse_mode=ParseMode.HTML,
            )
        else:
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=item["photo_file_id"],
                caption=short_receipt,
                parse_mode=ParseMode.HTML,
            )
            followup = ("\n\n".join(extra_parts) + f"\n\n{tail}") if extra_parts else tail
            await bot.send_message(
                chat_id=chat_id,
                text=followup,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        photos = getattr(sent, "photo", None)
        return photos[-1].file_unique_id if photos else None

    if len(full_body) <= 4096:
        await bot.send_message(
            chat_id=chat_id,
            text=full_body,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=short_receipt,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        followup = ("\n\n".join(extra_parts) + f"\n\n{tail}") if extra_parts else tail
        if len(followup) <= 4096:
            await bot.send_message(
                chat_id=chat_id,
                text=followup,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        else:
            for _seg in [*extra_parts, tail]:
                if _seg:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=_seg,
                        parse_mode=ParseMode.HTML,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
    return None
