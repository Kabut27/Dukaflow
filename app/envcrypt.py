"""Password-based encryption for the .env copy inside a Telegram 'full backup'.

Format: b"ESIMENV1" | salt(16) | nonce(12) | AES-256-GCM ciphertext.  Key = scrypt(passphrase, salt).
Decrypt with:  python tools/decrypt_env.py env.enc > .env
"""
from __future__ import annotations

import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"ESIMENV1"


def _key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase.encode("utf-8"))


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    if not passphrase or not passphrase.strip():
        raise ValueError("Backup passphrase must not be empty")
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + AESGCM(_key(passphrase, salt)).encrypt(nonce, data, MAGIC)


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 44:
        raise ValueError("Not an ESIM encrypted env file")
    salt = blob[8:24]
    nonce = blob[24:36]
    return AESGCM(_key(passphrase, salt)).decrypt(nonce, blob[36:], MAGIC)
