"""Self-hosted authentication: users in public.app_users, bcrypt + HS256 JWT."""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import bcrypt
import jwt

from config import get_settings
from services.pg import PgError, run_sql

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_MIN_PASSWORD = 8


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class AuthUser:
    id: str
    email: str
    full_name: Optional[str]
    banned_until: Optional[str]
    last_sign_in_at: Optional[str]
    created_at: Optional[str]
    token_version: int

    @property
    def user_metadata(self) -> dict[str, Any]:
        return {"full_name": self.full_name or ""}

    def is_banned(self) -> bool:
        if not self.banned_until:
            return False
        try:
            until = datetime.fromisoformat(self.banned_until.replace("Z", "+00:00"))
        except ValueError:
            return True
        return until > datetime.now(timezone.utc)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "user_metadata": self.user_metadata,
            "last_sign_in_at": self.last_sign_in_at,
            "created_at": self.created_at,
        }


def _row_to_user(row: dict[str, Any]) -> AuthUser:
    return AuthUser(
        id=str(row["id"]),
        email=row["email"],
        full_name=row.get("full_name"),
        banned_until=row.get("banned_until"),
        last_sign_in_at=row.get("last_sign_in_at"),
        created_at=row.get("created_at"),
        token_version=int(row.get("token_version") or 0),
    )


# ---------------------------------------------------------------------------
# Passwords & tokens
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _jwt_secret() -> str:
    secret = get_settings().jwt_secret
    if len(secret) < 32:
        raise AuthError("Server misconfigured: JWT_SECRET must be at least 32 characters", 500)
    return secret


def issue_token(user: AuthUser) -> dict[str, Any]:
    minutes = max(5, get_settings().jwt_expires_minutes)
    now = int(time.time())
    exp = now + minutes * 60
    token = jwt.encode(
        {"sub": user.id, "email": user.email, "tv": user.token_version, "iat": now, "exp": exp},
        _jwt_secret(),
        algorithm="HS256",
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": exp,
        "expires_in": exp - now,
        "user": user.public(),
    }


def decode_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, _jwt_secret(), algorithms=["HS256"], options={"require": ["sub", "exp"]})
    except jwt.PyJWTError as exc:
        raise AuthError("Invalid or expired session", 401) from exc


# ---------------------------------------------------------------------------
# User storage
# ---------------------------------------------------------------------------

_USER_COLS = "id, email, full_name, banned_until, last_sign_in_at, created_at, token_version"


def get_user_by_id(user_id: str) -> Optional[AuthUser]:
    try:
        uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return None
    rows = run_sql(f"SELECT {_USER_COLS} FROM public.app_users WHERE id = %s::uuid", [user_id])
    return _row_to_user(rows[0]) if rows else None


def _get_user_with_hash(email: str) -> Optional[dict[str, Any]]:
    rows = run_sql(
        f"SELECT {_USER_COLS}, password_hash FROM public.app_users WHERE lower(email) = lower(%s)",
        [email.strip()],
    )
    return rows[0] if rows else None


_dummy_hash: Optional[str] = None


def authenticate(email: str, password: str) -> AuthUser:
    global _dummy_hash
    row = _get_user_with_hash(email or "")
    if not row:
        # Spend the same bcrypt time as a real check so response timing
        # doesn't reveal whether the email is registered.
        if _dummy_hash is None:
            _dummy_hash = hash_password(uuid.uuid4().hex)
        verify_password(password or "", _dummy_hash)
        raise AuthError("Invalid login credentials", 400)
    if not verify_password(password or "", row["password_hash"]):
        raise AuthError("Invalid login credentials", 400)
    user = _row_to_user(row)
    if user.is_banned():
        raise AuthError("This account has been disabled. Contact your administrator.", 403)
    updated = run_sql(
        f"UPDATE public.app_users SET last_sign_in_at = NOW() WHERE id = %s::uuid RETURNING {_USER_COLS}",
        [user.id],
    )
    return _row_to_user(updated[0]) if updated else user


def _validate_email(email: str) -> str:
    clean = (email or "").strip().lower()
    if not _EMAIL_RE.match(clean):
        raise AuthError("Invalid email address")
    return clean


def _validate_password(password: str) -> str:
    if not password or len(password) < _MIN_PASSWORD:
        raise AuthError(f"Password must be at least {_MIN_PASSWORD} characters")
    if len(password.encode("utf-8")) > 72:
        raise AuthError("Password must be at most 72 bytes")
    return password


def create_user(email: str, password: str, full_name: Optional[str] = None) -> AuthUser:
    clean_email = _validate_email(email)
    _validate_password(password)
    if _get_user_with_hash(clean_email):
        raise AuthError("A user with this email address has already been registered")

    # Re-link to data restored from the old database: if a profile with this
    # email exists and isn't attached to a user yet, reuse its user_id so the
    # contacts/broadcasts/etc. owned by that id show up for the new login.
    new_id = str(uuid.uuid4())
    try:
        existing = run_sql(
            """
            SELECT p.user_id FROM public.profiles p
            WHERE lower(p.email) = lower(%s)
              AND NOT EXISTS (SELECT 1 FROM public.app_users u WHERE u.id = p.user_id)
            LIMIT 1
            """,
            [clean_email],
        )
        if existing and existing[0].get("user_id"):
            new_id = str(existing[0]["user_id"])
    except PgError:
        pass

    rows = run_sql(
        f"""
        INSERT INTO public.app_users (id, email, password_hash, full_name)
        VALUES (%s::uuid, %s, %s, %s)
        RETURNING {_USER_COLS}
        """,
        [new_id, clean_email, hash_password(password), (full_name or "").strip() or None],
    )
    user = _row_to_user(rows[0])

    run_sql(
        """
        INSERT INTO public.profiles (user_id, full_name, email)
        VALUES (%s::uuid, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET email = EXCLUDED.email
        """,
        [user.id, (full_name or "").strip(), clean_email],
    )
    return user


def _parse_ban_duration(value: Any) -> Optional[datetime]:
    if value in (None, "", "none"):
        return None
    m = re.match(r"^(\d+)([hms])$", str(value).strip())
    if not m:
        raise AuthError(f"Invalid ban_duration: {value}")
    amount, unit = int(m.group(1)), m.group(2)
    delta = {"h": timedelta(hours=amount), "m": timedelta(minutes=amount), "s": timedelta(seconds=amount)}[unit]
    return datetime.now(timezone.utc) + delta


def update_user(user_id: str, attrs: dict[str, Any]) -> AuthUser:
    user = get_user_by_id(user_id)
    if not user:
        raise AuthError("User not found", 404)

    sets: list[str] = []
    params: list[Any] = []
    if attrs.get("password"):
        sets.append("password_hash = %s")
        params.append(hash_password(_validate_password(str(attrs["password"]))))
    if attrs.get("email"):
        clean = _validate_email(str(attrs["email"]))
        other = _get_user_with_hash(clean)
        if other and str(other["id"]) != user.id:
            raise AuthError("A user with this email address has already been registered")
        sets.append("email = %s")
        params.append(clean)
    meta = attrs.get("user_metadata") or attrs.get("data") or {}
    if isinstance(meta, dict) and "full_name" in meta:
        sets.append("full_name = %s")
        params.append(meta.get("full_name"))
    if "ban_duration" in attrs:
        until = _parse_ban_duration(attrs["ban_duration"])
        sets.append("banned_until = %s")
        params.append(until)
        if until is not None:
            sets.append("token_version = token_version + 1")
    if attrs.get("revoke_sessions"):
        sets.append("token_version = token_version + 1")

    if not sets:
        return user
    sets.append("updated_at = NOW()")
    rows = run_sql(
        f"UPDATE public.app_users SET {', '.join(sets)} WHERE id = %s::uuid RETURNING {_USER_COLS}",
        params + [user_id],
    )
    updated = _row_to_user(rows[0])
    if attrs.get("email"):
        run_sql("UPDATE public.profiles SET email = %s WHERE user_id = %s::uuid", [updated.email, user_id])
    return updated


def list_users(page: int = 1, per_page: int = 50) -> list[AuthUser]:
    per_page = max(1, min(int(per_page), 1000))
    offset = max(0, (int(page) - 1) * per_page)
    rows = run_sql(
        f"SELECT {_USER_COLS} FROM public.app_users ORDER BY created_at LIMIT %s OFFSET %s",
        [per_page, offset],
    )
    return [_row_to_user(r) for r in rows]


# ---------------------------------------------------------------------------
# supabase-py compatible `client.auth.admin` namespace
# ---------------------------------------------------------------------------


@dataclass
class UserResponse:
    user: AuthUser


class AdminAuth:
    def create_user(self, attrs: dict[str, Any]) -> UserResponse:
        meta = attrs.get("user_metadata") or {}
        try:
            user = create_user(attrs.get("email", ""), attrs.get("password", ""), meta.get("full_name"))
        except AuthError as exc:
            raise Exception(exc.message) from exc
        return UserResponse(user=user)

    def update_user_by_id(self, user_id: str, attrs: dict[str, Any]) -> UserResponse:
        try:
            return UserResponse(user=update_user(user_id, attrs))
        except AuthError as exc:
            raise Exception(exc.message) from exc

    def get_user_by_id(self, user_id: str) -> UserResponse:
        user = get_user_by_id(user_id)
        if not user:
            raise Exception("User not found")
        return UserResponse(user=user)

    def list_users(self, page: int = 1, per_page: int = 50) -> list[AuthUser]:
        return list_users(page, per_page)


class AuthNamespace:
    admin = AdminAuth()
