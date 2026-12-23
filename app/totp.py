"""Zero-dependency RFC 6238 TOTP (Google Authenticator / Authy / Aegis compatible)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Return an uppercase Base32 secret without '=' padding (160-bit default)."""
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def _decode_b32(secret: str) -> bytes:
    clean = "".join(ch for ch in (secret or "").upper() if ch.isalnum())
    pad = (-len(clean)) % 8
    return base64.b32decode(clean + ("=" * pad), casefold=True)


def totp_at(secret: str, ts: int | None = None, step: int = 30, digits: int = 6) -> str:
    """Compute the 6-digit TOTP code for a given UNIX timestamp."""
    if step <= 0:
        raise ValueError("TOTP step must be > 0")
    key = _decode_b32(secret)
    counter = max(0, int(time.time() if ts is None else ts) // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    num = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{num % (10 ** digits):0{digits}d}"


def verify_totp(secret: str, code: str, *, ts: int | None = None, window: int = 1, step: int = 30) -> bool:
    """Constant-time verification allowing +/- `window` 30-second steps for clock skew."""
    clean = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(clean) != 6 or not secret:
        return False
    now = int(time.time() if ts is None else ts)
    try:
        for delta in range(-window, window + 1):
            expected = totp_at(secret, ts=now + delta * step, step=step)
            if hmac.compare_digest(clean, expected):
                return True
    except Exception:
        return False
    return False


def otpauth_uri(secret: str, account_name: str, issuer: str = "DukaBot") -> str:
    clean_iss = (issuer or "").replace(":", " ").strip() or "DukaBot"
    clean_acc = (account_name or "").replace(":", " ").strip() or "Owner"
    iss = quote(clean_iss, safe="")
    acc = quote(clean_acc, safe="")
    sec = quote((secret or "").strip(), safe="")
    return f"otpauth://totp/{iss}:{acc}?secret={sec}&issuer={iss}&digits=6&period=30"
