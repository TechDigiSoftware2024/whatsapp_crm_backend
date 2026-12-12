"""Load public/local template header sample files and upload to Meta Resumable Upload API."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import unquote, urlparse

import httpx

from config import get_settings
from services.marketing_media import resolve_marketing_file_path
from services.meta_api import get_token_app_id, upload_template_sample

logger = logging.getLogger(__name__)

ALLOWED_MIME: dict[str, list[str]] = {
    "IMAGE": ["image/jpeg", "image/png"],
    "VIDEO": ["video/mp4"],
    "DOCUMENT": ["application/pdf"],
}

MAX_BYTES: dict[str, int] = {
    "IMAGE": 5 * 1024 * 1024,
    "VIDEO": 16 * 1024 * 1024,
    "DOCUMENT": 100 * 1024 * 1024,
}

EXTENSION_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".pdf": "application/pdf",
}

MIME_EXTENSION: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "application/pdf": ".pdf",
}

LOCAL_UPLOAD_MARKERS = ("/uploads/images/", "/api/uploads/marketing-image/")


@dataclass
class LoadedSample:
    data: bytes
    mime_type: str
    file_name: str


def sniff_mime(data: bytes) -> Optional[str]:
    if len(data) >= 3 and data[0:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[0:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 5 and data[0:5] == b"%PDF-":
        return "application/pdf"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    return None


def _apply_sniffed_type(sample: LoadedSample) -> LoadedSample:
    sniffed = sniff_mime(sample.data)
    mime_type = sniffed or sample.mime_type
    ext = MIME_EXTENSION.get(mime_type)
    file_name = sample.file_name
    if ext and not file_name.lower().endswith(ext):
        base = re.sub(r"\.[^.]+$", "", file_name) or "sample"
        file_name = f"{base}{ext}"
    return LoadedSample(data=sample.data, mime_type=mime_type, file_name=file_name)


def _mime_from_name(name: str) -> Optional[str]:
    _, ext = os.path.splitext(name.lower())
    return EXTENSION_MIME.get(ext)


def _load_local_upload(parsed_path: str) -> Optional[LoadedSample]:
    for marker in LOCAL_UPLOAD_MARKERS:
        idx = parsed_path.find(marker)
        if idx == -1:
            continue
        relative = unquote(parsed_path[idx + len(marker) :])
        disk_path = resolve_marketing_file_path(relative)
        if not disk_path or not disk_path.is_file():
            return None
        mime_type = _mime_from_name(disk_path.name)
        if not mime_type:
            return None
        return LoadedSample(
            data=disk_path.read_bytes(),
            mime_type=mime_type,
            file_name=disk_path.name,
        )
    return None


async def _load_remote(raw_url: str, parsed_path: str) -> LoadedSample:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        res = await client.get(raw_url)
    if not res.is_success:
        raise ValueError(
            f"Could not download header sample ({res.status_code}) from {raw_url}"
        )
    file_name = os.path.basename(parsed_path) or "sample"
    header_mime = (res.headers.get("content-type") or "").split(";")[0].strip()
    mime_type = header_mime or _mime_from_name(file_name) or "application/octet-stream"
    return LoadedSample(data=res.content, mime_type=mime_type, file_name=file_name)


async def load_public_file(raw_url: str) -> LoadedSample:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Media URL must be a full https:// URL")
    local = _load_local_upload(parsed.path)
    loaded = local if local is not None else await _load_remote(raw_url.strip(), parsed.path)
    return _apply_sniffed_type(loaded)


async def _resolve_upload_app_id(access_token: str) -> str:
    from_env = get_settings().meta_app_id
    try:
        from_token = await get_token_app_id(access_token=access_token)
        if from_env and from_env != from_token:
            logger.warning(
                "[templates] META_APP_ID (%s) does not match token app (%s); using token app.",
                from_env,
                from_token,
            )
        return from_token
    except Exception:
        if from_env:
            return from_env
        raise


async def resolve_header_sample_handle(
    *, url: str, fmt: str, access_token: str
) -> str:
    sample = await load_public_file(url)
    if fmt == "IMAGE" and sample.mime_type == "image/webp":
        raise ValueError(
            "WhatsApp template headers accept JPEG or PNG only. This file is WebP."
        )
    if fmt == "IMAGE" and not sniff_mime(sample.data):
        raise ValueError(
            "The header file is not a valid JPEG or PNG image. Re-export it and upload again."
        )
    allowed = ALLOWED_MIME[fmt]
    if sample.mime_type not in allowed:
        raise ValueError(
            f"{fmt.lower()} header must be {', '.join(allowed)} (got {sample.mime_type})."
        )
    if len(sample.data) > MAX_BYTES[fmt]:
        mb = round(MAX_BYTES[fmt] / (1024 * 1024))
        raise ValueError(f"{fmt.lower()} header is larger than {mb} MB.")

    app_id = await _resolve_upload_app_id(access_token)
    return await upload_template_sample(
        app_id=app_id,
        access_token=access_token,
        file_name=sample.file_name,
        mime_type=sample.mime_type,
        data_bytes=sample.data,
    )


def is_http_url(value: Any) -> bool:
    return isinstance(value, str) and bool(re.match(r"^https?://", value.strip(), re.I))
