"""Create or update a login account (default role: super_admin).

Usage:
    python scripts/seed_admin.py

Environment variables (server/.env):
    DATABASE_URL
    SEED_ADMIN_EMAIL       (required)
    SEED_ADMIN_PASSWORD    (required, min 8 characters)
    SEED_ADMIN_NAME        (default: Admin)
    SEED_ADMIN_ROLE        (default: super_admin; one of user/admin/super_admin)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import config  # noqa: E402,F401  (loads server/.env)
from services.auth_service import AuthError, create_user, update_user  # noqa: E402
from services.pg import run_sql  # noqa: E402


def main() -> None:
    email = (os.getenv("SEED_ADMIN_EMAIL") or "").strip().lower()
    password = os.getenv("SEED_ADMIN_PASSWORD") or ""
    full_name = (os.getenv("SEED_ADMIN_NAME") or "Admin").strip()
    role = (os.getenv("SEED_ADMIN_ROLE") or "super_admin").strip()

    if not email or not password:
        raise SystemExit("Set SEED_ADMIN_EMAIL and SEED_ADMIN_PASSWORD in server/.env first")
    if role not in ("user", "admin", "super_admin"):
        raise SystemExit("SEED_ADMIN_ROLE must be user, admin or super_admin")

    existing = run_sql("SELECT id FROM public.app_users WHERE lower(email) = lower(%s)", [email])
    try:
        if existing:
            user_id = str(existing[0]["id"])
            print(f"User exists ({user_id}) - updating password and re-enabling")
            user = update_user(
                user_id,
                {"password": password, "user_metadata": {"full_name": full_name}, "ban_duration": "none"},
            )
        else:
            print("Creating new user...")
            user = create_user(email, password, full_name)
    except AuthError as exc:
        raise SystemExit(f"Error: {exc.message}") from exc

    run_sql(
        """
        INSERT INTO public.profiles (user_id, email, full_name, role)
        VALUES (%s::uuid, %s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE
          SET email = EXCLUDED.email, full_name = EXCLUDED.full_name, role = EXCLUDED.role
        """,
        [user.id, email, full_name, role],
    )

    if role == "admin":
        run_sql(
            """
            INSERT INTO public.admins (user_id, email, full_name, business_name, is_active)
            VALUES (%s::uuid, %s, %s, 'Default Business', true)
            ON CONFLICT (user_id) DO UPDATE SET is_active = true
            """,
            [user.id, email, full_name],
        )

    print("Done:")
    print(f"  Email:   {email}")
    print(f"  Role:    {role}")
    print(f"  User ID: {user.id}")


if __name__ == "__main__":
    main()
