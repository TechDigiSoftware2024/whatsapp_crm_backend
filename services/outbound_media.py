"""Upload outbound media bytes to Meta to avoid Meta crawler fetch failures."""

from __future__ import annotations

import logging
import re
from typing import Any

from services.meta_api import upload_whatsapp_media
from services.template_header_sample import load_public_file

logger = logging.getLogger(__name__)


def is_unusable_media_error(message: str) -> bool:
    return bool(
        re.search(
            r"not a valid|will not send|too large|larger than|accept JPEG|WebP|file type is",
            message,
            re.I,
        )
    )


async def whatsapp_media_id_from_url(
    *,
    url: str,
    phone_number_id: str,
    access_token: str,
    allowed: list[str],
) -> str:
    file = await load_public_file(url)
    if file.mime_type not in allowed:
        raise ValueError(
            f"This file is {file.mime_type}, which WhatsApp will not send. Use {' or '.join(allowed)}."
        )
    return await upload_whatsapp_media(
        phone_number_id=phone_number_id,
        access_token=access_token,
        data_bytes=file.data,
        mime_type=file.mime_type,
        file_name=file.file_name,
    )


async def attach_whatsapp_media_id(
    media: dict[str, Any],
    *,
    phone_number_id: str,
    access_token: str,
    allowed: list[str],
) -> dict[str, Any]:
    try:
        media_id = await whatsapp_media_id_from_url(
            url=media["url"],
            phone_number_id=phone_number_id,
            access_token=access_token,
            allowed=allowed,
        )
        return {**media, "id": media_id}
    except Exception as exc:
        msg = str(exc) or "Could not upload media"
        if is_unusable_media_error(msg):
            raise ValueError(msg)
        logger.warning(
            "[whatsapp] could not upload media to Meta, sending by link: %s", msg
        )
        return media


def mime_types_for_header(header_type: str) -> list[str]:
    if header_type == "image":
        return ["image/jpeg", "image/png"]
    if header_type == "video":
        return ["video/mp4"]
    return ["application/pdf"]
