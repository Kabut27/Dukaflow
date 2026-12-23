"""Redeem-code generation, hashing (HMAC-SHA256) and reversible storage (Fernet)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken

# 31 symbols: no 0, O, 1, I, L (easy to confuse when typed from a screenshot)
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 20            # 20 * log2(31) ~ 99 bits of entropy
PREFIX = "ESIM"
_ALLOWED = set(ALPHABET)


def generate_code() -> str:
    """ESIM-XXXX-XXXX-XXXX-XXXX-XXXX using the OS CSPRNG (secrets), never `random`."""
    body = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    groups = [body[i : i + 4] for i in range(0, CODE_LEN, 4)]
    return PREFIX + "-" + "-".join(groups)


def normalize_code(raw: str | None) -> str | None:
    """User input -> canonical 20-char body, or None if it cannot be a valid code."""
    if not raw or len(raw) > 80:
        return None
    s = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if len(s) == CODE_LEN + len(PREFIX) and s.startswith(PREFIX):
        s = s[len(PREFIX):]
    if len(s) != CODE_LEN or not set(s) <= _ALLOWED:
        return None
    return s


def display_code(canonical: str) -> str:
    groups = [canonical[i : i + 4] for i in range(0, CODE_LEN, 4)]
    return PREFIX + "-" + "-".join(groups)


class RedeemCrypto:
    """Holds the secrets. Nothing here is ever written to the database."""

    def __init__(self, secret: str, enc_key: str = "") -> None:
        if len(secret) < 32:
            raise ValueError("REDEEM_SECRET must be at least 32 characters")
        self._secret = secret.encode("utf-8")
        if enc_key:
            key = enc_key.encode("utf-8")
        else:
            digest = hmac.new(self._secret, b"esim-redeem-fernet-key-v1", hashlib.sha256).digest()
            key = base64.urlsafe_b64encode(digest)
        self._fernet = Fernet(key)

    def hash_code(self, canonical: str) -> str:
        return hmac.new(self._secret, canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    def encrypt(self, canonical: str) -> str:
        return self._fernet.encrypt(display_code(canonical).encode("utf-8")).decode("ascii")

    def decrypt(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return None
