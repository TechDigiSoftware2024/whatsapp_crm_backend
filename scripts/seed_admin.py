"""Seed / upsert the platform admin account using the Supabase service-role key.

Usage:
    python scripts/seed_admin.py

Environment variables (read from server/.env or root .env.local):
    SUPABASE_URL / NEXT_PUBLIC_SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY
    SEED_ADMIN_EMAIL     (default: arjunkhousi2003@gmail.com)
    SEED_ADMIN_PASSWORD  (default: Arjun@crm#12)
    SEED_ADMIN_NAME      (default: Arjun Khousi)
    SEED_ADMIN_ROLE      (default: super_admin)
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from services.supabase_client import supabase_admin  # noqa: E402


def _find_user_by_email(admin, email: str):
    page = 1
    per_page = 200
    target = email.lower()
    while page <= 20:
        users = admin.auth.admin.list_users(page=page, per_page=per_page)
        items = getattr(users, "users", users) or []
        for u in items:
            if (getattr(u, "email", "") or "").lower() == target:
                return u
        if len(items) < per_page:
            return None
        page += 1
    return None


def main() -> None:
    email = os.getenv("SEED_ADMIN_EMAIL") or "arjunkhousi2003@gmail.com"
    password = os.getenv("SEED_ADMIN_PASSWORD") or "Arjun@crm#12"
    full_name = os.getenv("SEED_ADMIN_NAME") or "Arjun Khousi"
    role = os.getenv("SEED_ADMIN_ROLE") or "super_admin"

    admin = supabase_admin()
    print(f"Seeding {role}: {email}")

    user = _find_user_by_email(admin, email)
    if user:
        print(f"User exists ({user.id}) — updating password and confirming email")
        res = admin.auth.admin.update_user_by_id(
            user.id,
            {
                "password": password,
                "email_confirm": True,
                "user_metadata": {"full_name": full_name},
                "ban_duration": "none",
            },
        )
        user = res.user
    else:
        print("Creating new user...")
        res = admin.auth.admin.create_user(
            {
                "email": email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {"full_name": full_name},
            }
        )
        user = res.user

    if not user:
        raise RuntimeError("No user returned by Supabase Auth Admin API")

    time.sleep(0.5)

    try:
        admin.table("profiles").upsert(
            {
                "user_id": user.id,
                "email": email,
                "full_name": full_name,
                "role": role,
            },
            on_conflict="user_id",
        ).execute()
    except Exception:
        admin.table("profiles").update(
            {"role": role, "full_name": full_name, "email": email}
        ).eq("user_id", user.id).execute()

    if role == "admin":
        try:
            admin.table("admins").upsert(
                {
                    "user_id": user.id,
                    "email": email,
                    "full_name": full_name,
                    "business_name": "Default Business",
                    "is_active": True,
                },
                on_conflict="user_id",
            ).execute()
        except Exception as exc:
            print(f"Warning: admins table upsert skipped: {exc}")

    print("Done:")
    print(f"  Email:   {email}")
    print(f"  Role:    {role}")
    print(f"  User ID: {user.id}")


if __name__ == "__main__":
    main()
