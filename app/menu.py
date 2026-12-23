"""Bottom keyboard labels and helpers for customers and admins."""
from __future__ import annotations

import re

from telegram import KeyboardButton, ReplyKeyboardMarkup

try:
    from telegram import WebAppInfo as _WebAppInfo
except ImportError:  # pragma: no cover
    _WebAppInfo = None

_RUNTIME_WEBAPP_URL: str = ""


def set_runtime_webapp_url(url: str | None) -> None:
    """Remember the HTTPS Mini App URL so every reply_menu_kb call keeps the Mini App button."""
    global _RUNTIME_WEBAPP_URL
    clean = str(url or "").strip()
    _RUNTIME_WEBAPP_URL = clean if clean.startswith("https://") else ""


def get_runtime_webapp_url() -> str:
    return _RUNTIME_WEBAPP_URL

LABELS: dict[str, dict[str, str]] = {
    "miniapp": {"sw": "🛍️ Mini App (Store)", "en": "🛍️ Mini App Store"},
    "shop": {"sw": "🛒 Nunua", "en": "🛒 Buy"},
    "services": {"sw": "📡 Huduma Hai", "en": "📡 Active"},
    "redeem": {"sw": "🎟️ Redeem", "en": "🎟️ Redeem"},
    "orders": {"sw": "📦 Oda Zangu", "en": "📦 My Orders"},
    "info": {"sw": "👤 Akaunti", "en": "👤 Account"},
    "help": {"sw": "💬 Msaada", "en": "💬 Support"},
    "lang": {"sw": "🌐 Lugha / Language", "en": "🌐 Lugha / Language"},
    "admin": {"sw": "⚙️ Admin Panel", "en": "⚙️ Admin Panel"},
    "find": {"sw": "🔍 Tafuta eSIM", "en": "🔍 Find eSIM"},
}
PLACEHOLDER = {"sw": "Chagua huduma hapa chini 👇", "en": "Choose an option below 👇"}

LABEL_TO_ACTION: dict[str, str] = {
    label: action for action, per_lang in LABELS.items() for label in per_lang.values()
}
LABEL_TO_ACTION.update({
    "🛒 Nunua Sasa": "shop",
    "🛒 Buy Now": "shop",
    "🛒 Nunua eSIM": "shop",
    "🛒 Buy eSIM": "shop",
    "🎟️ Redeem Code": "redeem",
    "🎟️ Tumia Redeem Code": "redeem",
    "👤 Akaunti Yangu": "info",
    "👤 My Info": "info",
})
MENU_REGEX = "^(" + "|".join(re.escape(label) for label in LABEL_TO_ACTION) + ")$"

LOCKED_TEXT = {
    "sw": "🔒 <b>Duka limefungwa kwa muda.</b>\nTafadhali rudi baadaye. Oda ulizokwisha lipia hazijaathirika.",
    "en": "🔒 <b>The store is temporarily locked.</b>\nPlease come back later. Orders you already paid for are not affected.",
}


def reply_menu_kb(lang: str, is_admin: bool = False, webapp_url: str | None = None) -> ReplyKeyboardMarkup:
    lg = lang if lang in ("sw", "en") else "en"
    rows: list[list[KeyboardButton]] = []
    wurl = (webapp_url if webapp_url is not None else _RUNTIME_WEBAPP_URL).strip()
    if wurl and _WebAppInfo is not None and wurl.startswith("https://"):
        # Direct 1-tap web_app button: reuses cached fresh 24h initData from localStorage
        # after the user's first launch via the /start inline button or bottom-left Menu button.
        rows.append([KeyboardButton(text=LABELS["miniapp"][lg], web_app=_WebAppInfo(url=wurl))])
    rows.extend([
        [KeyboardButton(LABELS["shop"][lg]), KeyboardButton(LABELS["services"][lg])],
        [KeyboardButton(LABELS["orders"][lg]), KeyboardButton(LABELS["info"][lg])],
    ])
    if is_admin:
        rows.append([KeyboardButton(LABELS["admin"][lg])])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=False,
        input_field_placeholder=PLACEHOLDER[lg],
    )
