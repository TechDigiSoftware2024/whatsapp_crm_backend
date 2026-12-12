"""Tests for encryption, Meta webhook signature verification, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac

import pytest

import config
from services.encryption import decrypt, encrypt, is_legacy_format
from services.rate_limit import (
    RateLimitOptions,
    check_rate_limit,
    reset_rate_limit_for_tests,
)
from services.webhook_signature import verify_meta_webhook_signature


def test_encrypt_decrypt_roundtrip():
    secret = "EAAGm0PX4ZCpsBA-test-token-12345"
    cipher = encrypt(secret)
    assert cipher != secret
    assert not is_legacy_format(cipher)
    assert decrypt(cipher) == secret


def test_encrypt_produces_unique_ciphertexts():
    c1 = encrypt("same-value")
    c2 = encrypt("same-value")
    assert c1 != c2
    assert decrypt(c1) == "same-value"
    assert decrypt(c2) == "same-value"


def test_decrypt_tampered_ciphertext_raises():
    cipher = encrypt("sensitive-secret")
    parts = cipher.split(":")
    parts[-1] = "00" * (len(parts[-1]) // 2)
    tampered = ":".join(parts)
    with pytest.raises(Exception):
        decrypt(tampered)


def test_webhook_signature_valid(monkeypatch):
    secret = "meta-app-secret"
    monkeypatch.setenv("META_APP_SECRET", secret)
    config.get_settings.cache_clear()
    try:
        body = b'{"object":"whatsapp_business_account"}'
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        assert verify_meta_webhook_signature(body, f"sha256={digest}") is True
    finally:
        config.get_settings.cache_clear()


def test_webhook_signature_invalid(monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", "meta-app-secret")
    config.get_settings.cache_clear()
    try:
        body = b'{"object":"whatsapp_business_account"}'
        assert verify_meta_webhook_signature(body, "sha256=" + ("0" * 64)) is False
    finally:
        config.get_settings.cache_clear()


def test_webhook_signature_missing_header(monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", "meta-app-secret")
    config.get_settings.cache_clear()
    try:
        assert verify_meta_webhook_signature(b"{}", None) is False
    finally:
        config.get_settings.cache_clear()


def test_rate_limit_window():
    reset_rate_limit_for_tests()
    opts = RateLimitOptions(limit=3, window_ms=60_000)
    assert check_rate_limit("user:1", opts).success is True
    assert check_rate_limit("user:1", opts).success is True
    assert check_rate_limit("user:1", opts).success is True
    blocked = check_rate_limit("user:1", opts)
    assert blocked.success is False
    assert blocked.remaining == 0
    # Different key is unaffected
    assert check_rate_limit("user:2", opts).success is True
    reset_rate_limit_for_tests()
