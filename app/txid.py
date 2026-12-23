"""Pure helpers to turn whatever a customer pastes (hash, BscScan link, Binance internal-transfer
number) into ONE canonical key, so the same payment always produces the same key."""
from __future__ import annotations

import re

# 0x + exactly 64 hex chars, not part of a longer hex run
_HASH_RE = re.compile(r"(?<![a-fA-F0-9])0x[a-fA-F0-9]{64}(?![a-fA-F0-9])")
_BARE_HASH_RE = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])")
_INTERNAL_RE = re.compile(r"(?:off[\s_-]*chain|internal)\s*transfer\s*[:#\-]?\s*(\d{6,20})", re.IGNORECASE)
_BARE_NUMBER_RE = re.compile(r"^\d{8,20}$")


def extract_txid(text: str | None) -> str | None:
    """Return the canonical key found in `text`, or None.

    * on-chain hash / BscScan link      -> "0x<64 lowercase hex>"
    * Binance "Internal transfer <n>"   -> "offchain:<n>"
    * a bare 8-20 digit number          -> "offchain:<n>"
    """
    if not text:
        return None
    raw = text.strip()
    if not raw or len(raw) > 500:
        return None
    m = _HASH_RE.search(raw)
    if m:
        return m.group(0).lower()
    m = _BARE_HASH_RE.search(raw)
    if m:
        return "0x" + m.group(0).lower()
    m = _INTERNAL_RE.search(raw)
    if m:
        return f"offchain:{m.group(1)}"
    if _BARE_NUMBER_RE.match(raw):
        return f"offchain:{raw}"
    return None


def normalize_binance_txid(raw: str | None) -> str:
    """Canonical key for the `txId` field Binance returns in deposit history."""
    key = extract_txid(raw)
    if key:
        return key
    return (raw or "").strip().lower()


def pay_key(order_id: str) -> str:
    """Key stored for a Binance Pay 'Order ID' that a customer pasted."""
    return "pay:" + order_id.strip()


_PAY_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{6,64}$")


_PAY_LABEL_PREFIX_RE = re.compile(r"(?i)^(?:binance\s+pay\s+)?(?:order|transaction|tx|pay)\s*(?:id|no\.?|#)?\s*[:#\-]\s*")


def extract_pay_order_id(text: str | None) -> str | None:
    if not text:
        return None
    raw = _PAY_LABEL_PREFIX_RE.sub("", text.strip()).strip()
    return raw if _PAY_ORDER_ID_RE.match(raw) else None
