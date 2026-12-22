"""Login / session endpoints (replace Supabase Auth)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.auth_service import (
    AuthError,
    authenticate,
    get_user_by_id,
    issue_token,
    update_user,
)
from services.pg import PgError
from services.rate_limit import RateLimitOptions, check_rate_limit, rate_limit_response

router = APIRouter(prefix="/api/auth", tags=["auth"])

_LOGIN_PER_IP = RateLimitOptions(limit=20, window_ms=60_000)
_LOGIN_PER_EMAIL = RateLimitOptions(limit=8, window_ms=300_000)


def _client_ip(request: Request) -> str:
    return (
        request.headers.get("x-real-ip")
        or (request.client.host if request.client else None)
        or "unknown"
    )


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@router.post("/login")
async def login(request: Request):
    body = await _json_body(request)
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    if not email or not password:
        return _error("Email and password are required", 400)

    for key, opts in (
        (f"login-ip:{_client_ip(request)}", _LOGIN_PER_IP),
        (f"login-email:{email}", _LOGIN_PER_EMAIL),
    ):
        lim = check_rate_limit(key, opts)
        if not lim.success:
            return rate_limit_response(lim)

    try:
        user = authenticate(email, password)
        return issue_token(user)
    except AuthError as exc:
        return _error(exc.message, exc.status)
    except PgError:
        return _error("Database unavailable", 503)


@router.get("/me")
async def me(auth: AuthContext = Depends(get_current_user)):
    user = get_user_by_id(auth.user_id)
    if not user:
        return _error("Unauthorized", 401)
    return {"user": user.public()}


@router.post("/logout")
async def logout(request: Request, auth: AuthContext = Depends(get_current_user)):
    body = await _json_body(request)
    if body.get("scope") == "global":
        update_user(auth.user_id, {"revoke_sessions": True})
    return {"success": True}


@router.put("/user")
async def update_current_user(request: Request, auth: AuthContext = Depends(get_current_user)):
    body = await _json_body(request)
    attrs: dict[str, Any] = {}
    if body.get("password"):
        attrs["password"] = str(body["password"])
    if body.get("email"):
        attrs["email"] = str(body["email"])
    if isinstance(body.get("data"), dict):
        attrs["user_metadata"] = body["data"]
    try:
        user = update_user(auth.user_id, attrs)
    except AuthError as exc:
        return _error(exc.message, exc.status)
    return {"user": user.public()}


@router.post("/recover")
async def recover(_request: Request):
    return _error(
        "Password reset by email is not available. Ask your administrator to reset your password.",
        400,
    )
