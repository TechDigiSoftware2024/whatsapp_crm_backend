"""Resolve or create CRM contact for an inbound WhatsApp message."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from services.pg import PgClient as Client

from services.phone_utils import normalize_phone, phones_match

logger = logging.getLogger(__name__)


def _maybe_update_contact_name(db: Client, contact: dict[str, Any], name: str) -> None:
    if not name or name == contact.get("name"):
        return
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.table("contacts").update({"name": name, "updated_at": now_iso}).eq("id", contact["id"]).execute()


def _canonicalize_contact_phone(db: Client, contact: dict[str, Any], sender_digits: str) -> None:
    if normalize_phone(contact.get("phone") or "") == sender_digits:
        return
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.table("contacts").update({"phone": sender_digits, "updated_at": now_iso}).eq("id", contact["id"]).execute()


def _find_broadcast_contact(
    db: Client,
    user_id: str,
    sender_digits: str,
) -> Optional[dict[str, Any]]:
    try:
        res = (
            db.table("broadcast_recipients")
            .select("contact_id, created_at, contact:contacts(id, user_id, phone, name), broadcasts!inner(user_id)")
            .eq("broadcasts.user_id", user_id)
            .not_.is_("contact_id", "null")
            .order("created_at", desc=True)
            .limit(100)
            .execute()
        )
    except Exception as exc:
        logger.error("[webhook] broadcast contact lookup failed: %s", exc)
        return None

    for row in res.data or []:
        contact = row.get("contact")
        if isinstance(contact, list):
            contact = contact[0] if contact else None
        if not contact or not contact.get("phone"):
            continue
        if phones_match(contact["phone"], sender_digits):
            return contact
    return None


def resolve_inbound_contact(
    db: Client,
    user_id: str,
    sender_phone: str,
    contact_name: str,
) -> Optional[dict[str, Any]]:
    sender_digits = normalize_phone(sender_phone)
    if not sender_digits:
        return None

    from_broadcast = _find_broadcast_contact(db, user_id, sender_digits)
    if from_broadcast:
        _maybe_update_contact_name(db, from_broadcast, contact_name)
        _canonicalize_contact_phone(db, from_broadcast, sender_digits)
        return {"contact": from_broadcast, "was_created": False}

    try:
        contacts_res = db.table("contacts").select("*").eq("user_id", user_id).execute()
        contacts = contacts_res.data or []
    except Exception as exc:
        logger.error("Error fetching contacts: %s", exc)
        return None

    existing = next(
        (c for c in contacts if phones_match(c.get("phone") or "", sender_digits)),
        None,
    )
    if existing:
        _maybe_update_contact_name(db, existing, contact_name)
        _canonicalize_contact_phone(db, existing, sender_digits)
        return {"contact": existing, "was_created": False}

    try:
        created = (
            db.table("contacts")
            .insert(
                {
                    "user_id": user_id,
                    "phone": sender_digits,
                    "name": contact_name or sender_digits,
                }
            )
            .execute()
        )
        if not created.data:
            return None
        return {"contact": created.data[0], "was_created": True}
    except Exception as exc:
        logger.error("Error creating contact: %s", exc)
        return None
