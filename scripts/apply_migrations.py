"""Apply SQL files in server/migrations/ to DATABASE_URL (in name order).

Usage:
    python scripts/apply_migrations.py            # all files
    python scripts/apply_migrations.py 021        # files whose name starts with 021
"""

from __future__ import annotations

import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import psycopg2  # noqa: E402

from config import get_settings  # noqa: E402


def main() -> None:
    dsn = get_settings().database_url
    if not dsn:
        raise SystemExit("DATABASE_URL is not set in server/.env")

    prefix = sys.argv[1] if len(sys.argv) > 1 else ""
    files = sorted(p for p in (SERVER_DIR / "migrations").glob("*.sql") if p.name.startswith(prefix))
    if not files:
        raise SystemExit("No migration files matched")

    conn = psycopg2.connect(dsn)
    try:
        for path in files:
            print(f"Applying {path.name} ...")
            with conn, conn.cursor() as cur:
                cur.execute(path.read_text(encoding="utf-8"))
            print("  ok")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
