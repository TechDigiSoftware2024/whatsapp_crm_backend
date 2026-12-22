"""Database client helpers.

The module keeps its historical name so routers can keep importing
`supabase_admin`, but it now returns a Postgres client (see services/pg.py)
connected through DATABASE_URL.
"""

from __future__ import annotations

from typing import Optional

from services.pg import PgClient, get_admin_client


def supabase_admin() -> PgClient:
    """Unscoped database client (server-side only, bypasses per-user scoping)."""
    return get_admin_client()


def scoped_client(user_id: str) -> PgClient:
    """Client limited to rows owned by `user_id` (replaces Supabase RLS)."""
    return PgClient(scope_user_id=user_id)


def count_outbound_messages(
    admin: PgClient,
    user_id: str,
    since_iso: Optional[str] = None,
) -> int:
    """Count outbound agent messages for a user via conversations join."""
    conv_res = (
        admin.table("conversations")
        .select("id")
        .eq("user_id", user_id)
        .execute()
    )
    ids = [c["id"] for c in (conv_res.data or []) if c.get("id")]
    if not ids:
        return 0

    query = (
        admin.table("messages")
        .select("*", count="exact")
        .in_("conversation_id", ids)
        .eq("sender_type", "agent")
    )
    if since_iso:
        query = query.gte("created_at", since_iso)
    res = query.limit(1).execute()
    return res.count or 0


def count_all_outbound_messages(
    admin: PgClient,
    since_iso: Optional[str] = None,
) -> int:
    """Count all agent messages across all admin users."""
    query = (
        admin.table("messages")
        .select("*", count="exact")
        .eq("sender_type", "agent")
    )
    if since_iso:
        query = query.gte("created_at", since_iso)
    res = query.limit(1).execute()
    return res.count or 0
