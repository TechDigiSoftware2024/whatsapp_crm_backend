"""Template helpers and Meta status error formatters."""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlparse


INTERACTIVE_LIMITS = {
    "max_buttons": 3,
    "button_title_max_length": 20,
    "max_list_sections": 10,
    "max_list_rows_total": 10,
    "list_row_title_max_length": 24,
    "list_row_description_max_length": 72,
    "body_max_length": 1024,
    "footer_max_length": 60,
    "header_text_max_length": 60,
}


def normalize_media_header_type(header_type: Optional[str]) -> Optional[str]:
    if not header_type:
        return None
    val = header_type.strip().lower()
    if val in ("image", "video", "document"):
        return val
    return None


def is_valid_template_media_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme == "https" and bool(parsed.netloc)
    except Exception:
        return False


def build_template_components(
    body_params: Optional[list[str]] = None,
    header_media: Optional[dict[str, Any]] = None,
    header_text_params: Optional[list[str]] = None,
) -> Optional[list[dict[str, Any]]]:
    components: list[dict[str, Any]] = []

    if header_media:
        media_type = header_media["type"]
        media_payload: dict[str, Any] = (
            {"id": header_media["id"]}
            if header_media.get("id")
            else {"link": header_media["url"]}
        )
        if media_type == "document" and header_media.get("filename"):
            media_payload["filename"] = header_media["filename"]
        components.append(
            {
                "type": "header",
                "parameters": [
                    {
                        "type": media_type,
                        media_type: media_payload,
                    }
                ],
            }
        )
    elif header_text_params:
        components.append(
            {
                "type": "header",
                "parameters": [
                    {"type": "text", "text": str(p)} for p in header_text_params
                ],
            }
        )

    if body_params:
        components.append(
            {
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)} for p in body_params],
            }
        )

    return components if components else None


def explain_template_create_error(
    message: str,
    components: list[dict[str, Any]],
) -> str:
    if not re.search(r"invalid parameter", message, re.I):
        return message
    if re.search(r"subcode|field ", message, re.I):
        return message

    hints: list[str] = []
    has_media_header = any(
        str(c.get("type", "")).upper() == "HEADER"
        and str(c.get("format", "")).upper() in ("IMAGE", "VIDEO", "DOCUMENT")
        for c in components
    )
    buttons_comp = next(
        (c for c in components if str(c.get("type", "")).upper() == "BUTTONS"),
        None,
    )
    has_phone = bool(
        buttons_comp
        and any(
            str(b.get("type", "")).upper() == "PHONE_NUMBER"
            for b in (buttons_comp.get("buttons") or [])
        )
    )

    if has_media_header:
        hints.append(
            "the header sample must be a real JPEG or PNG under 5 MB (WebP and other formats are rejected)"
        )
    if has_phone:
        hints.append(
            "the call button needs a real international number such as +919876543210"
        )
    if not hints:
        return message
    return f"{message}. Check that {', and '.join(hints)}."


def format_meta_status_error(status: dict[str, Any]) -> Optional[str]:
    errors = status.get("errors")
    if not errors or not isinstance(errors, list):
        return None
    err = errors[0]
    if not isinstance(err, dict):
        return None
    error_data = err.get("error_data")
    details = (
        error_data
        if isinstance(error_data, str)
        else (error_data.get("details") if isinstance(error_data, dict) else None)
    )
    text = (
        err.get("title")
        or err.get("message")
        or details
        or "WhatsApp did not deliver this message."
    )
    code = err.get("code")
    return f"{code}: {text}" if code else text
