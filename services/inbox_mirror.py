"""Persist outbound WhatsApp messages (e.g. broadcasts) into the inbox thread."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from services.pg import PgClient as Client

logger = logging.getLogger(__name__)


def _find_or_create_conversation(
    supabase: Client,
    user_id: str,
    contact_id: str,
) -> Optional[str]:
    try:
        existing = (
            supabase.table("conversations")
            .select("id")
            .eq("user_id", user_id)
            .eq("contact_id", contact_id)
            .order("created_at", desc=False)
            .limit(1)
            .execute()
        )
        if existing.data:
            return existing.data[0]["id"]
    except Exception as exc:
        logger.error("[inbox-mirror] conversation lookup failed: %s", exc)
        return None

    try:
        created = (
            supabase.table("conversations")
            .insert({"user_id": user_id, "contact_id": contact_id})
            .execute()
        )
        if created.data:
            return created.data[0]["id"]
    except Exception:
        try:
            retry = (
                supabase.table("conversations")
                .select("id")
                .eq("user_id", user_id)
                .eq("contact_id", contact_id)
                .order("created_at", desc=False)
                .limit(1)
                .execute()
            )
            if retry.data:
                return retry.data[0]["id"]
        except Exception as exc:
            logger.error("[inbox-mirror] conversation create failed: %s", exc)
    return None


def mirror_outbound_to_inbox(
    supabase: Client,
    *,
    user_id: str,
    contact_id: str,
    content_type: str,
    whatsapp_message_id: str,
    content_text: Optional[str] = None,
    template_name: Optional[str] = None,
    created_at: Optional[str] = None,
) -> None:
    conversation_id = _find_or_create_conversation(supabase, user_id, contact_id)
    if not conversation_id:
        return

    existing = (
        supabase.table("messages")
        .select("id")
        .eq("message_id", whatsapp_message_id)
        .limit(1)
        .execute()
    )
    if existing.data:
        return

    preview = (
        (content_text or "").strip()
        or template_name
        or f"[{content_type}]"
    )
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    ts = created_at or now_iso

    try:
        supabase.table("messages").insert(
            {
                "conversation_id": conversation_id,
                "sender_type": "agent",
                "content_type": content_type,
                "content_text": content_text,
                "template_name": template_name,
                "message_id": whatsapp_message_id,
                "status": "sent",
                "created_at": ts,
            }
        ).execute()
    except Exception as exc:
        if "23505" in str(exc):
            return
        logger.error("[inbox-mirror] message insert failed: %s", exc)
        return

    try:
        conv_res = (
            supabase.table("conversations")
            .select("last_message_at")
            .eq("id", conversation_id)
            .limit(1)
            .execute()
        )
        conv_row = conv_res.data[0] if conv_res.data else None
        last_at = conv_row.get("last_message_at") if conv_row else None
        should_advance = not last_at or ts >= last_at
        patch: dict[str, object] = {"updated_at": now_iso}
        if should_advance:
            patch["last_message_text"] = preview
            patch["last_message_at"] = ts
        supabase.table("conversations").update(patch).eq("id", conversation_id).execute()
    except Exception as exc:
        logger.error("[inbox-mirror] conversation update failed: %s", exc)
