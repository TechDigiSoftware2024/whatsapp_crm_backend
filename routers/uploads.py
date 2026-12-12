"""Marketing image upload library and public image serving routes."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.marketing_media import (
    MARKETING_IMAGE_MAX_BYTES,
    MARKETING_IMAGE_MIME,
    build_marketing_file_name,
    build_marketing_public_url,
    build_marketing_relative_path,
    build_marketing_storage_path,
    ensure_marketing_upload_dir,
    resolve_stored_marketing_path,
    serve_marketing_file,
)
from services.rate_limit import RATE_LIMITS, check_rate_limit, rate_limit_response

logger = logging.getLogger(__name__)
router = APIRouter(tags=["uploads"])


@router.get("/api/uploads/marketing-image")
async def list_marketing_images(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("marketing_media")
        .select("id, file_name, public_url, mime_type, size_bytes, created_at")
        .eq("user_id", auth.user_id)
        .order("created_at", desc=True)
        .execute()
    )
    items = [
        {
            "id": row["id"],
            "url": row["public_url"],
            "file_name": row["file_name"],
            "mime_type": row["mime_type"],
            "size_bytes": row["size_bytes"],
            "created_at": row["created_at"],
        }
        for row in (res.data or [])
    ]
    return {"items": items}


@router.post("/api/uploads/marketing-image")
async def upload_marketing_image(
    file: UploadFile = File(...),
    auth: AuthContext = Depends(get_current_user),
):
    lim = check_rate_limit(
        f"marketing-upload:{auth.user_id}", RATE_LIMITS["marketing_upload"]
    )
    if not lim.success:
        return rate_limit_response(lim)

    content_type = file.content_type or ""
    if content_type not in MARKETING_IMAGE_MIME:
        return JSONResponse(
            {"error": "Unsupported image type. Use JPEG, PNG, or WebP."},
            status_code=400,
        )

    data = await file.read()
    if len(data) > MARKETING_IMAGE_MAX_BYTES:
        return JSONResponse(
            {"error": "Image is too large. Maximum 5 MB."}, status_code=400
        )

    file_name = build_marketing_file_name(content_type)
    ensure_marketing_upload_dir(auth.user_id)
    disk_path = build_marketing_storage_path(auth.user_id, file_name)
    relative_path = build_marketing_relative_path(auth.user_id, file_name)
    disk_path.write_bytes(data)

    public_url = build_marketing_public_url(auth.user_id, file_name)
    res = (
        auth.supabase.table("marketing_media")
        .insert(
            {
                "user_id": auth.user_id,
                "file_name": file_name,
                "storage_path": relative_path,
                "public_url": public_url,
                "mime_type": content_type,
                "size_bytes": len(data),
            }
        )
        .execute()
    )
    if not res.data:
        return JSONResponse(
            {"error": "Image saved but failed to record in database"},
            status_code=500,
        )
    row = res.data[0]
    return {
        "id": row["id"],
        "url": row["public_url"],
        "file_name": row["file_name"],
        "mime_type": row["mime_type"],
        "created_at": row["created_at"],
    }


@router.delete("/api/uploads/marketing-image")
async def delete_marketing_image(
    id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_current_user),
):
    if not id:
        return JSONResponse({"error": "id is required"}, status_code=400)

    res = (
        auth.supabase.table("marketing_media")
        .select("id, storage_path")
        .eq("id", id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        return JSONResponse({"error": "Not found"}, status_code=404)
    row = res.data[0]

    if row.get("storage_path"):
        disk_path = resolve_stored_marketing_path(row["storage_path"])
        if disk_path and disk_path.exists():
            try:
                disk_path.unlink()
            except Exception as err:
                logger.warning("[marketing-image] unlink failed: %s", err)

    auth.supabase.table("marketing_media").delete().eq("id", id).eq(
        "user_id", auth.user_id
    ).execute()
    return {"success": True}


@router.get("/api/uploads/marketing-image/{file_path:path}")
async def serve_legacy_marketing_image(file_path: str):
    return serve_marketing_file(file_path)


@router.get("/uploads/images/{file_path:path}")
async def serve_canonical_marketing_image(file_path: str):
    return serve_marketing_file(file_path)
