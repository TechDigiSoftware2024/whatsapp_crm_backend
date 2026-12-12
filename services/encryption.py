"""WhatsApp token encryption (AES-256-GCM current, AES-256-CBC legacy decrypt)."""

from __future__ import annotations

import os
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import get_settings

GCM_IV_LENGTH = 12
CBC_IV_LENGTH = 16
AUTH_TAG_LENGTH = 16


def _key_bytes() -> bytes:
    key_hex = get_settings().encryption_key
    if not key_hex:
        raise ValueError("ENCRYPTION_KEY is not configured")
    raw = bytes.fromhex(key_hex)
    if len(raw) != 32:
        raise ValueError("ENCRYPTION_KEY must be 64 hex characters (32 bytes)")
    return raw


def encrypt(text: str) -> str:
    """Encrypt plaintext with AES-256-GCM -> '<iv-hex>:<ct-hex>:<tag-hex>'."""
    iv = os.urandom(GCM_IV_LENGTH)
    aesgcm = AESGCM(_key_bytes())
    ct_and_tag = aesgcm.encrypt(iv, text.encode("utf-8"), None)
    ct = ct_and_tag[:-AUTH_TAG_LENGTH]
    tag = ct_and_tag[-AUTH_TAG_LENGTH:]
    return f"{iv.hex()}:{ct.hex()}:{tag.hex()}"


def decrypt(encrypted_text: str) -> str:
    """Decrypt GCM (3 parts) or legacy CBC (2 parts)."""
    parts = encrypted_text.split(":")
    key = _key_bytes()

    if len(parts) == 3:
        iv_hex, ct_hex, tag_hex = parts
        iv = bytes.fromhex(iv_hex)
        if len(iv) != GCM_IV_LENGTH:
            raise ValueError(
                f"Encrypted token has unexpected GCM IV length {len(iv)}"
            )
        tag = bytes.fromhex(tag_hex)
        if len(tag) != AUTH_TAG_LENGTH:
            raise ValueError(
                f"Encrypted token has unexpected GCM auth-tag length {len(tag)}"
            )
        ct = bytes.fromhex(ct_hex)
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(iv, ct + tag, None)
        return plaintext.decode("utf-8")

    if len(parts) == 2:
        iv_hex, ct_hex = parts
        iv = bytes.fromhex(iv_hex)
        if len(iv) != CBC_IV_LENGTH:
            raise ValueError(
                f"Encrypted token has unexpected CBC IV length {len(iv)}"
            )
        ct = bytes.fromhex(ct_hex)
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(ct) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded) + unpadder.finalize()
        return plaintext.decode("utf-8")

    raise ValueError(
        f"Encrypted token has unrecognised format (expected 1 or 2 colons, got {len(parts) - 1})"
    )


def is_legacy_format(encrypted_text: str) -> bool:
    return len(encrypted_text.split(":")) == 2
