"""Generate crisp, lightweight store welcome banner PNGs with Pillow (no external assets required)."""
from __future__ import annotations

import io
import os
from decimal import Decimal

_FONT_BOLD_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_REG_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
)


def _load_font(paths: tuple[str, ...], size: int):
    from PIL import ImageFont
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def generate_welcome_banner_png(
    store_name: str,
    *,
    lang: str = "sw",
    tier_label: str = "",
    wallet_usdt: Decimal | float | str = 0,
    width: int = 1080,
    height: int = 400,
) -> bytes:
    """Render a modern dark-gradient welcome card PNG for /start."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), (14, 19, 34))
    draw = ImageDraw.Draw(img)

    # Smooth diagonal-feel vertical gradient (midnight slate -> deep indigo)
    for y in range(height):
        t = y / max(1, height - 1)
        r = int(13 + 22 * t)
        g = int(20 + 28 * t)
        b = int(40 + 52 * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    # Subtle glowing accent shapes
    draw.ellipse((width - 330, -140, width + 140, 310), fill=(37, 99, 235), outline=None)
    draw.ellipse((width - 285, -95, width + 95, 265), fill=(26, 48, 96), outline=None)
    draw.rounded_rectangle((46, 46, width - 46, height - 46), radius=26, outline=(66, 98, 168), width=2)

    font_title = _load_font(_FONT_BOLD_PATHS, 54)
    font_sub = _load_font(_FONT_REG_PATHS, 26)
    font_pill = _load_font(_FONT_BOLD_PATHS, 22)

    safe_store = (store_name or "DukaBot").strip()[:28]
    subtitle = (
        "Malipo ya haraka · Uwasilishaji wa papo hapo 24/7"
        if lang == "sw"
        else "Fast checkout · Instant digital delivery 24/7"
    )
    draw.text((88, 108), safe_store, fill=(248, 250, 252), font=font_title)
    draw.text((88, 184), subtitle, fill=(180, 198, 232), font=font_sub)

    # Bottom status pills (Wallet balance + Loyalty tier)
    x_cur = 88
    pill_y = 256
    pills: list[tuple[str, tuple[int, int, int]]] = []
    try:
        wal_d = Decimal(str(wallet_usdt or 0))
    except Exception:
        wal_d = Decimal("0")
    if wal_d > 0:
        w_txt = f"Wallet: ${wal_d:.2f} USDT"
        pills.append((w_txt, (16, 122, 87)))
    if tier_label:
        clean_tier = "".join(ch for ch in tier_label if ord(ch) < 0x2000).strip() or tier_label
        pills.append((f"Tier: {clean_tier}", (99, 64, 173)))
    if not pills:
        pills.append(("eSIM • VPN • Accounts • Vouchers", (37, 99, 235)))

    for label, bg in pills:
        bbox = draw.textbbox((0, 0), label, font=font_pill)
        tw = bbox[2] - bbox[0]
        pw = tw + 40
        draw.rounded_rectangle((x_cur, pill_y, x_cur + pw, pill_y + 48), radius=24, fill=bg)
        draw.text((x_cur + 20, pill_y + 11), label, fill=(255, 255, 255), font=font_pill)
        x_cur += pw + 16

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
