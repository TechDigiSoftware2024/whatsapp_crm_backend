"""WhatsApp API routes: config, profile, send, react, broadcast, templates, media, webhook."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from config import get_settings
from deps import AuthContext, get_current_user
from services.ai_chatbot import handle_inbound_ai_auto_reply
from services.automations_engine import run_automations_for_trigger
from services.encryption import decrypt, encrypt, is_legacy_format
from services.flows_engine import dispatch_inbound_to_flows
from services.inbox_mirror import mirror_outbound_to_inbox
from services.message_quota import assert_can_send
from services.meta_api import (
    META_API_BASE,
    create_meta_template,
    delete_meta_template,
    download_media,
    get_business_profile,
    get_media_url,
    list_meta_templates,
    send_image_message,
    send_reaction_message,
    send_template_message,
    send_text_message,
    update_business_profile,
    verify_phone_number,
)
from services.outbound_media import (
    attach_whatsapp_media_id,
    is_unusable_media_error,
    mime_types_for_header,
    whatsapp_media_id_from_url,
)
from services.phone_utils import (
    is_recipient_not_allowed_error,
    is_valid_e164,
    normalize_phone,
    phone_variants,
    sanitize_phone_for_meta,
)
from services.rate_limit import RATE_LIMITS, check_rate_limit, rate_limit_response
from services.resolve_inbound_contact import resolve_inbound_contact
from services.supabase_client import supabase_admin
from services.template_header_sample import is_http_url, resolve_header_sample_handle
from services.template_utils import (
    explain_template_create_error,
    format_meta_status_error,
    is_valid_template_media_url,
    normalize_media_header_type,
)
from services.webhook_signature import verify_meta_webhook_signature

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ============================================================
# /api/whatsapp/config
# ============================================================


@router.get("/config")
async def get_config(auth: AuthContext = Depends(get_current_user)):
    try:
        res = (
            auth.supabase.table("whatsapp_config")
            .select("phone_number_id, waba_id, access_token, status")
            .eq("user_id", auth.user_id)
            .limit(1)
            .execute()
        )
        config = res.data[0] if res.data else None
    except Exception as exc:
        logger.error("Error fetching whatsapp_config: %s", exc)
        return {
            "connected": False,
            "reason": "db_error",
            "message": "Failed to fetch configuration",
        }

    if not config:
        return {
            "connected": False,
            "reason": "no_config",
            "message": "No WhatsApp configuration saved yet. Fill in the form and click Save Configuration.",
        }

    try:
        access_token = decrypt(config["access_token"])
    except Exception as exc:
        logger.error("[whatsapp/config GET] Token decryption failed: %s", exc)
        return {
            "connected": False,
            "reason": "token_corrupted",
            "needs_reset": True,
            "message": (
                "The stored access token cannot be decrypted with the current ENCRYPTION_KEY. "
                'Click "Reset Configuration" below, then re-save.'
            ),
        }

    try:
        phone_info = await verify_phone_number(
            phone_number_id=config["phone_number_id"],
            access_token=access_token,
        )
        settings = get_settings()
        return {
            "connected": True,
            "phone_info": phone_info,
            "phone_number_id": config["phone_number_id"],
            "waba_configured": bool(config.get("waba_id")),
            "webhook_url": f"{settings.site_url}/api/whatsapp/webhook",
            "webhook_ready": bool(settings.meta_app_secret),
        }
    except Exception as exc:
        logger.error("[whatsapp/config GET] Meta API verification failed: %s", exc)
        return {
            "connected": False,
            "reason": "meta_api_error",
            "message": f"Meta API rejected the credentials: {exc}",
        }


@router.post("/config")
async def save_config(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    phone_number_id = body.get("phone_number_id")
    waba_id = body.get("waba_id")
    access_token = body.get("access_token")
    verify_token = body.get("verify_token")

    if not access_token or not phone_number_id:
        return JSONResponse(
            {"error": "access_token and phone_number_id are required"},
            status_code=400,
        )
    if not (isinstance(waba_id, str) and waba_id.strip()):
        return JSONResponse(
            {
                "error": (
                    "WhatsApp Business Account ID (WABA ID) is required for template sync "
                    "and broadcasts. Find it in Meta → WhatsApp → API Setup."
                )
            },
            status_code=400,
        )

    claimed = (
        supabase_admin()
        .table("whatsapp_config")
        .select("user_id")
        .eq("phone_number_id", phone_number_id)
        .neq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if claimed.data:
        return JSONResponse(
            {
                "error": (
                    "This WhatsApp phone number is already linked to another account on this "
                    "instance. Each phone number can only be connected to one wacrm user."
                )
            },
            status_code=409,
        )

    try:
        phone_info = await verify_phone_number(
            phone_number_id=phone_number_id,
            access_token=access_token,
        )
    except Exception as exc:
        return JSONResponse({"error": f"Meta API error: {exc}"}, status_code=400)

    try:
        enc_access = encrypt(access_token)
        enc_verify = encrypt(verify_token) if verify_token else None
    except Exception:
        return JSONResponse(
            {
                "error": (
                    "Failed to encrypt token. Check that ENCRYPTION_KEY is a valid "
                    "64-character hex string in your environment variables."
                )
            },
            status_code=500,
        )

    existing = (
        auth.supabase.table("whatsapp_config")
        .select("id")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    now_iso = _now_iso()
    if existing.data:
        auth.supabase.table("whatsapp_config").update(
            {
                "phone_number_id": phone_number_id,
                "waba_id": waba_id or None,
                "access_token": enc_access,
                "verify_token": enc_verify,
                "status": "connected",
                "connected_at": now_iso,
                "updated_at": now_iso,
            }
        ).eq("user_id", auth.user_id).execute()
    else:
        auth.supabase.table("whatsapp_config").insert(
            {
                "user_id": auth.user_id,
                "phone_number_id": phone_number_id,
                "waba_id": waba_id or None,
                "access_token": enc_access,
                "verify_token": enc_verify,
                "status": "connected",
                "connected_at": now_iso,
            }
        ).execute()

    return {"success": True, "phone_info": phone_info}


@router.delete("/config")
async def delete_config(auth: AuthContext = Depends(get_current_user)):
    auth.supabase.table("whatsapp_config").delete().eq("user_id", auth.user_id).execute()
    return {"success": True}


# ============================================================
# /api/whatsapp/profile
# ============================================================


@router.get("/profile")
async def get_profile(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("whatsapp_config")
        .select("phone_number_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config or not config.get("phone_number_id") or not config.get("access_token"):
        return JSONResponse({"error": "WhatsApp not configured"}, status_code=400)
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse({"error": "Token corrupted"}, status_code=500)
    try:
        return await get_business_profile(
            phone_number_id=config["phone_number_id"],
            access_token=access_token,
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/profile")
async def save_profile(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    res = (
        auth.supabase.table("whatsapp_config")
        .select("phone_number_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config or not config.get("phone_number_id") or not config.get("access_token"):
        return JSONResponse({"error": "WhatsApp not configured"}, status_code=400)
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse({"error": "Token corrupted"}, status_code=500)
    try:
        await update_business_profile(
            phone_number_id=config["phone_number_id"],
            access_token=access_token,
            about=body.get("about"),
            address=body.get("address"),
            description=body.get("description"),
            email=body.get("email"),
            websites=body.get("websites"),
            vertical=body.get("vertical"),
        )
        return {"success": True}
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


# ============================================================
# /api/whatsapp/send
# ============================================================


@router.post("/send")
async def send_message(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    limit = check_rate_limit(f"send:{auth.user_id}", RATE_LIMITS["send"])
    if not limit.success:
        return rate_limit_response(limit)

    quota_block = assert_can_send(supabase_admin(), auth.user_id, 1)
    if quota_block:
        return JSONResponse(quota_block["body"], status_code=quota_block["status"])

    body = await request.json()
    conversation_id = body.get("conversation_id")
    message_type = body.get("message_type")
    content_text = body.get("content_text")
    media_url = body.get("media_url")
    template_name = body.get("template_name")
    template_params = body.get("template_params")
    template_language = body.get("template_language")
    header_media_url = body.get("header_media_url")
    reply_to_message_id = body.get("reply_to_message_id")

    if not conversation_id or not message_type:
        return JSONResponse(
            {"error": "conversation_id and message_type are required"},
            status_code=400,
        )
    if message_type == "text" and not content_text:
        return JSONResponse(
            {"error": "content_text is required for text messages"}, status_code=400
        )
    if message_type == "template" and not template_name:
        return JSONResponse(
            {"error": "template_name is required for template messages"},
            status_code=400,
        )

    image_url = ""
    if message_type == "image":
        image_url = media_url.strip() if isinstance(media_url, str) else ""
        if not image_url or not is_valid_template_media_url(image_url):
            return JSONResponse(
                {"error": "A public HTTPS image URL is required for image messages"},
                status_code=400,
            )

    conv_res = (
        auth.supabase.table("conversations")
        .select("*, contact:contacts(*)")
        .eq("id", conversation_id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    conversation = conv_res.data[0] if conv_res.data else None
    if not conversation:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)

    contact = conversation.get("contact")
    if isinstance(contact, list):
        contact = contact[0] if contact else None
    if not contact or not contact.get("phone"):
        return JSONResponse({"error": "Contact phone number not found"}, status_code=400)

    sanitized_phone = sanitize_phone_for_meta(contact["phone"])
    if not is_valid_e164(sanitized_phone):
        return JSONResponse({"error": "Invalid phone number format"}, status_code=400)

    cfg_res = (
        auth.supabase.table("whatsapp_config")
        .select("*")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = cfg_res.data[0] if cfg_res.data else None
    if not config:
        return JSONResponse(
            {"error": "WhatsApp not configured. Please set up your WhatsApp integration first."},
            status_code=400,
        )

    access_token = decrypt(config["access_token"])
    if is_legacy_format(config["access_token"]):
        try:
            auth.supabase.table("whatsapp_config").update(
                {"access_token": encrypt(access_token)}
            ).eq("id", config["id"]).execute()
        except Exception:
            pass

    context_message_id: Optional[str] = None
    if reply_to_message_id:
        parent_res = (
            auth.supabase.table("messages")
            .select("message_id, conversation_id")
            .eq("id", reply_to_message_id)
            .eq("conversation_id", conversation_id)
            .limit(1)
            .execute()
        )
        parent = parent_res.data[0] if parent_res.data else None
        if not parent:
            return JSONResponse(
                {"error": "reply_to_message_id not found in this conversation"},
                status_code=400,
            )
        context_message_id = parent.get("message_id")

    resolved_lang = "en_US"
    template_category: Optional[str] = None
    template_header_media: Optional[dict[str, Any]] = None

    if message_type == "template":
        tq = (
            auth.supabase.table("message_templates")
            .select("header_type, header_content, language, category")
            .eq("user_id", auth.user_id)
            .eq("name", template_name)
        )
        if isinstance(template_language, str) and template_language:
            tq = tq.eq("language", template_language)
        t_rows = tq.order("updated_at", desc=True).limit(1).execute().data or []
        t_row = t_rows[0] if t_rows else None
        template_category = t_row.get("category") if t_row else None
        resolved_lang = (
            (template_language if isinstance(template_language, str) and template_language else None)
            or (t_row.get("language") if t_row else None)
            or "en_US"
        )
        saved_header_url = (
            t_row.get("header_content", "").strip()
            if t_row and isinstance(t_row.get("header_content"), str)
            else ""
        )
        chosen_media = (
            header_media_url.strip()
            if isinstance(header_media_url, str) and header_media_url.strip()
            else (
                media_url.strip()
                if isinstance(media_url, str) and media_url.strip()
                else saved_header_url
            )
        )
        h_type = normalize_media_header_type(t_row.get("header_type") if t_row else None)
        if h_type:
            if not chosen_media or not is_valid_template_media_url(chosen_media):
                return JSONResponse(
                    {"error": f'Template "{template_name}" requires a public HTTPS {h_type} URL.'},
                    status_code=400,
                )
            try:
                template_header_media = await attach_whatsapp_media_id(
                    {"type": h_type, "url": chosen_media},
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    allowed=mime_types_for_header(h_type),
                )
            except Exception as err:
                return JSONResponse({"error": str(err)}, status_code=400)

    image_media_id: Optional[str] = None
    if message_type == "image" and image_url:
        try:
            image_media_id = await whatsapp_media_id_from_url(
                url=image_url,
                phone_number_id=config["phone_number_id"],
                access_token=access_token,
                allowed=["image/jpeg", "image/png", "image/webp"],
            )
        except Exception as err:
            if is_unusable_media_error(str(err)):
                return JSONResponse({"error": str(err)}, status_code=400)
            logger.warning("[whatsapp/send] image upload failed, sending by link: %s", err)

    # Soft idempotency (8s window)
    dedupe_text = content_text.strip() if isinstance(content_text, str) and content_text.strip() else None
    if dedupe_text or message_type == "image":
        since = (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat().replace("+00:00", "Z")
        rq = (
            auth.supabase.table("messages")
            .select("id, message_id, status, content_text, content_type, template_name, media_url, created_at")
            .eq("conversation_id", conversation_id)
            .eq("sender_type", "agent")
            .eq("content_type", message_type)
            .gte("created_at", since)
            .order("created_at", desc=True)
            .limit(5)
        )
        if message_type == "template" and template_name:
            rq = rq.eq("template_name", template_name)
        if message_type == "image" and image_url:
            rq = rq.eq("media_url", image_url)
        recent = rq.execute().data or []
        dup = next(
            (
                row
                for row in recent
                if (row.get("media_url") == image_url if message_type == "image" else (row.get("content_text") or "").strip() == dedupe_text)
            ),
            None,
        )
        if dup:
            return {"success": True, "message": dup, "deduped": True}

    wa_message_id = ""
    working_phone = sanitized_phone
    last_error: Optional[Exception] = None
    for variant in phone_variants(sanitized_phone):
        try:
            if message_type == "template":
                r = await send_template_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=variant,
                    template_name=template_name,
                    language=resolved_lang,
                    params=template_params or [],
                    header_media=template_header_media,
                    context_message_id=context_message_id,
                    category=template_category,
                )
            elif message_type == "image":
                r = await send_image_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=variant,
                    image_url=image_url,
                    media_id=image_media_id,
                    caption=content_text,
                    context_message_id=context_message_id,
                )
            else:
                r = await send_text_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=variant,
                    text=content_text,
                    context_message_id=context_message_id,
                )
            wa_message_id = r["messageId"]
            working_phone = variant
            last_error = None
            break
        except Exception as err:
            if not is_recipient_not_allowed_error(str(err)):
                return JSONResponse({"error": f"Meta API error: {err}"}, status_code=502)
            last_error = err

    if last_error:
        return JSONResponse({"error": f"Meta API error: {last_error}"}, status_code=502)

    if working_phone != sanitized_phone:
        auth.supabase.table("contacts").update({"phone": working_phone}).eq("id", contact["id"]).execute()

    msg_res = (
        auth.supabase.table("messages")
        .insert(
            {
                "conversation_id": conversation_id,
                "sender_type": "agent",
                "content_type": message_type,
                "content_text": content_text or None,
                "media_url": media_url or (template_header_media["url"] if template_header_media else None),
                "template_name": template_name or None,
                "message_id": wa_message_id,
                "status": "sent",
                "reply_to_message_id": reply_to_message_id or None,
            }
        )
        .execute()
    )
    if not msg_res.data:
        return JSONResponse(
            {"error": "Message sent to Meta but failed to save to DB"}, status_code=500
        )
    msg_record = msg_res.data[0]

    now_iso = _now_iso()
    auth.supabase.table("conversations").update(
        {
            "last_message_text": content_text or f"[{message_type}]",
            "last_message_at": now_iso,
            "updated_at": now_iso,
        }
    ).eq("id", conversation_id).execute()

    try:
        supabase_admin().table("flow_runs").update(
            {"status": "paused_by_agent", "ended_at": now_iso, "end_reason": "agent_replied"}
        ).eq("user_id", auth.user_id).eq("contact_id", contact["id"]).eq("status", "active").execute()
    except Exception as exc:
        logger.error("[flows] pause-on-agent-send failed: %s", exc)

    return {
        "success": True,
        "message": msg_record,
        "message_id": msg_record["id"],
        "whatsapp_message_id": wa_message_id,
    }


# ============================================================
# /api/whatsapp/react
# ============================================================


@router.post("/react")
async def react_to_message(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    limit = check_rate_limit(f"react:{auth.user_id}", RATE_LIMITS["react"])
    if not limit.success:
        return rate_limit_response(limit)

    body = await request.json()
    message_id = body.get("message_id")
    emoji = body.get("emoji")
    if not message_id or not isinstance(emoji, str):
        return JSONResponse(
            {"error": "message_id and emoji are required"}, status_code=400
        )

    msg_res = (
        auth.supabase.table("messages")
        .select("id, message_id, conversation_id")
        .eq("id", message_id)
        .limit(1)
        .execute()
    )
    target = msg_res.data[0] if msg_res.data else None
    if not target:
        return JSONResponse({"error": "Message not found"}, status_code=404)
    if not target.get("message_id"):
        return JSONResponse(
            {"error": "Cannot react to a message that has not been sent to WhatsApp"},
            status_code=400,
        )

    conv_res = (
        auth.supabase.table("conversations")
        .select("id, user_id, contact:contacts(phone)")
        .eq("id", target["conversation_id"])
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    conv = conv_res.data[0] if conv_res.data else None
    if not conv:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    contact = conv.get("contact")
    if isinstance(contact, list):
        contact = contact[0] if contact else None
    if not contact or not contact.get("phone"):
        return JSONResponse({"error": "Contact phone number not found"}, status_code=400)

    cfg_res = (
        auth.supabase.table("whatsapp_config")
        .select("phone_number_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = cfg_res.data[0] if cfg_res.data else None
    if not config:
        return JSONResponse({"error": "WhatsApp not configured."}, status_code=400)

    access_token = decrypt(config["access_token"])
    try:
        await send_reaction_message(
            phone_number_id=config["phone_number_id"],
            access_token=access_token,
            to=sanitize_phone_for_meta(contact["phone"]),
            target_message_id=target["message_id"],
            emoji=emoji,
        )
    except Exception as err:
        return JSONResponse({"error": f"Meta API error: {err}"}, status_code=502)

    if emoji == "":
        auth.supabase.table("message_reactions").delete().eq(
            "message_id", target["id"]
        ).eq("actor_type", "agent").eq("actor_id", auth.user_id).execute()
    else:
        auth.supabase.table("message_reactions").upsert(
            {
                "message_id": target["id"],
                "conversation_id": target["conversation_id"],
                "actor_type": "agent",
                "actor_id": auth.user_id,
                "emoji": emoji,
            },
            on_conflict="message_id,actor_type,actor_id",
        ).execute()

    return {"success": True}


# ============================================================
# /api/whatsapp/broadcast
# ============================================================


@router.post("/broadcast")
async def send_broadcast(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    broadcast_id = body.get("broadcast_id")
    new_recipients = body.get("recipients")
    phone_numbers = body.get("phone_numbers")
    template_name = body.get("template_name")
    template_language = body.get("template_language")
    template_params = body.get("template_params")
    header_media_url = body.get("header_media_url")
    header_media_type = body.get("header_media_type")

    if broadcast_id:
        camp = (
            auth.supabase.table("broadcasts")
            .select("id")
            .eq("id", broadcast_id)
            .eq("user_id", auth.user_id)
            .limit(1)
            .execute()
        )
        if not camp.data:
            return JSONResponse({"error": "Broadcast not found"}, status_code=404)
        lim = check_rate_limit(
            f"broadcast:batch:{auth.user_id}:{broadcast_id}",
            RATE_LIMITS["broadcast_batch"],
        )
        if not lim.success:
            return rate_limit_response(lim)
    else:
        lim = check_rate_limit(
            f"broadcast:start:{auth.user_id}", RATE_LIMITS["broadcast_start"]
        )
        if not lim.success:
            return rate_limit_response(lim)

    if isinstance(new_recipients, list) and len(new_recipients) > 0:
        recipients = new_recipients
    elif isinstance(phone_numbers, list) and len(phone_numbers) > 0:
        shared = template_params if isinstance(template_params, list) else []
        recipients = [{"phone": p, "params": shared} for p in phone_numbers]
    else:
        return JSONResponse(
            {"error": "Provide either `recipients` (preferred) or `phone_numbers` — must be a non-empty array"},
            status_code=400,
        )

    quota_block = assert_can_send(supabase_admin(), auth.user_id, len(recipients))
    if quota_block:
        return JSONResponse(quota_block["body"], status_code=quota_block["status"])

    if not template_name:
        return JSONResponse({"error": "template_name is required"}, status_code=400)

    h_type = normalize_media_header_type(
        header_media_type if isinstance(header_media_type, str) else None
    )
    header_media: Optional[dict[str, Any]] = None
    if h_type:
        if not isinstance(header_media_url, str) or not is_valid_template_media_url(header_media_url):
            return JSONResponse(
                {"error": f"This template requires a public HTTPS {h_type} URL in the header."},
                status_code=400,
            )
        header_media = {"type": h_type, "url": header_media_url.strip()}

    cfg_res = (
        auth.supabase.table("whatsapp_config")
        .select("*")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = cfg_res.data[0] if cfg_res.data else None
    if not config:
        return JSONResponse(
            {"error": "WhatsApp not configured. Please set up your WhatsApp integration first."},
            status_code=400,
        )
    access_token = decrypt(config["access_token"])

    if header_media:
        try:
            header_media = await attach_whatsapp_media_id(
                header_media,
                phone_number_id=config["phone_number_id"],
                access_token=access_token,
                allowed=mime_types_for_header(header_media["type"]),
            )
        except Exception as err:
            return JSONResponse({"error": str(err)}, status_code=400)

    tq = (
        auth.supabase.table("message_templates")
        .select("category")
        .eq("user_id", auth.user_id)
        .eq("name", template_name)
    )
    if isinstance(template_language, str) and template_language:
        tq = tq.eq("language", template_language)
    t_rows = tq.order("updated_at", desc=True).limit(1).execute().data or []
    template_category = t_rows[0].get("category") if t_rows else None

    results: list[dict[str, Any]] = []
    sent_count = 0
    failed_count = 0

    for rec in recipients:
        phone = rec.get("phone", "")
        sanitized = sanitize_phone_for_meta(phone)
        if not is_valid_e164(sanitized):
            results.append({"phone": phone, "status": "failed", "error": "Invalid phone number format"})
            failed_count += 1
            continue

        sent_msg_id: Optional[str] = None
        last_err: Optional[str] = None
        for variant in phone_variants(sanitized):
            try:
                r = await send_template_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=variant,
                    template_name=template_name,
                    language=template_language or "en_US",
                    params=rec.get("params") or [],
                    header_media=header_media,
                    category=template_category,
                )
                sent_msg_id = r["messageId"]
                last_err = None
                break
            except Exception as err:
                err_msg = str(err)
                last_err = err_msg
                if not is_recipient_not_allowed_error(err_msg):
                    break

        if sent_msg_id:
            results.append(
                {"phone": phone, "status": "sent", "whatsapp_message_id": sent_msg_id}
            )
            sent_count += 1
            if rec.get("contact_id"):
                try:
                    mirror_outbound_to_inbox(
                        auth.supabase,
                        user_id=auth.user_id,
                        contact_id=rec["contact_id"],
                        content_type="template",
                        content_text=rec.get("content_text"),
                        template_name=template_name,
                        whatsapp_message_id=sent_msg_id,
                    )
                except Exception as exc:
                    logger.error("[broadcast] inbox mirror failed: %s", exc)
        else:
            results.append(
                {"phone": phone, "status": "failed", "error": last_err or "Unknown error"}
            )
            failed_count += 1

    return {
        "success": True,
        "total": len(recipients),
        "sent": sent_count,
        "failed": failed_count,
        "results": results,
    }


# ============================================================
# /api/whatsapp/templates & /api/whatsapp/templates/sync
# ============================================================


@router.get("/templates")
async def get_templates(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("whatsapp_config")
        .select("waba_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config or not config.get("waba_id") or not config.get("access_token"):
        return JSONResponse(
            {"error": "WhatsApp not configured or WABA ID missing"}, status_code=400
        )
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse({"error": "Token corrupted"}, status_code=500)
    try:
        templates = await list_meta_templates(
            waba_id=config["waba_id"], access_token=access_token
        )
        return {"templates": templates}
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/templates")
async def create_template(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    name = body.get("name")
    language = body.get("language")
    category = body.get("category")
    components = body.get("components")
    allow_category_change = body.get("allowCategoryChange", True)

    if not name or not language or not category or not components:
        return JSONResponse(
            {"error": "Missing required fields: name, language, category, components"},
            status_code=400,
        )

    res = (
        auth.supabase.table("whatsapp_config")
        .select("waba_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config or not config.get("waba_id") or not config.get("access_token"):
        return JSONResponse(
            {"error": "WhatsApp not configured or WABA ID missing"}, status_code=400
        )
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse({"error": "Token corrupted"}, status_code=500)

    meta_category = str(category).upper()
    if meta_category not in ("MARKETING", "UTILITY", "AUTHENTICATION"):
        return JSONResponse(
            {"error": "category must be MARKETING, UTILITY, or AUTHENTICATION"},
            status_code=400,
        )
    if not isinstance(components, list):
        return JSONResponse({"error": "components must be an array"}, status_code=400)

    header_media_url: Optional[str] = None
    meta_components: list[dict[str, Any]] = []
    for comp in components:
        ctype = str(comp.get("type", "")).upper()
        fmt = str(comp.get("format", "")).upper()
        example = comp.get("example") or {}
        handles = example.get("header_handle") if isinstance(example, dict) else None
        sample = handles[0] if isinstance(handles, list) and handles else None

        if ctype == "HEADER" and fmt in ("IMAGE", "VIDEO", "DOCUMENT") and is_http_url(sample):
            header_media_url = sample.strip()
            try:
                handle = await resolve_header_sample_handle(
                    url=header_media_url, fmt=fmt, access_token=access_token
                )
                meta_components.append({**comp, "example": {"header_handle": [handle]}})
            except Exception as err:
                return JSONResponse(
                    {"error": f"Header sample upload failed: {err}"}, status_code=400
                )
            continue
        meta_components.append(comp)

    try:
        result = await create_meta_template(
            waba_id=config["waba_id"],
            access_token=access_token,
            name=name,
            language=language,
            category=meta_category,
            components=meta_components,
            allow_category_change=bool(allow_category_change),
        )
    except Exception as err:
        return JSONResponse(
            {"error": explain_template_create_error(str(err), meta_components)},
            status_code=400,
        )

    local_category = (
        "Utility"
        if meta_category == "UTILITY"
        else ("Authentication" if meta_category == "AUTHENTICATION" else "Marketing")
    )
    body_comp = next((c for c in components if str(c.get("type", "")).upper() == "BODY"), None)
    header_comp = next((c for c in components if str(c.get("type", "")).upper() == "HEADER"), None)
    footer_comp = next((c for c in components if str(c.get("type", "")).upper() == "FOOTER"), None)
    buttons_comp = next((c for c in components if str(c.get("type", "")).upper() == "BUTTONS"), None)

    existing = (
        auth.supabase.table("message_templates")
        .select("id")
        .eq("user_id", auth.user_id)
        .eq("name", name)
        .eq("language", language)
        .limit(1)
        .execute()
    )
    row = {
        "user_id": auth.user_id,
        "name": name,
        "category": local_category,
        "language": language,
        "body_text": (body_comp or {}).get("text") or "",
        "header_type": ((header_comp or {}).get("format") or "").lower() or None,
        "header_content": (header_comp or {}).get("text") or header_media_url,
        "footer_text": (footer_comp or {}).get("text"),
        "buttons": (buttons_comp or {}).get("buttons"),
        "status": "Pending",
    }
    if existing.data:
        auth.supabase.table("message_templates").update(row).eq(
            "id", existing.data[0]["id"]
        ).execute()
    else:
        auth.supabase.table("message_templates").insert(row).execute()

    return {"success": True, "template": result}


@router.delete("/templates")
async def delete_template(
    name: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_current_user),
):
    if not name:
        return JSONResponse({"error": "Template name required"}, status_code=400)
    res = (
        auth.supabase.table("whatsapp_config")
        .select("waba_id, access_token")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config or not config.get("waba_id") or not config.get("access_token"):
        return JSONResponse({"error": "WhatsApp not configured"}, status_code=400)
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse({"error": "Token corrupted"}, status_code=500)
    try:
        await delete_meta_template(
            waba_id=config["waba_id"], access_token=access_token, template_name=name
        )
        auth.supabase.table("message_templates").delete().eq(
            "user_id", auth.user_id
        ).eq("name", name).execute()
        return {"success": True}
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


def _normalize_category(meta: str) -> str:
    upper = (meta or "").upper()
    if upper == "UTILITY":
        return "Utility"
    if upper == "AUTHENTICATION":
        return "Authentication"
    return "Marketing"


def _normalize_status(meta: str) -> str:
    upper = (meta or "").upper()
    if upper == "APPROVED":
        return "Approved"
    if upper in ("PENDING", "IN_APPEAL", "PENDING_DELETION"):
        return "Pending"
    if upper in ("REJECTED", "DISABLED", "PAUSED"):
        return "Rejected"
    return "Draft"


@router.post("/templates/sync")
async def sync_templates(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("whatsapp_config")
        .select("*")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config:
        return JSONResponse(
            {"error": "WhatsApp not configured. Connect your WhatsApp Business account in Settings first."},
            status_code=400,
        )
    if not config.get("waba_id"):
        return JSONResponse(
            {"error": "WABA (WhatsApp Business Account) ID missing. Re-connect your account in Settings."},
            status_code=400,
        )
    try:
        access_token = decrypt(config["access_token"])
    except Exception:
        return JSONResponse(
            {
                "error": "Cannot decrypt your stored access token. Reset Configuration in Settings and re-save.",
                "reason": "token_corrupted",
            },
            status_code=400,
        )

    meta_templates: list[dict[str, Any]] = []
    next_url: Optional[str] = (
        f"{META_API_BASE}/{config['waba_id']}/message_templates"
        "?limit=100&fields=id,name,language,status,category,components"
    )
    page_cap = 20
    page_count = 0

    async with httpx.AsyncClient(timeout=30.0) as client:
        while next_url and page_count < page_cap:
            page_count += 1
            meta_res = await client.get(
                next_url, headers={"Authorization": f"Bearer {access_token}"}
            )
            if not meta_res.is_success:
                meta_err = f"Meta API error: {meta_res.status_code}"
                meta_code = None
                try:
                    ebody = meta_res.json()
                    if ebody.get("error", {}).get("message"):
                        meta_err = ebody["error"]["message"]
                    meta_code = ebody.get("error", {}).get("code")
                except Exception:
                    pass
                if (
                    meta_res.status_code == 403
                    or meta_code in (10, 200)
                    or re.search(r"permission|oauth", meta_err, re.I)
                ):
                    return JSONResponse(
                        {
                            "error": (
                                "Meta rejected template sync — your access token needs the "
                                "whatsapp_business_management permission."
                            ),
                            "reason": "missing_permission",
                        },
                        status_code=403,
                    )
                return JSONResponse({"error": meta_err}, status_code=502)

            mbody = meta_res.json()
            meta_templates.extend(mbody.get("data") or [])
            next_url = (mbody.get("paging") or {}).get("next")

    local_rows = (
        auth.supabase.table("message_templates")
        .select("id, name, language")
        .eq("user_id", auth.user_id)
        .execute()
        .data
        or []
    )
    local_by_key = {f"{r['name']}::{r['language']}": r["id"] for r in local_rows}

    updated = 0
    skipped = 0
    errors: list[dict[str, str]] = []
    now_iso = _now_iso()

    for t in meta_templates:
        key = f"{t['name']}::{t['language']}"
        local_id = local_by_key.pop(key, None)
        if not local_id:
            skipped += 1
            continue
        comps = t.get("components") or []
        body_c = next((c for c in comps if c.get("type") == "BODY"), None)
        header_c = next((c for c in comps if c.get("type") == "HEADER"), None)
        footer_c = next((c for c in comps if c.get("type") == "FOOTER"), None)
        header_type = (header_c.get("format") or "").lower() if header_c else None
        is_media = header_type in ("image", "video", "document")
        row: dict[str, Any] = {
            "category": _normalize_category(t.get("category", "")),
            "header_type": header_type or None,
            "body_text": (body_c or {}).get("text") or "",
            "footer_text": (footer_c or {}).get("text"),
            "status": _normalize_status(t.get("status", "")),
            "updated_at": now_iso,
        }
        if not is_media:
            row["header_content"] = (header_c or {}).get("text")
        try:
            auth.supabase.table("message_templates").update(row).eq("id", local_id).execute()
            updated += 1
        except Exception as err:
            errors.append(
                {"name": t["name"], "language": t["language"], "message": str(err)}
            )

    return {
        "success": len(errors) == 0,
        "total": len(local_rows),
        "updated": updated,
        "skipped": skipped,
        "missing": len(local_by_key),
        "errors": errors,
        "truncated": page_count >= page_cap and next_url is not None,
    }


# ============================================================
# /api/whatsapp/media/{media_id}
# ============================================================


@router.get("/media/{media_id}")
async def proxy_media(media_id: str, auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("whatsapp_config")
        .select("*")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    config = res.data[0] if res.data else None
    if not config:
        return JSONResponse({"error": "WhatsApp not configured"}, status_code=400)

    access_token = decrypt(config["access_token"])
    try:
        info = await get_media_url(media_id=media_id, access_token=access_token)
        content, content_type = await download_media(
            download_url=info["url"], access_token=access_token
        )
        return Response(
            content=content,
            status_code=200,
            media_type=content_type or info["mimeType"] or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    except Exception as exc:
        logger.error("Error in WhatsApp media GET: %s", exc)
        return JSONResponse({"error": "Failed to fetch media"}, status_code=500)


# ============================================================
# /api/whatsapp/webhook
# ============================================================


@router.get("/webhook")
async def webhook_verify(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
):
    if hub_mode != "subscribe" or not hub_challenge or not hub_verify_token:
        return JSONResponse({"error": "Missing verification parameters"}, status_code=400)

    configs = (
        supabase_admin().table("whatsapp_config").select("id, verify_token").execute().data
        or []
    )
    matched = None
    for cfg in configs:
        if not cfg.get("verify_token"):
            continue
        try:
            if decrypt(cfg["verify_token"]) == hub_verify_token:
                matched = cfg
                break
        except Exception:
            continue

    if matched:
        if is_legacy_format(matched["verify_token"]):
            try:
                supabase_admin().table("whatsapp_config").update(
                    {"verify_token": encrypt(hub_verify_token)}
                ).eq("id", matched["id"]).execute()
            except Exception:
                pass
        return PlainTextResponse(content=hub_challenge, status_code=200)

    return JSONResponse({"error": "Verification token mismatch"}, status_code=403)


@router.post("/webhook")
async def webhook_receive(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    signature = request.headers.get("x-hub-signature-256")
    if not verify_meta_webhook_signature(raw_body, signature):
        logger.warning("[webhook] rejected request with invalid signature")
        return JSONResponse({"error": "Invalid signature"}, status_code=401)

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    background_tasks.add_task(_process_webhook, body)
    return {"status": "received"}


_RECIPIENT_LADDER = ["pending", "sent", "delivered", "read", "replied"]
_MESSAGE_STATUS_FROM = {
    "sent": ["sending"],
    "delivered": ["sending", "sent"],
    "read": ["sending", "sent", "delivered"],
    "failed": ["sending", "sent"],
}
_RETRY_DELAYS = [0.75, 1.5, 3.0, 5.0]
_ALLOWED_CONTENT_TYPES = {
    "text", "image", "document", "audio", "video", "location", "template", "interactive"
}


def _is_valid_status_transition(current: str, incoming: str) -> bool:
    if incoming == "failed":
        return current in ("pending", "sent")
    if current == "failed":
        return False
    ci = _RECIPIENT_LADDER.index(current) if current in _RECIPIENT_LADDER else -1
    ii = _RECIPIENT_LADDER.index(incoming) if incoming in _RECIPIENT_LADDER else -1
    if ii < 0:
        return False
    if ci < 0:
        return True
    return ii > ci


async def _update_message_status(status: dict[str, Any]) -> None:
    allowed_from = _MESSAGE_STATUS_FROM.get(status.get("status", ""))
    if not allowed_from:
        return
    db = supabase_admin()
    err_msg = format_meta_status_error(status) if status.get("status") == "failed" else None

    for attempt in range(len(_RETRY_DELAYS) + 1):
        patch: dict[str, Any] = {"status": status["status"]}
        if err_msg:
            patch["error_message"] = err_msg
        try:
            res = (
                db.table("messages")
                .update(patch)
                .eq("message_id", status["id"])
                .in_("status", allowed_from)
                .execute()
            )
            if res.data:
                return
        except Exception:
            if err_msg:
                try:
                    res = (
                        db.table("messages")
                        .update({"status": status["status"]})
                        .eq("message_id", status["id"])
                        .in_("status", allowed_from)
                        .execute()
                    )
                    if res.data:
                        return
                except Exception:
                    return
            else:
                return

        if err_msg:
            try:
                db.table("messages").update({"error_message": err_msg}).eq(
                    "message_id", status["id"]
                ).eq("status", "failed").execute()
            except Exception:
                pass

        existing = (
            db.table("messages")
            .select("id")
            .eq("message_id", status["id"])
            .limit(1)
            .execute()
        )
        if existing.data:
            return
        if attempt < len(_RETRY_DELAYS):
            await asyncio.sleep(_RETRY_DELAYS[attempt])


def _update_broadcast_recipient_status(status: dict[str, Any]) -> None:
    db = supabase_admin()
    ts = int(status.get("timestamp") or 0)
    ts_iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    res = (
        db.table("broadcast_recipients")
        .select("id, status")
        .eq("whatsapp_message_id", status["id"])
        .limit(1)
        .execute()
    )
    if not res.data:
        return
    rec = res.data[0]
    if not _is_valid_status_transition(rec["status"], status["status"]):
        return
    upd: dict[str, Any] = {"status": status["status"]}
    if status["status"] == "sent":
        upd["sent_at"] = ts_iso
    elif status["status"] == "delivered":
        upd["delivered_at"] = ts_iso
    elif status["status"] == "read":
        upd["read_at"] = ts_iso
    db.table("broadcast_recipients").update(upd).eq("id", rec["id"]).execute()


async def _parse_message_content(
    message: dict[str, Any], access_token: str
) -> dict[str, Optional[str]]:
    async def verify_media(media_id: str) -> Optional[str]:
        try:
            await get_media_url(media_id=media_id, access_token=access_token)
            return f"/api/whatsapp/media/{media_id}"
        except Exception as exc:
            logger.error("Failed to verify media %s: %s", media_id, exc)
            return None

    mtype = message.get("type", "")
    out: dict[str, Optional[str]] = {
        "content_text": None,
        "media_url": None,
        "interactive_reply_id": None,
    }
    if mtype == "text":
        out["content_text"] = (message.get("text") or {}).get("body")
    elif mtype == "image" and (message.get("image") or {}).get("id"):
        out["content_text"] = message["image"].get("caption")
        out["media_url"] = await verify_media(message["image"]["id"])
    elif mtype == "video" and (message.get("video") or {}).get("id"):
        out["content_text"] = message["video"].get("caption")
        out["media_url"] = await verify_media(message["video"]["id"])
    elif mtype == "document" and (message.get("document") or {}).get("id"):
        doc = message["document"]
        out["content_text"] = doc.get("caption") or doc.get("filename")
        out["media_url"] = await verify_media(doc["id"])
    elif mtype == "audio" and (message.get("audio") or {}).get("id"):
        out["media_url"] = await verify_media(message["audio"]["id"])
    elif mtype == "sticker" and (message.get("sticker") or {}).get("id"):
        out["media_url"] = await verify_media(message["sticker"]["id"])
    elif mtype == "location" and message.get("location"):
        loc = message["location"]
        parts = [
            loc.get("name"),
            loc.get("address"),
            f"{loc.get('latitude')},{loc.get('longitude')}",
        ]
        out["content_text"] = " - ".join(str(p) for p in parts if p)
    elif mtype == "interactive":
        inter = message.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply")
        if reply and reply.get("id"):
            out["content_text"] = reply.get("title") or reply["id"]
            out["interactive_reply_id"] = reply["id"]
        else:
            out["content_text"] = "[Interactive reply]"
    else:
        out["content_text"] = f"[Unsupported message type: {mtype}]"
    return out


async def _process_webhook(body: dict[str, Any]) -> None:
    db = supabase_admin()
    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            if value.get("statuses"):
                await asyncio.gather(
                    *[_update_message_status(s) for s in value["statuses"]],
                    return_exceptions=True,
                )
                for s in value["statuses"]:
                    try:
                        _update_broadcast_recipient_status(s)
                    except Exception:
                        pass

            messages = value.get("messages") or []
            if not messages:
                continue

            phone_number_id = (value.get("metadata") or {}).get("phone_number_id")
            if not phone_number_id:
                continue

            cfg_rows = (
                db.table("whatsapp_config")
                .select("*")
                .eq("phone_number_id", phone_number_id)
                .execute()
                .data
                or []
            )
            if len(cfg_rows) != 1:
                continue
            config = cfg_rows[0]
            try:
                access_token = decrypt(config["access_token"])
            except Exception:
                continue

            contacts_list = value.get("contacts") or []
            for idx, msg in enumerate(messages):
                c_info = (
                    contacts_list[idx]
                    if idx < len(contacts_list)
                    else (
                        contacts_list[0]
                        if contacts_list
                        else {"profile": {"name": msg["from"]}, "wa_id": msg["from"]}
                    )
                )
                await _process_message(msg, c_info, config["user_id"], access_token)


async def _process_message(
    message: dict[str, Any],
    contact_info: dict[str, Any],
    user_id: str,
    access_token: str,
) -> None:
    db = supabase_admin()
    sender_phone = normalize_phone(message.get("from", ""))
    contact_name = (contact_info.get("profile") or {}).get("name") or sender_phone

    outcome = resolve_inbound_contact(db, user_id, sender_phone, contact_name)
    if not outcome:
        return
    contact_record = outcome["contact"]

    # Find or create conversation
    conv_res = (
        db.table("conversations")
        .select("*")
        .eq("user_id", user_id)
        .eq("contact_id", contact_record["id"])
        .order("created_at", desc=False)
        .limit(1)
        .execute()
    )
    if conv_res.data:
        conversation = conv_res.data[0]
    else:
        try:
            conversation = (
                db.table("conversations")
                .insert({"user_id": user_id, "contact_id": contact_record["id"]})
                .execute()
                .data[0]
            )
        except Exception:
            raced = (
                db.table("conversations")
                .select("*")
                .eq("user_id", user_id)
                .eq("contact_id", contact_record["id"])
                .order("created_at", desc=False)
                .limit(1)
                .execute()
            )
            if not raced.data:
                return
            conversation = raced.data[0]

    # Reaction short-circuit
    if message.get("type") == "reaction":
        reaction = message.get("reaction") or {}
        target_meta_id = reaction.get("message_id")
        if target_meta_id:
            t_res = (
                db.table("messages")
                .select("id")
                .eq("message_id", target_meta_id)
                .eq("conversation_id", conversation["id"])
                .limit(1)
                .execute()
            )
            if t_res.data:
                tid = t_res.data[0]["id"]
                if not reaction.get("emoji"):
                    db.table("message_reactions").delete().eq("message_id", tid).eq(
                        "actor_type", "customer"
                    ).eq("actor_id", contact_record["id"]).execute()
                else:
                    db.table("message_reactions").upsert(
                        {
                            "message_id": tid,
                            "conversation_id": conversation["id"],
                            "actor_type": "customer",
                            "actor_id": contact_record["id"],
                            "emoji": reaction["emoji"],
                        },
                        on_conflict="message_id,actor_type,actor_id",
                    ).execute()
        return

    parsed = await _parse_message_content(message, access_token)
    content_text = parsed["content_text"]
    media_url = parsed["media_url"]
    interactive_reply_id = parsed["interactive_reply_id"]

    # Resolve swipe-reply parent
    reply_to_id: Optional[str] = None
    ctx_id = (message.get("context") or {}).get("id")
    if ctx_id:
        p_res = (
            db.table("messages")
            .select("id")
            .eq("message_id", ctx_id)
            .eq("conversation_id", conversation["id"])
            .limit(1)
            .execute()
        )
        if p_res.data:
            reply_to_id = p_res.data[0]["id"]

    prior_count_res = (
        db.table("messages")
        .select("id", count="exact")
        .eq("conversation_id", conversation["id"])
        .eq("sender_type", "customer")
        .limit(1)
        .execute()
    )
    is_first_inbound = (prior_count_res.count or 0) == 0

    if message.get("id"):
        dup = (
            db.table("messages")
            .select("id")
            .eq("message_id", message["id"])
            .limit(1)
            .execute()
        )
        if dup.data:
            return

    mtype = message.get("type", "text")
    content_type = (
        mtype
        if mtype in _ALLOWED_CONTENT_TYPES
        else ("image" if mtype == "sticker" else "text")
    )
    ts = int(message.get("timestamp") or 0)
    created_iso = (
        datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        if ts
        else _now_iso()
    )

    try:
        db.table("messages").insert(
            {
                "conversation_id": conversation["id"],
                "sender_type": "customer",
                "content_type": content_type,
                "content_text": content_text,
                "media_url": media_url,
                "message_id": message.get("id"),
                "status": "delivered",
                "created_at": created_iso,
                "reply_to_message_id": reply_to_id,
                "interactive_reply_id": interactive_reply_id,
            }
        ).execute()
    except Exception as exc:
        if "23505" in str(exc):
            return
        logger.error("Error inserting inbound message: %s", exc)
        return

    now_iso = _now_iso()
    db.table("conversations").update(
        {
            "last_message_text": content_text or f"[{mtype}]",
            "last_message_at": now_iso,
            "unread_count": int(conversation.get("unread_count") or 0) + 1,
            "updated_at": now_iso,
        }
    ).eq("id", conversation["id"]).execute()

    # Flag broadcast reply if any
    try:
        recs = (
            db.table("broadcast_recipients")
            .select("id, broadcasts!inner(user_id)")
            .eq("contact_id", contact_record["id"])
            .eq("broadcasts.user_id", user_id)
            .in_("status", ["sent", "delivered", "read"])
            .order("created_at", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
        if recs:
            db.table("broadcast_recipients").update(
                {"status": "replied", "replied_at": now_iso}
            ).eq("id", recs[0]["id"]).execute()
    except Exception:
        pass

    flow_msg = (
        {
            "kind": "interactive_reply",
            "reply_id": interactive_reply_id,
            "reply_title": content_text or "",
            "meta_message_id": message.get("id"),
        }
        if interactive_reply_id
        else {
            "kind": "text",
            "text": content_text or (message.get("text") or {}).get("body") or "",
            "meta_message_id": message.get("id"),
        }
    )
    flow_res = await dispatch_inbound_to_flows(
        user_id=user_id,
        contact_id=contact_record["id"],
        conversation_id=conversation["id"],
        message=flow_msg,
        is_first_inbound_message=is_first_inbound,
    )

    inbound_text = content_text or (message.get("text") or {}).get("body") or ""
    triggers: list[str] = []
    if not flow_res.get("consumed"):
        triggers.extend(["new_message_received", "keyword_match"])
    if outcome["was_created"]:
        triggers.insert(0, "new_contact_created")
    if is_first_inbound:
        triggers.insert(0, "first_inbound_message")

    for ttype in triggers:
        asyncio.create_task(
            run_automations_for_trigger(
                user_id=user_id,
                trigger_type=ttype,
                contact_id=contact_record["id"],
                context={
                    "message_text": inbound_text,
                    "conversation_id": conversation["id"],
                },
            )
        )

    # AI Chatbot auto-reply (runs only when Flows did not consume the message).
    # Skip empty / non-text interactive-only noise; FAQ + GPT handle Hindi/English.
    if inbound_text and not flow_res.get("consumed"):
        asyncio.create_task(
            handle_inbound_ai_auto_reply(
                user_id=user_id,
                contact_id=contact_record["id"],
                conversation_id=conversation["id"],
                inbound_text=inbound_text,
                flow_consumed=bool(flow_res.get("consumed")),
            )
        )
