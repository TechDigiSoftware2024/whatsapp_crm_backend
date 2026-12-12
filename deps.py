"""FastAPI authentication dependencies backed by Supabase JWTs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from supabase import Client

from services.supabase_client import supabase_admin, supabase_for_token


@dataclass
class AuthContext:
    user_id: str
    email: Optional[str]
    access_token: str
    supabase: Client


def _extract_bearer_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return None


async def get_current_user(request: Request) -> AuthContext:
    token = _extract_bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )
    try:
        admin = supabase_admin()
        user_res = admin.auth.get_user(token)
        user = getattr(user_res, "user", None)
        if not user or not getattr(user, "id", None):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )

    return AuthContext(
        user_id=user.id,
        email=getattr(user, "email", None),
        access_token=token,
        supabase=supabase_for_token(token),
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
