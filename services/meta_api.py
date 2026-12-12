"""Async Meta WhatsApp Cloud API client built on httpx."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional
from urllib.parse import quote, urlencode

import httpx

from services.template_utils import INTERACTIVE_LIMITS, build_template_components

logger = logging.getLogger(__name__)

META_API_VERSION = "v21.0"
META_API_BASE = f"https://graph.facebook.com/{META_API_VERSION}"

TEMPLATE_SUBCODE_HINTS: dict[int, str] = {
    2388023: "A button on this template is not allowed for this category.",
    2388043: "The call button phone number is not valid. Use a real international number such as +919876543210.",
    2388072: "Meta rejected the header image handle. Upload a JPEG or PNG sample again.",
    2388084: "Meta rejected the header file type. Template headers accept JPEG or PNG only, not WebP.",
    2388293: "A template component is missing or has the wrong shape.",
}

CLOUD_API_MARKETING_BLOCKED = {131063, 131061}
NOT_A_MARKETING_TEMPLATE = {131055, 134100}

MARKETING_ROUTE_HINTS: dict[int, str] = {
    131063: "Accept the Marketing Messages API terms in WhatsApp Manager, then send this marketing template again.",
    131061: "This template must be sent with the Marketing Messages API.",
    134102: "This account has not finished Marketing Messages API onboarding. Accept the terms in WhatsApp Manager, then try again.",
}


class MetaApiError(Exception):
    def __init__(
        self,
        message: str,
        code: Optional[int] = None,
        subcode: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode


def _blame_fields(error_data: dict[str, Any]) -> Optional[str]:
    specs = error_data.get("blame_field_specs")
    if not isinstance(specs, list):
        return None
    fields: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str) and node:
            fields.append(node)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(specs)
    unique = list(dict.fromkeys(fields))
    return ".".join(unique) if unique else None


def format_meta_error(error: dict[str, Any]) -> Optional[str]:
    data = error.get("error_data")
    details = data if isinstance(data, str) else (data.get("details") if isinstance(data, dict) else None)
    blame = _blame_fields(data) if isinstance(data, dict) else None
    user_msg = error.get("error_user_msg") or details
    subcode = error.get("error_subcode")
    hint = TEMPLATE_SUBCODE_HINTS.get(subcode) if subcode is not None else None

    message: Optional[str] = None
    title = error.get("error_user_title")
    if hint and not user_msg:
        message = hint
    elif user_msg and title and title != user_msg:
        message = f"{title}: {user_msg}"
    elif user_msg:
        message = user_msg
    elif error.get("message"):
        message = error["message"]
    if not message:
        return None

    extras: list[str] = []
    if blame:
        extras.append(f"field {blame}")
    if subcode:
        extras.append(f"subcode {subcode}")
    if extras:
        message = f"{message} ({', '.join(extras)})"

    code = error.get("code")
    route_hint = MARKETING_ROUTE_HINTS.get(code) if code is not None else None
    if route_hint and "Marketing Messages API" not in message:
        message = f"{message} {route_hint}"
    return message


def is_marketing_category(category: Optional[str]) -> bool:
    return (category or "").strip().upper() == "MARKETING"


def _raise_meta_error(response: httpx.Response, fallback: str) -> None:
    message = fallback
    code: Optional[int] = None
    subcode: Optional[int] = None
    try:
        data = response.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            formatted = format_meta_error(err)
            if formatted:
                message = formatted
            code = err.get("code")
            subcode = err.get("error_subcode")
            logger.error(
                "[meta] %s %s %s",
                response.status_code,
                message,
                f"fbtrace {err['fbtrace_id']}" if err.get("fbtrace_id") else "",
            )
    except Exception:
        logger.error("[meta] %s %s", response.status_code, fallback)
    raise MetaApiError(message, code=code, subcode=subcode)


async def verify_phone_number(
    *, phone_number_id: str, access_token: str
) -> dict[str, Any]:
    url = f"{META_API_BASE}/{phone_number_id}?fields=id,display_phone_number,verified_name,quality_rating"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(url, headers={"Authorization": f"Bearer {access_token}"})
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    return res.json()


async def send_text_message(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    text: str,
    context_message_id: Optional[str] = None,
) -> dict[str, str]:
    url = f"{META_API_BASE}/{phone_number_id}/messages"
    body: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"body": text},
    }
    if context_message_id:
        body["context"] = {"message_id": context_message_id}
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


async def send_image_message(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    image_url: str,
    media_id: Optional[str] = None,
    caption: Optional[str] = None,
    context_message_id: Optional[str] = None,
) -> dict[str, str]:
    url = f"{META_API_BASE}/{phone_number_id}/messages"
    image: dict[str, Any] = {"id": media_id} if media_id else {"link": image_url}
    if caption and caption.strip():
        image["caption"] = caption.strip()
    body: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "image",
        "image": image,
    }
    if context_message_id:
        body["context"] = {"message_id": context_message_id}
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


async def _post_template_message(
    phone_number_id: str,
    access_token: str,
    body: dict[str, Any],
    marketing: bool,
) -> dict[str, str]:
    path = "marketing_messages" if marketing else "messages"
    url = f"{META_API_BASE}/{phone_number_id}/{path}"
    payload = (
        {**body, "product_policy": "CLOUD_API_FALLBACK"} if marketing else body
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=payload,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


async def send_template_message(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    template_name: str,
    language: str = "en_US",
    params: Optional[list[str]] = None,
    header_media: Optional[dict[str, Any]] = None,
    header_text_params: Optional[list[str]] = None,
    context_message_id: Optional[str] = None,
    category: Optional[str] = None,
) -> dict[str, str]:
    template: dict[str, Any] = {
        "name": template_name,
        "language": {"code": language or "en_US"},
    }
    components = build_template_components(
        body_params=params,
        header_media=header_media,
        header_text_params=header_text_params,
    )
    if components:
        template["components"] = components

    body: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": template,
    }
    if context_message_id:
        body["context"] = {"message_id": context_message_id}

    marketing = is_marketing_category(category)
    try:
        return await _post_template_message(
            phone_number_id, access_token, body, marketing
        )
    except MetaApiError as err:
        if err.code is None:
            raise
        retry_marketing = (not marketing) and (err.code in CLOUD_API_MARKETING_BLOCKED)
        retry_cloud = marketing and (err.code in NOT_A_MARKETING_TEMPLATE)
        if not retry_marketing and not retry_cloud:
            raise
        logger.warning(
            "[meta] template send retry on %s after %s",
            "marketing_messages" if retry_marketing else "messages",
            err.code,
        )
        return await _post_template_message(
            phone_number_id, access_token, body, retry_marketing
        )


async def send_reaction_message(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    target_message_id: str,
    emoji: str,
) -> dict[str, str]:
    url = f"{META_API_BASE}/{phone_number_id}/messages"
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "reaction",
        "reaction": {"message_id": target_message_id, "emoji": emoji},
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


def _validate_interactive_body(body_text: str) -> None:
    if not body_text:
        raise ValueError("Interactive message requires bodyText.")
    if len(body_text) > INTERACTIVE_LIMITS["body_max_length"]:
        raise ValueError(
            f"Interactive bodyText exceeds {INTERACTIVE_LIMITS['body_max_length']} chars."
        )


def _validate_interactive_header_footer(
    header_text: Optional[str], footer_text: Optional[str]
) -> None:
    if header_text and len(header_text) > INTERACTIVE_LIMITS["header_text_max_length"]:
        raise ValueError(
            f"Interactive headerText exceeds {INTERACTIVE_LIMITS['header_text_max_length']} chars."
        )
    if footer_text and len(footer_text) > INTERACTIVE_LIMITS["footer_max_length"]:
        raise ValueError(
            f"Interactive footerText exceeds {INTERACTIVE_LIMITS['footer_max_length']} chars."
        )


async def send_interactive_buttons(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    body_text: str,
    buttons: list[dict[str, str]],
    header_text: Optional[str] = None,
    footer_text: Optional[str] = None,
    context_message_id: Optional[str] = None,
) -> dict[str, str]:
    _validate_interactive_body(body_text)
    _validate_interactive_header_footer(header_text, footer_text)
    if not (1 <= len(buttons) <= INTERACTIVE_LIMITS["max_buttons"]):
        raise ValueError(
            f"Interactive button message requires 1-{INTERACTIVE_LIMITS['max_buttons']} buttons (got {len(buttons)})."
        )
    for btn in buttons:
        if not btn.get("id"):
            raise ValueError("Interactive button missing id.")
        if not btn.get("title"):
            raise ValueError(f'Interactive button "{btn["id"]}" missing title.')
        if len(btn["title"]) > INTERACTIVE_LIMITS["button_title_max_length"]:
            raise ValueError(
                f'Interactive button title "{btn["title"]}" exceeds {INTERACTIVE_LIMITS["button_title_max_length"]} chars.'
            )

    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": body_text},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": b["id"], "title": b["title"]}}
                for b in buttons
            ]
        },
    }
    if header_text:
        interactive["header"] = {"type": "text", "text": header_text}
    if footer_text:
        interactive["footer"] = {"text": footer_text}

    body: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "interactive",
        "interactive": interactive,
    }
    if context_message_id:
        body["context"] = {"message_id": context_message_id}

    url = f"{META_API_BASE}/{phone_number_id}/messages"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


async def send_interactive_list(
    *,
    phone_number_id: str,
    access_token: str,
    to: str,
    body_text: str,
    button_label: str,
    sections: list[dict[str, Any]],
    header_text: Optional[str] = None,
    footer_text: Optional[str] = None,
    context_message_id: Optional[str] = None,
) -> dict[str, str]:
    _validate_interactive_body(body_text)
    _validate_interactive_header_footer(header_text, footer_text)
    if not button_label:
        raise ValueError("Interactive list requires a buttonLabel.")
    if len(button_label) > INTERACTIVE_LIMITS["button_title_max_length"]:
        raise ValueError(
            f'Interactive list buttonLabel "{button_label}" exceeds {INTERACTIVE_LIMITS["button_title_max_length"]} chars.'
        )
    if not (1 <= len(sections) <= INTERACTIVE_LIMITS["max_list_sections"]):
        raise ValueError(
            f"Interactive list requires 1-{INTERACTIVE_LIMITS['max_list_sections']} sections (got {len(sections)})."
        )
    total_rows = sum(len(s.get("rows") or []) for s in sections)
    if not (1 <= total_rows <= INTERACTIVE_LIMITS["max_list_rows_total"]):
        raise ValueError(
            f"Interactive list requires 1-{INTERACTIVE_LIMITS['max_list_rows_total']} rows total (got {total_rows})."
        )

    seen_ids: set[str] = set()
    formatted_sections: list[dict[str, Any]] = []
    for sec in sections:
        rows_out: list[dict[str, Any]] = []
        for row in sec.get("rows") or []:
            rid = row.get("id")
            if not rid:
                raise ValueError("Interactive list row missing id.")
            if rid in seen_ids:
                raise ValueError(f'Interactive list has duplicate row id "{rid}".')
            seen_ids.add(rid)
            title = row.get("title")
            if not title:
                raise ValueError(f'Interactive list row "{rid}" missing title.')
            if len(title) > INTERACTIVE_LIMITS["list_row_title_max_length"]:
                raise ValueError(
                    f'Interactive list row title "{title}" exceeds {INTERACTIVE_LIMITS["list_row_title_max_length"]} chars.'
                )
            desc = row.get("description")
            if desc and len(desc) > INTERACTIVE_LIMITS["list_row_description_max_length"]:
                raise ValueError(
                    f'Interactive list row description for "{rid}" exceeds {INTERACTIVE_LIMITS["list_row_description_max_length"]} chars.'
                )
            item: dict[str, Any] = {"id": rid, "title": title}
            if desc:
                item["description"] = desc
            rows_out.append(item)
        sec_out: dict[str, Any] = {"rows": rows_out}
        if sec.get("title"):
            sec_out["title"] = sec["title"]
        formatted_sections.append(sec_out)

    interactive: dict[str, Any] = {
        "type": "list",
        "body": {"text": body_text},
        "action": {"button": button_label, "sections": formatted_sections},
    }
    if header_text:
        interactive["header"] = {"type": "text", "text": header_text}
    if footer_text:
        interactive["footer"] = {"text": footer_text}

    body: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "interactive",
        "interactive": interactive,
    }
    if context_message_id:
        body["context"] = {"message_id": context_message_id}

    url = f"{META_API_BASE}/{phone_number_id}/messages"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Meta API error: {res.status_code}")
    data = res.json()
    return {"messageId": data["messages"][0]["id"]}


async def create_meta_template(
    *,
    waba_id: str,
    access_token: str,
    name: str,
    language: str,
    category: str,
    components: list[Any],
    allow_category_change: bool = True,
) -> dict[str, Any]:
    url = f"{META_API_BASE}/{waba_id}/message_templates"
    body: dict[str, Any] = {
        "name": name,
        "language": language,
        "category": category,
        "components": components,
    }
    if allow_category_change:
        body["allow_category_change"] = True
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Template creation failed: {res.status_code}")
    return res.json()


async def get_token_app_id(*, access_token: str) -> str:
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(
            f"{META_API_BASE}/app?fields=id",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if not res.is_success:
        _raise_meta_error(res, f"App lookup failed: {res.status_code}")
    data = res.json()
    if not data.get("id"):
        raise ValueError("Meta did not return an app id for this token")
    return str(data["id"])


async def upload_template_sample(
    *,
    app_id: str,
    access_token: str,
    file_name: str,
    mime_type: str,
    data_bytes: bytes,
) -> str:
    params = urlencode(
        {
            "file_name": file_name,
            "file_length": str(len(data_bytes)),
            "file_type": mime_type,
        }
    )
    async with httpx.AsyncClient(timeout=60.0) as client:
        session_res = await client.post(
            f"{META_API_BASE}/{app_id}/uploads?{params}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if not session_res.is_success:
            _raise_meta_error(
                session_res, f"Upload session failed: {session_res.status_code}"
            )
        session = session_res.json()
        session_id = session.get("id")
        if not session_id:
            raise ValueError("Meta did not return an upload session id")

        raw = str(session_id).strip()
        upload_url = raw if raw.lower().startswith(("http://", "https://")) else f"{META_API_BASE}/{raw}"

        upload_res = await client.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "file_offset": "0",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data_bytes)),
            },
            content=data_bytes,
        )
        if not upload_res.is_success:
            _raise_meta_error(
                upload_res, f"Media sample upload failed: {upload_res.status_code}"
            )
        try:
            uploaded = upload_res.json()
        except json.JSONDecodeError:
            raise ValueError("Meta did not return a media handle")
        handle = uploaded.get("h")
        if not handle:
            raise ValueError("Meta did not return a media handle")

        try:
            check = await client.get(
                upload_url,
                headers={"Authorization": f"OAuth {access_token}"},
            )
            if check.is_success:
                status_data = check.json()
                offset = int(status_data.get("file_offset", len(data_bytes)))
                if offset != len(data_bytes):
                    raise ValueError(
                        f"Meta stored {offset} of {len(data_bytes)} bytes of the header image, "
                        "so the sample is unusable. Try a smaller JPEG or PNG."
                    )
        except ValueError as err:
            if str(err).startswith("Meta stored"):
                raise
        except Exception:
            pass

    return str(handle)


async def upload_whatsapp_media(
    *,
    phone_number_id: str,
    access_token: str,
    data_bytes: bytes,
    mime_type: str,
    file_name: str,
) -> str:
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(
            f"{META_API_BASE}/{phone_number_id}/media",
            headers={"Authorization": f"Bearer {access_token}"},
            data={"messaging_product": "whatsapp", "type": mime_type},
            files={"file": (file_name, data_bytes, mime_type)},
        )
    if not res.is_success:
        _raise_meta_error(res, f"Media upload failed: {res.status_code}")
    data = res.json()
    if not data.get("id"):
        raise ValueError("Meta did not return a media id")
    return str(data["id"])


async def delete_meta_template(
    *, waba_id: str, access_token: str, template_name: str
) -> None:
    url = f"{META_API_BASE}/{waba_id}/message_templates?name={quote(template_name)}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.delete(
            url, headers={"Authorization": f"Bearer {access_token}"}
        )
    if not res.is_success:
        _raise_meta_error(res, f"Template deletion failed: {res.status_code}")


async def list_meta_templates(
    *, waba_id: str, access_token: str, limit: int = 100
) -> list[dict[str, Any]]:
    url = f"{META_API_BASE}/{waba_id}/message_templates?limit={limit}&fields=id,name,language,status,category,components"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(url, headers={"Authorization": f"Bearer {access_token}"})
    if not res.is_success:
        _raise_meta_error(res, f"Template list failed: {res.status_code}")
    return res.json().get("data") or []


async def get_business_profile(
    *, phone_number_id: str, access_token: str
) -> dict[str, Any]:
    url = f"{META_API_BASE}/{phone_number_id}/whatsapp_business_profile?fields=about,address,description,email,websites,vertical,profile_picture_url"
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(url, headers={"Authorization": f"Bearer {access_token}"})
    if not res.is_success:
        _raise_meta_error(res, f"Profile fetch failed: {res.status_code}")
    data = res.json().get("data") or []
    return data[0] if data else {}


async def update_business_profile(
    *,
    phone_number_id: str,
    access_token: str,
    about: Optional[str] = None,
    address: Optional[str] = None,
    description: Optional[str] = None,
    email: Optional[str] = None,
    websites: Optional[list[str]] = None,
    vertical: Optional[str] = None,
    profile_picture_handle: Optional[str] = None,
) -> dict[str, bool]:
    url = f"{META_API_BASE}/{phone_number_id}/whatsapp_business_profile"
    body: dict[str, Any] = {"messaging_product": "whatsapp"}
    if about is not None:
        body["about"] = about
    if address is not None:
        body["address"] = address
    if description is not None:
        body["description"] = description
    if email is not None:
        body["email"] = email
    if websites is not None:
        body["websites"] = websites
    if vertical is not None:
        body["vertical"] = vertical
    if profile_picture_handle:
        body["profile_picture_handle"] = profile_picture_handle
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json=body,
        )
    if not res.is_success:
        _raise_meta_error(res, f"Profile update failed: {res.status_code}")
    return {"success": True}


async def get_media_url(*, media_id: str, access_token: str) -> dict[str, str]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(
            f"{META_API_BASE}/{media_id}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if not res.is_success:
        _raise_meta_error(res, f"Media fetch failed: {res.status_code}")
    data = res.json()
    if not data.get("url"):
        raise ValueError("Media URL not found in Meta response")
    return {
        "url": data["url"],
        "mimeType": data.get("mime_type") or "application/octet-stream",
    }


async def download_media(
    *, download_url: str, access_token: str
) -> tuple[bytes, str]:
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.get(
            download_url,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if not res.is_success:
        raise ValueError(f"Media download failed: {res.status_code}")
    content_type = res.headers.get("content-type") or "application/octet-stream"
    return res.content, content_type
