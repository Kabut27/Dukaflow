#!/usr/bin/env python3
"""Decrypt env.enc (from a Telegram full backup).  Needs:  pip install cryptography
Usage:  python3 tools/decrypt_env.py env.enc > .env       (asks for the BACKUP_PASSPHRASE)
"""
import getpass
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"ESIMENV1"

if len(sys.argv) != 2:
    sys.exit("usage: decrypt_env.py env.enc > .env")
with open(sys.argv[1], "rb") as _f:
    blob = _f.read()
if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 44:
    sys.exit("Not a valid ESIM encrypted file")
pw = getpass.getpass("BACKUP_PASSPHRASE: ", stream=sys.stderr)
if not pw:
    sys.exit("BACKUP_PASSPHRASE cannot be empty")
key = Scrypt(salt=blob[8:24], length=32, n=2**15, r=8, p=1).derive(pw.encode("utf-8"))
try:
    sys.stdout.buffer.write(AESGCM(key).decrypt(blob[24:36], blob[36:], MAGIC))
except InvalidTag:
    sys.exit("Wrong passphrase or corrupted file")
