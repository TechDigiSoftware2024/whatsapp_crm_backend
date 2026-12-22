"""FastAPI authentication dependencies backed by self-issued JWTs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, HTTPException, Request, status

from services.auth_service import AuthError, decode_token, get_user_by_id
from services.pg import PgClient, PgError
from services.supabase_client import scoped_client, supabase_admin


@dataclass
class AuthContext:
    user_id: str
    email: Optional[str]
    access_token: str
    supabase: PgClient


def _extract_bearer_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return None


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


async def get_current_user(request: Request) -> AuthContext:
    token = _extract_bearer_token(request)
    if not token:
        raise _unauthorized()
    try:
        claims = decode_token(token)
        user = get_user_by_id(str(claims.get("sub")))
    except AuthError as exc:
        if exc.status == 500:
            raise HTTPException(status_code=500, detail=exc.message) from exc
        raise _unauthorized() from exc
    except PgError as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc

    if not user or user.is_banned() or int(claims.get("tv") or 0) != user.token_version:
        raise _unauthorized()

    return AuthContext(
        user_id=user.id,
        email=user.email,
        access_token=token,
        supabase=scoped_client(user.id),
    )


async def require_super_admin(
    auth: AuthContext = Depends(get_current_user),
) -> AuthContext:
    admin = supabase_admin()
    res = (
        admin.table("profiles")
        .select("role")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    row = res.data[0] if res.data else None
    if not row or row.get("role") != "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
        )
    return auth
