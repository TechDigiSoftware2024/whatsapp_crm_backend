"""Avatar uploads (replace the Supabase Storage `avatars` bucket)."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from config import get_settings
from deps import AuthContext, get_current_user
from services.marketing_media import (
    MIME_BY_EXT,
    get_marketing_public_base_url,
    get_marketing_upload_dir,
)

router = APIRouter(tags=["storage"])

AVATAR_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
AVATAR_MAX_BYTES = 5 * 1024 * 1024
_FILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


def avatar_dir() -> Path:
    return (get_marketing_upload_dir().parent / "avatars").resolve()


def avatar_public_base() -> str:
    base = get_marketing_public_base_url()
    if base.endswith("/images"):
        return base[: -len("/images")] + "/avatars"
    return f"{get_settings().site_url.rstrip('/')}/uploads/avatars"


def _safe_path(relative: str) -> Path | None:
    parts = [p for p in relative.strip("/").split("/") if p]
    if len(parts) != 2 or not all(_FILE_NAME.match(p) for p in parts) or ".." in parts:
        return None
    base = avatar_dir()
    target = (base / parts[0] / parts[1]).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


@router.post("/api/storage/avatars")
async def upload_avatar(
    path: str = Form(...),
    file: UploadFile = File(...),
    auth: AuthContext = Depends(get_current_user),
):
    if not path.startswith(f"{auth.user_id}/"):
        return JSONResponse({"error": "You can only upload to your own folder"}, status_code=403)
    target = _safe_path(path)
    if target is None:
        return JSONResponse({"error": "Invalid file path"}, status_code=400)
    if (file.content_type or "") not in AVATAR_MIME:
        return JSONResponse({"error": "Unsupported image type"}, status_code=400)
    data = await file.read()
    if len(data) > AVATAR_MAX_BYTES:
        return JSONResponse({"error": "Image is too large. Maximum 5 MB."}, status_code=400)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": path, "publicUrl": f"{avatar_public_base()}/{path}"}


@router.get("/uploads/avatars/{file_path:path}")
async def serve_avatar(file_path: str):
    target = _safe_path(file_path)
    if target is None or not target.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)
    media_type = MIME_BY_EXT.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, media_type=media_type, headers={"Cache-Control": "public, max-age=3600"})
