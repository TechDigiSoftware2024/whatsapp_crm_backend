"""Public contact-form submissions and authenticated inbox viewer."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/user-messages", tags=["user-messages"])

MAX_FIELD_LENGTH = 255
MAX_MESSAGE_LENGTH = 5000


def _norm(value: object, max_len: int = MAX_FIELD_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


@router.post("")
async def create_user_message(request: Request):
    body = await request.json()
    payload = {
        "full_name": _norm(body.get("full_name")),
        "email": _norm(body.get("email")).lower(),
        "phone": _norm(body.get("phone")),
        "subject": _norm(body.get("subject")),
        "message": _norm(body.get("message"), MAX_MESSAGE_LENGTH),
    }
    if (
        not payload["full_name"]
        or not payload["email"]
        or not payload["subject"]
        or not payload["message"]
    ):
        return JSONResponse(
            {"error": "full_name, email, subject, and message are required"},
            status_code=400,
        )
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", payload["email"]):
        return JSONResponse({"error": "Invalid email address"}, status_code=400)

    supabase_admin().table("user_messages").insert(payload).execute()
    return {"success": True}


@router.get("")
async def list_user_messages(auth: AuthContext = Depends(get_current_user)):
    _ = auth
    res = (
        supabase_admin()
        .table("user_messages")
        .select("id, full_name, email, phone, subject, message, created_at")
        .order("created_at", desc=True)
        .execute()
    )
    return {"messages": res.data or []}
