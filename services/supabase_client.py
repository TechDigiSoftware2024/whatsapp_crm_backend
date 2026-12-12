"""Supabase client helpers (service-role admin & user-scoped)."""

from __future__ import annotations

from typing import Optional
from supabase import Client, create_client

from config import get_settings

_admin_client: Optional[Client] = None


def supabase_admin() -> Client:
    """Lazy-initialized service-role Supabase client (bypasses RLS)."""
    global _admin_client
    if _admin_client is None:
        settings = get_settings()
        if not settings.supabase_url or not settings.supabase_service_role_key:
            raise RuntimeError(
                "Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY"
            )
        _admin_client = create_client(
            settings.supabase_url,
            settings.supabase_service_role_key,
        )
    return _admin_client


def supabase_for_token(access_token: str) -> Client:
    """Create a user-scoped Supabase client with the caller's JWT for RLS."""
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_anon_key:
        raise RuntimeError("Missing SUPABASE_URL or SUPABASE_ANON_KEY")
    client = create_client(settings.supabase_url, settings.supabase_anon_key)
    client.postgrest.auth(access_token)
    return client


def count_outbound_messages(
    admin: Client,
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
    admin: Client,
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
