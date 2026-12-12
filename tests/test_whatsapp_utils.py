"""Tests for phone normalization, template utilities, Meta error formatting, and media guards."""

from __future__ import annotations

from services.marketing_media import resolve_marketing_file_path
from services.meta_api import format_meta_error, is_marketing_category
from services.phone_utils import (
    is_valid_e164,
    normalize_phone,
    phone_variants,
    phones_match,
    sanitize_phone_for_meta,
)
from services.template_header_sample import sniff_mime
from services.template_utils import (
    build_template_components,
    is_valid_template_media_url,
    normalize_media_header_type,
)


def test_phone_utils():
    assert sanitize_phone_for_meta("+91 98765-43210") == "919876543210"
    assert normalize_phone("+91 98765-43210") == "919876543210"
    assert phones_match("+91 98765 43210", "919876543210") is True
    assert is_valid_e164("+919876543210") is True
    assert is_valid_e164("123") is False
    variants = phone_variants("919876543210")
    assert "919876543210" in variants
    assert len(variants) >= 1


def test_template_utils():
    assert normalize_media_header_type("IMAGE") == "image"
    assert normalize_media_header_type("TEXT") is None
    assert is_valid_template_media_url("https://example.com/banner.jpg") is True
    assert is_valid_template_media_url("http://example.com/banner.jpg") is False

    comps = build_template_components(
        body_params=["Alice", "Order #42"],
        header_media={"type": "image", "url": "https://example.com/banner.jpg"},
    )
    assert comps is not None
    types = [c["type"] for c in comps]
    assert "header" in types
    assert "body" in types


def test_meta_error_formatting():
    assert is_marketing_category("MARKETING") is True
    assert is_marketing_category("UTILITY") is False

    msg = format_meta_error(
        {
            "code": 131030,
            "message": "Recipient phone number not in allowed list",
        }
    )
    assert msg is not None
    assert "131030" in msg or "allowed" in msg.lower()


def test_sniff_mime():
    assert sniff_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16) == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 16) == "image/jpeg"
    assert sniff_mime(b"%PDF-1.7\n" + b"\x00" * 16) == "application/pdf"
    assert sniff_mime(b"plain text") is None


def test_marketing_media_blocks_path_traversal():
    assert resolve_marketing_file_path("../../etc/passwd") is None
    assert resolve_marketing_file_path("../secret.txt") is None
