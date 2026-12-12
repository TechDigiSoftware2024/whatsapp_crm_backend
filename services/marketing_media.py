"""On-disk storage & serving for marketing / template header images."""

from __future__ import annotations

import os
import re
import sys
import uuid
from pathlib import Path
from typing import Optional

from fastapi.responses import JSONResponse, Response

from config import get_settings

MARKETING_IMAGE_MIME = {"image/jpeg", "image/png", "image/webp"}
MARKETING_IMAGE_MAX_BYTES = 5 * 1024 * 1024

MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_VPS_UPLOAD_ROOT = Path("/var/www/techdigicrm/uploads")
_VPS_UPLOAD_DIR = _VPS_UPLOAD_ROOT / "images"
_DEFAULT_UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "uploads" / "images"
_DEFAULT_PUBLIC_SITE = "https://techdigicrm.in"


def get_marketing_upload_dir() -> Path:
    configured = get_settings().marketing_upload_dir
    if configured:
        return Path(configured).resolve()
    if sys.platform != "win32" and _VPS_UPLOAD_ROOT.exists():
        return _VPS_UPLOAD_DIR
    return _DEFAULT_UPLOAD_DIR.resolve()


def get_marketing_public_base_url() -> str:
    settings = get_settings()
    if settings.marketing_upload_public_url:
        return settings.marketing_upload_public_url.rstrip("/")
    site = settings.site_url
    host = (
        _DEFAULT_PUBLIC_SITE
        if (not site or re.search(r"onrender\.com", site, re.I))
        else site
    )
    return f"{host.rstrip('/')}/uploads/images"


def marketing_image_extension(mime: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
    }.get(mime, "bin")


def build_marketing_file_name(mime: str) -> str:
    return f"{uuid.uuid4()}.{marketing_image_extension(mime)}"


def build_marketing_relative_path(user_id: str, file_name: str) -> str:
    return f"{user_id}/{file_name}"


def build_marketing_storage_path(user_id: str, file_name: str) -> Path:
    return get_marketing_upload_dir() / user_id / file_name


def build_marketing_public_url(user_id: str, file_name: str) -> str:
    return f"{get_marketing_public_base_url()}/{user_id}/{file_name}"


def resolve_marketing_file_path(relative_path: str) -> Optional[Path]:
    base = get_marketing_upload_dir()
    resolved = (base / relative_path).resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        return None
    return resolved


def resolve_stored_marketing_path(storage_path: str) -> Optional[Path]:
    trimmed = (storage_path or "").strip()
    if not trimmed:
        return None
    if not os.path.isabs(trimmed):
        return resolve_marketing_file_path(trimmed.replace("\\", "/"))

    base = get_marketing_upload_dir()
    resolved = Path(trimmed).resolve()
    try:
        resolved.relative_to(base)
        return resolved
    except ValueError:
        pass

    normalized = trimmed.replace("\\", "/")
    for marker in ("/uploads/images/", "/images/"):
        idx = normalized.rfind(marker)
        if idx == -1:
            continue
        rel = normalized[idx + len(marker) :]
        if rel:
            return resolve_marketing_file_path(rel)
    return None


def ensure_marketing_upload_dir(user_id: str) -> Path:
    target = get_marketing_upload_dir() / user_id
    target.mkdir(parents=True, exist_ok=True)
    return target


def serve_marketing_file(raw_path: str) -> Response:
    segments = [s for s in raw_path.strip("/").split("/") if s]
    if not segments or len(segments) > 2:
        return JSONResponse({"error": "Not found"}, status_code=404)

    file_path = resolve_marketing_file_path("/".join(segments))
    if not file_path or not file_path.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)

    content_type = MIME_BY_EXT.get(file_path.suffix.lower())
    if not content_type or content_type not in MARKETING_IMAGE_MIME:
        return JSONResponse({"error": "Not found"}, status_code=404)

    data = file_path.read_bytes()
    return Response(
        content=data,
        status_code=200,
        media_type=content_type,
        headers={
            "Content-Length": str(len(data)),
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )
