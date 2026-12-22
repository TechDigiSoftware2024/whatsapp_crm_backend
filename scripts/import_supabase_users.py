"""Copy logins from a restored Supabase dump (auth.users) into public.app_users.

Supabase stores bcrypt password hashes, which this backend verifies directly,
so users keep their old email + password. User ids are kept too, so all their
existing data stays linked. Users that already exist in app_users (same id or
same email) are skipped. Safe to run more than once.

Usage:
    python scripts/import_supabase_users.py            # import
    python scripts/import_supabase_users.py --dry-run  # only show what would happen
"""

from __future__ import annotations

import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from services.pg import PgError, run_sql  # noqa: E402


def main() -> None:
    dry_run = "--dry-run" in sys.argv

    found = run_sql(
        """
        SELECT EXISTS (
          SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'auth' AND c.relname = 'users'
        ) AS ok
        """
    )
    if not found[0]["ok"]:
        raise SystemExit(
            "auth.users not found — the dump was restored without the Supabase auth schema.\n"
            "Old passwords can't be recovered; create logins with scripts/seed_admin.py or the Super Admin panel."
        )

    try:
        rows = run_sql("SELECT to_jsonb(u) AS u FROM auth.users u")
    except PgError as exc:
        raise SystemExit(
            f"Cannot read auth.users: {exc.message}\n"
            "Run as the postgres superuser:\n"
            "  sudo -u postgres psql -p 5433 -d whatsapp_db -c "
            "\"GRANT USAGE ON SCHEMA auth TO whatsapp_user; GRANT SELECT ON auth.users TO whatsapp_user;\""
        ) from exc

    imported = skipped = no_password = 0
    for row in rows:
        u = row["u"] or {}
        email = (u.get("email") or "").strip().lower()
        pw_hash = u.get("encrypted_password") or ""
        if not email or u.get("deleted_at"):
            skipped += 1
            continue
        if not pw_hash.startswith("$2"):
            no_password += 1
            print(f"  no password (magic link / OAuth user): {email}")
            continue

        exists = run_sql(
            "SELECT 1 FROM public.app_users WHERE id = %s::uuid OR lower(email) = %s",
            [u["id"], email],
        )
        if exists:
            skipped += 1
            continue

        meta = u.get("raw_user_meta_data") or {}
        if dry_run:
            print(f"  would import: {email}")
        else:
            run_sql(
                """
                INSERT INTO public.app_users
                  (id, email, password_hash, full_name, banned_until, last_sign_in_at, created_at)
                VALUES (%s::uuid, %s, %s, %s, %s::timestamptz, %s::timestamptz, COALESCE(%s::timestamptz, NOW()))
                """,
                [
                    u["id"],
                    email,
                    pw_hash,
                    meta.get("full_name") if isinstance(meta, dict) else None,
                    u.get("banned_until"),
                    u.get("last_sign_in_at"),
                    u.get("created_at"),
                ],
            )
            print(f"  imported: {email}")
        imported += 1

    verb = "Would import" if dry_run else "Imported"
    print(f"\n{verb}: {imported}   Already present/skipped: {skipped}   Without password: {no_password}")
    if no_password:
        print("Users without a password need one set from the Super Admin panel (or scripts/seed_admin.py).")


if __name__ == "__main__":
    main()
