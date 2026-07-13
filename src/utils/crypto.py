"""
src/utils/crypto.py

Matches the reference bot's crypto_utils.py exactly:
  - Key derivation: SHA-256(secret)   ← same as reference
  - Cipher: AES-256-GCM
  - Format: base64url(nonce[12] + ciphertext+tag)
"""

import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _derive_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encrypt_password(plaintext: str, secret: str) -> str:
    key    = _derive_key(secret)
    nonce  = os.urandom(12)
    ct     = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return base64.urlsafe_b64encode(nonce + ct).decode("utf-8")


def decrypt_password(ciphertext_b64: str, secret: str) -> str:
    key   = _derive_key(secret)
    token = base64.urlsafe_b64decode(ciphertext_b64.encode("utf-8"))
    pt    = AESGCM(key).decrypt(token[:12], token[12:], None)
    return pt.decode("utf-8")
