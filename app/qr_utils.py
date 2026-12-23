from __future__ import annotations

import io
from urllib.parse import quote

import qrcode
from PIL import Image


def generate_qr_png(content: str, box_size: int = 10, border: int = 4) -> bytes:
    """Generate a crisp high-contrast PNG QR code in memory."""
    if not content or len(content.encode("utf-8")) > 2300:
        raise ValueError("QR content must be non-empty and <= 2300 UTF-8 bytes")
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(content)
    qr.make(fit=True)
    img: Image.Image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def parse_lpa(raw: str | None) -> tuple[str, str, str] | None:
    """Parse 'LPA:1$<SM-DP+>$<ACTIVATION_CODE>[...]' -> (canonical_lpa, smdp_address, activation_code)."""
    text = (raw or "").strip()
    if not text.upper().startswith("LPA:1$"):
        return None
    parts = text.split("$")
    if len(parts) < 3:
        return None
    smdp = parts[1].strip()
    code = parts[2].strip()
    if not smdp or not code or any(ch.isspace() for ch in smdp) or any(ch.isspace() for ch in code):
        return None
    canonical = "LPA:1$" + "$".join(p.strip() for p in parts[1:])
    return canonical, smdp, code


def ios_esim_install_url(lpa: str) -> str:
    """Apple iOS 17.4+ universal 1-tap eSIM provisioning link."""
    return f"https://esimsetup.apple.com/esim_qrcode_provisioning?carddata={quote(lpa.strip(), safe='')}"

MAX_PROOF_IMAGE_BYTES = 5_000_000
MAX_PROOF_IMAGE_PIXELS = 24_000_000
Image.MAX_IMAGE_PIXELS = MAX_PROOF_IMAGE_PIXELS


def compute_safe_dhash(buf: bytes) -> str:
    """Compute a 64-bit perceptual dHash with strict pixel/size limits against decompression bombs."""
    if not buf or len(buf) > MAX_PROOF_IMAGE_BYTES:
        raise ValueError("Image exceeds max allowed size")
    resamp = getattr(Image, "Resampling", Image).LANCZOS
    with Image.open(io.BytesIO(buf)) as im:
        w, h = im.size
        if w <= 0 or h <= 0 or (w * h) > MAX_PROOF_IMAGE_PIXELS:
            raise ValueError(f"Image dimensions too large ({w}x{h})")
        try:
            im.draft("L", (64, 64))
        except Exception:
            pass
        small = im.convert("L").resize((9, 8), resamp)
        px = list(getattr(small, "get_flattened_data", small.getdata)())
    bits = 0
    for r_i in range(8):
        off = r_i * 9
        for c_i in range(8):
            bits = (bits << 1) | (1 if px[off + c_i] > px[off + c_i + 1] else 0)
    return f"{bits:016x}"
