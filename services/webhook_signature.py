"""Verify HMAC-SHA256 signature Meta attaches to webhook POSTs."""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Optional

from config import get_settings

logger = logging.getLogger(__name__)


def verify_meta_webhook_signature(
    raw_body: bytes,
    signature_header: Optional[str],
) -> bool:
    secret = get_settings().meta_app_secret
    if not secret:
        logger.error(
            "[webhook] META_APP_SECRET is not set — rejecting request. "
            "Configure the env var to enable signature verification."
        )
        return False

    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected = (
        "sha256="
        + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(signature_header.encode("utf-8"), expected.encode("utf-8"))
