"""Coloured inline buttons (Telegram Bot API 9.4 `style`: primary = blue, success = green, danger = red).

Only the buttons that matter get a colour; everything else (Back, Home, lists, menus...) stays plain, so the
colours keep standing out:

    success (green) the action that completes something: choose a payment method, Send screenshot, Verify,
                    Approve, Deliver, Retry
    danger  (red)   destructive / refusing actions: Cancel order, Reject payment, Delete, Clear stock
    primary (blue)  the main call-to-action: Shop, and the one "featured" product (see products_kb)

To change which buttons are coloured, edit the three tuples below (they match the START of callback_data).
The coloured buttons also get a bold label (look-alike Unicode letters; BUTTON_BOLD=0 turns that off).
It changes ONLY how a button looks, never callback_data. It switches itself off (plain buttons) when
python-telegram-bot is older than 22.7, or when BUTTON_STYLES=0 is set in .env. Telegram apps released
before Feb 2026 simply show the old, uncoloured buttons.
"""
from __future__ import annotations

import inspect
import os

from telegram import InlineKeyboardButton
from telegram import InlineKeyboardMarkup as _PTBMarkup

try:
    from telegram import CopyTextButton as _CopyTextButton
except ImportError:  # pragma: no cover
    _CopyTextButton = None

_STYLE_SUPPORTED = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters

# callback_data prefixes
_SUCCESS_CB = (
    "a:man:ok:", "a:wt:ok:", "o:prf:", "wt:prf:", "o:chk:", "wt:chk:", "a:ful:", "a:rty:", "o:new:", "wt:new:",
    "o:dpretry:", "v:dlv:", "va:esc:rel:", "och:dlv:", "cart:pay:",
)
_DANGER_CB = (
    "o:can:", "wt:can:", "a:man:no:", "a:wt:no:",
    "a:p:del:", "a:p:delc:", "a:p:clr:", "a:p:clrc:", "a:s:clr:", "a:s:clrc:", "a:i:del:", "a:i:delc:",
    "va:esc:ref:", "cart:clr:", "o:hide:", "o:clrexp:go",
)
_PRIMARY_CB = ("m:shop", "m:trial", "m:cart")
_NEVER_TEXT = ("⬅️", "↩️", "◀️", "🏠")


def to_bold(text: str) -> str:
    """Telegram cannot bold button labels, so letters/digits become the look-alike Unicode bold ones
    (Shop -> 𝗦𝗵𝗼𝗽). Emoji, spaces and punctuation are left as they are."""
    out = []
    for ch in text:
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + ord(ch) - ord("A")))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + ord(ch) - ord("a")))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + ord(ch) - ord("0")))
        else:
            out.append(ch)
    return "".join(out)


def bold_enabled() -> bool:
    return os.getenv("BUTTON_BOLD", "1").strip().lower() not in ("0", "false", "off", "no")


def styles_enabled() -> bool:
    off = os.getenv("BUTTON_STYLES", "1").strip().lower() in ("0", "false", "off", "no")
    return _STYLE_SUPPORTED and not off


def style_for(text: str | None, callback_data: str | None) -> str | None:
    """Colour for one button, or None = leave it plain."""
    cb = callback_data or ""
    if (text or "").lstrip().startswith(_NEVER_TEXT):
        return None     # Back / Home buttons share callbacks with real actions (Back -> m:shop): never coloured
    if cb.startswith(_DANGER_CB):
        return "danger"
    if cb.startswith(_SUCCESS_CB):
        return "success"
    if cb.startswith(_PRIMARY_CB):
        return "primary"
    return None


def _styled(button):
    cb = getattr(button, "callback_data", None)
    if not isinstance(cb, str) or getattr(button, "style", None):
        return button   # url / web_app buttons, or a style somebody already chose, stay untouched
    style = style_for(button.text, cb)
    if style is None:
        return button   # not an important button: stays plain
    text = to_bold(button.text) if bold_enabled() else button.text
    extra = {"api_kwargs": button.api_kwargs} if getattr(button, "api_kwargs", None) else {}
    return InlineKeyboardButton(text=text, callback_data=cb, style=style, **extra)


class InlineKeyboardMarkup(_PTBMarkup):
    """Drop-in subclass of telegram.InlineKeyboardMarkup that applies Bot API 9.4 button styles."""

    def __init__(self, inline_keyboard, **kwargs):
        if styles_enabled():
            inline_keyboard = [[_styled(b) for b in row] for row in inline_keyboard]
        super().__init__(inline_keyboard, **kwargs)


def make_button(text: str, callback_data: str, style: str | None):
    """A button with an explicit colour (used for the featured product). Plain when styles are off."""
    if style and styles_enabled():
        return InlineKeyboardButton(
            text=to_bold(text) if bold_enabled() else text, callback_data=callback_data, style=style
        )
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def make_copy_button(text: str, copy_value: str, style: str | None = None, fallback_cb: str = "m:home"):
    """1-tap Telegram CopyTextButton (falls back to plain callback button if unsupported)."""
    val = str(copy_value or "").strip()
    if _CopyTextButton is not None and 1 <= len(val) <= 256:
        label = to_bold(text) if (style and styles_enabled() and bold_enabled()) else text
        kwargs: dict[str, object] = {"text": label, "copy_text": _CopyTextButton(text=val)}
        if style and styles_enabled():
            kwargs["style"] = style
        try:
            return InlineKeyboardButton(**kwargs)
        except TypeError:
            kwargs.pop("style", None)
            try:
                return InlineKeyboardButton(**kwargs)
            except TypeError:
                pass
    return make_button(text, fallback_cb, style)
