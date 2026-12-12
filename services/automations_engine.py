"""Automations engine, validation, templates, and steps-tree persistence."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from services.encryption import decrypt
from services.meta_api import send_template_message, send_text_message
from services.phone_utils import (
    is_recipient_not_allowed_error,
    is_valid_e164,
    phone_variants,
    sanitize_phone_for_meta,
)
from services.supabase_client import supabase_admin

logger = logging.getLogger(__name__)


AUTOMATION_TEMPLATES: dict[str, dict[str, Any]] = {
    "welcome_message": {
        "slug": "welcome_message",
        "name": "Welcome Message",
        "description": "Auto-reply to first-time contacts with a greeting.",
        "trigger_type": "first_inbound_message",
        "trigger_config": {},
        "steps": [
            {
                "step_type": "send_message",
                "step_config": {
                    "text": "Hi! 👋 Thanks for reaching out. We'll get back to you shortly."
                },
            },
            {"step_type": "add_tag", "step_config": {"tag_id": ""}},
        ],
    },
    "out_of_office": {
        "slug": "out_of_office",
        "name": "Out of Office",
        "description": "Auto-reply during off-hours so nobody is left waiting.",
        "trigger_type": "new_message_received",
        "trigger_config": {},
        "steps": [
            {
                "step_type": "condition",
                "step_config": {"subject": "time_of_day", "operand": "18:00-09:00"},
            },
            {
                "step_type": "send_message",
                "step_config": {
                    "text": "Thanks for your message! Our team is offline right now (9am–6pm) and will reply first thing tomorrow."
                },
                "parent_index": 0,
                "branch": "yes",
            },
        ],
    },
    "lead_qualifier": {
        "slug": "lead_qualifier",
        "name": "Lead Qualifier",
        "description": "Ask qualification questions to filter inbound leads.",
        "trigger_type": "keyword_match",
        "trigger_config": {
            "keywords": ["pricing", "quote", "buy"],
            "match_type": "contains",
        },
        "steps": [
            {
                "step_type": "send_message",
                "step_config": {
                    "text": "Great — happy to help with pricing! Quick question: roughly how many seats are you looking for?"
                },
            },
            {"step_type": "wait", "step_config": {"amount": 10, "unit": "minutes"}},
            {
                "step_type": "assign_conversation",
                "step_config": {"mode": "round_robin"},
            },
        ],
    },
    "follow_up_reminder": {
        "slug": "follow_up_reminder",
        "name": "Follow-up Reminder",
        "description": "Send a nudge if a contact has not replied within 24 hours.",
        "trigger_type": "new_message_received",
        "trigger_config": {},
        "steps": [
            {"step_type": "wait", "step_config": {"amount": 1, "unit": "days"}},
            {
                "step_type": "send_message",
                "step_config": {
                    "text": "Just circling back — did you have any other questions for us? Happy to help!"
                },
            },
        ],
    },
}


def get_automation_template(slug: str) -> Optional[dict[str, Any]]:
    return AUTOMATION_TEMPLATES.get(slug)


# ------------------------------------------------------------
# Validation
# ------------------------------------------------------------


def _non_empty(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def validate_steps_for_activation(steps: list[dict[str, Any]]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if not isinstance(steps, list) or len(steps) == 0:
        issues.append(
            {"path": "steps", "message": "active automations need at least one step"}
        )
        return issues

    def walk(items: list[dict[str, Any]], prefix: str) -> None:
        for i, s in enumerate(items):
            path = f"{prefix}steps[{i}]"
            _validate_step(s, path, issues)
            if s.get("step_type") == "condition" and isinstance(s.get("branches"), dict):
                if s["branches"].get("yes"):
                    walk(s["branches"]["yes"], f"{path}.yes.")
                if s["branches"].get("no"):
                    walk(s["branches"]["no"], f"{path}.no.")

    walk(steps, "")
    return issues


def _validate_step(
    step: dict[str, Any], path: str, issues: list[dict[str, str]]
) -> None:
    c = step.get("step_config") or {}
    st = step.get("step_type")
    if st == "send_message":
        if not _non_empty(c.get("text")):
            issues.append({"path": f"{path}.text", "message": "message text is required"})
    elif st == "send_template":
        if not _non_empty(c.get("template_name")):
            issues.append(
                {"path": f"{path}.template_name", "message": "template name is required"}
            )
    elif st in ("add_tag", "remove_tag"):
        if not _non_empty(c.get("tag_id")):
            issues.append({"path": f"{path}.tag_id", "message": "tag is required"})
    elif st == "assign_conversation":
        if c.get("mode") == "specific" and not _non_empty(c.get("agent_id")):
            issues.append(
                {
                    "path": f"{path}.agent_id",
                    "message": 'agent is required when mode is "specific"',
                }
            )
    elif st == "update_contact_field":
        if not _non_empty(c.get("field")):
            issues.append(
                {"path": f"{path}.field", "message": "field name is required"}
            )
        if c.get("value") is None or c.get("value") == "":
            issues.append(
                {"path": f"{path}.value", "message": "field value is required"}
            )
    elif st == "create_deal":
        if not _non_empty(c.get("pipeline_id")):
            issues.append(
                {"path": f"{path}.pipeline_id", "message": "pipeline is required"}
            )
        if not _non_empty(c.get("stage_id")):
            issues.append({"path": f"{path}.stage_id", "message": "stage is required"})
        if not _non_empty(c.get("title")):
            issues.append({"path": f"{path}.title", "message": "title is required"})
    elif st == "wait":
        amt = c.get("amount")
        if not isinstance(amt, (int, float)) or isinstance(amt, bool) or amt <= 0:
            issues.append(
                {
                    "path": f"{path}.amount",
                    "message": "wait amount must be greater than 0",
                }
            )
        if str(c.get("unit")) not in ("minutes", "hours", "days"):
            issues.append(
                {
                    "path": f"{path}.unit",
                    "message": "wait unit must be minutes, hours, or days",
                }
            )
    elif st == "condition":
        if not _non_empty(c.get("subject")):
            issues.append(
                {"path": f"{path}.subject", "message": "condition subject is required"}
            )
        if not _non_empty(c.get("operand")):
            issues.append(
                {"path": f"{path}.operand", "message": "condition operand is required"}
            )
    elif st == "send_webhook":
        url = c.get("url")
        if not _non_empty(url):
            issues.append(
                {"path": f"{path}.url", "message": "webhook URL is required"}
            )
        else:
            parsed = urlparse(str(url))
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                issues.append(
                    {
                        "path": f"{path}.url",
                        "message": "webhook URL must use http or https",
                    }
                )
    elif st == "close_conversation":
        pass
    else:
        issues.append({"path": path, "message": f"unknown step type: {st}"})


def validate_trigger_for_activation(
    trigger_type: str, trigger_config: Any
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    cfg = trigger_config if isinstance(trigger_config, dict) else {}

    if trigger_type == "keyword_match":
        k = cfg.get("keywords")
        if not isinstance(k, list) or len(k) == 0:
            issues.append(
                {
                    "path": "trigger.keywords",
                    "message": "at least one keyword is required",
                }
            )
        elif any(not isinstance(v, str) or not v.strip() for v in k):
            issues.append(
                {
                    "path": "trigger.keywords",
                    "message": "keywords cannot be empty strings",
                }
            )
        if cfg.get("match_type") not in ("exact", "contains"):
            issues.append(
                {
                    "path": "trigger.match_type",
                    "message": 'match type must be "exact" or "contains"',
                }
            )
    elif trigger_type == "time_based":
        if not _non_empty(cfg.get("schedule")):
            issues.append(
                {"path": "trigger.schedule", "message": "schedule is required"}
            )
    elif trigger_type == "tag_added":
        if not _non_empty(cfg.get("tag_id")):
            issues.append({"path": "trigger.tag_id", "message": "tag is required"})
    return issues


# ------------------------------------------------------------
# Steps tree persistence
# ------------------------------------------------------------


def _seeds_to_tree(seeds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    nodes = [{**s, "branches": {"yes": [], "no": []}} for s in seeds]
    roots: list[dict[str, Any]] = []
    for i, node in enumerate(nodes):
        seed = seeds[i]
        p_idx = seed.get("parent_index")
        if p_idx is None:
            roots.append(node)
        else:
            parent = nodes[p_idx]
            bucket = seed.get("branch") or "yes"
            parent["branches"][bucket].append(node)
    return roots


def insert_steps(automation_id: str, steps_input: list[dict[str, Any]]) -> Optional[str]:
    if not steps_input:
        return None
    looks_flat = any("branch" in s or "parent_index" in s for s in steps_input)
    tree = _seeds_to_tree(steps_input) if looks_flat else steps_input

    rows: list[dict[str, Any]] = []

    def walk(
        items: list[dict[str, Any]],
        parent_id: Optional[str],
        branch: Optional[str],
    ) -> None:
        for idx, s in enumerate(items):
            sid = s.get("id") or str(uuid.uuid4())
            rows.append(
                {
                    "id": sid,
                    "automation_id": automation_id,
                    "parent_step_id": parent_id,
                    "branch": branch,
                    "step_type": s["step_type"],
                    "step_config": s.get("step_config") or {},
                    "position": idx,
                }
            )
            if s["step_type"] == "condition" and isinstance(s.get("branches"), dict):
                if s["branches"].get("yes"):
                    walk(s["branches"]["yes"], sid, "yes")
                if s["branches"].get("no"):
                    walk(s["branches"]["no"], sid, "no")

    walk(tree, None, None)
    if not rows:
        return None
    try:
        supabase_admin().table("automation_steps").insert(rows).execute()
        return None
    except Exception as exc:
        return str(exc)


def replace_steps(automation_id: str, steps_input: list[dict[str, Any]]) -> Optional[str]:
    try:
        supabase_admin().table("automation_steps").delete().eq(
            "automation_id", automation_id
        ).execute()
    except Exception as exc:
        return str(exc)
    return insert_steps(automation_id, steps_input)


def load_steps_tree(automation_id: str) -> list[dict[str, Any]]:
    res = (
        supabase_admin()
        .table("automation_steps")
        .select("*")
        .eq("automation_id", automation_id)
        .order("position", desc=False)
        .execute()
    )
    rows = res.data or []
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        by_id[row["id"]] = {
            "id": row["id"],
            "step_type": row["step_type"],
            "step_config": row.get("step_config") or {},
            "branches": {"yes": [], "no": []},
        }
    roots: list[dict[str, Any]] = []
    for row in rows:
        node = by_id[row["id"]]
        pid = row.get("parent_step_id")
        if pid and pid in by_id:
            bucket = row.get("branch") or "yes"
            by_id[pid]["branches"][bucket].append(node)
        else:
            roots.append(node)
    return roots


# ------------------------------------------------------------
# Meta send helper for automations
# ------------------------------------------------------------


async def _engine_send_via_meta(
    *,
    kind: str,
    user_id: str,
    conversation_id: str,
    contact_id: str,
    text: Optional[str] = None,
    template_name: Optional[str] = None,
    language: Optional[str] = None,
    params: Optional[list[str]] = None,
) -> dict[str, str]:
    db = supabase_admin()
    contact_res = (
        db.table("contacts")
        .select("id, phone")
        .eq("id", contact_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    contact = contact_res.data[0] if contact_res.data else None
    if not contact or not contact.get("phone"):
        raise ValueError("contact not found for this user")

    sanitized = sanitize_phone_for_meta(contact["phone"])
    if not is_valid_e164(sanitized):
        raise ValueError(f"contact phone invalid: {contact['phone']}")

    cfg_res = (
        db.table("whatsapp_config")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    config = cfg_res.data[0] if cfg_res.data else None
    if not config:
        raise ValueError("WhatsApp not configured for this account")

    access_token = decrypt(config["access_token"])

    template_category: Optional[str] = None
    if kind == "template" and template_name:
        q = (
            db.table("message_templates")
            .select("category")
            .eq("user_id", user_id)
            .eq("name", template_name)
        )
        if language:
            q = q.eq("language", language)
        t_res = q.order("updated_at", desc=True).limit(1).execute()
        if t_res.data:
            template_category = t_res.data[0].get("category")

    working_phone = sanitized
    wa_message_id = ""
    last_error: Optional[Exception] = None
    for v in phone_variants(sanitized):
        try:
            if kind == "template":
                r = await send_template_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=v,
                    template_name=template_name or "",
                    language=language or "en_US",
                    params=params,
                    category=template_category,
                )
            else:
                r = await send_text_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=v,
                    text=text or "",
                )
            wa_message_id = r["messageId"]
            working_phone = v
            last_error = None
            break
        except Exception as err:
            if not is_recipient_not_allowed_error(str(err)):
                raise
            last_error = err
    if last_error:
        raise last_error

    if working_phone != sanitized:
        db.table("contacts").update({"phone": working_phone}).eq("id", contact["id"]).execute()

    db.table("messages").insert(
        {
            "conversation_id": conversation_id,
            "sender_type": "bot",
            "content_type": "template" if kind == "template" else "text",
            "content_text": text if kind == "text" else None,
            "template_name": template_name if kind == "template" else None,
            "message_id": wa_message_id,
            "status": "sent",
        }
    ).execute()

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.table("conversations").update(
        {
            "last_message_text": f"[template:{template_name}]" if kind == "template" else text,
            "last_message_at": now_iso,
            "updated_at": now_iso,
        }
    ).eq("id", conversation_id).execute()

    return {"whatsapp_message_id": wa_message_id}


# ------------------------------------------------------------
# Execution engine
# ------------------------------------------------------------


def _trigger_matches(automation: dict[str, Any], ctx: dict[str, Any]) -> bool:
    if automation.get("trigger_type") != "keyword_match":
        return True
    cfg = automation.get("trigger_config") or {}
    keywords = cfg.get("keywords") or []
    if not keywords:
        return False
    text = str(ctx.get("message_text") or "")
    if not text:
        return False
    case_sensitive = bool(cfg.get("case_sensitive"))
    haystack = text if case_sensitive else text.lower()
    match_type = cfg.get("match_type")
    for raw in keywords:
        k = raw if case_sensitive else str(raw).lower()
        if (haystack == k) if match_type == "exact" else (k in haystack):
            return True
    return False


def _interpolate(template: str, ctx: dict[str, Any]) -> str:
    def repl(match: re.Match[str]) -> str:
        parts = match.group(1).split(".", 1)
        ns = parts[0]
        prop = parts[1] if len(parts) > 1 else ""
        if ns == "message" and prop == "text":
            return str(ctx.get("message_text") or "")
        if ns == "vars" and prop:
            return str((ctx.get("vars") or {}).get(prop, ""))
        return ""

    return re.sub(r"\{\{\s*([\w.]+)\s*\}\}", repl, template or "")


def _wait_seconds(cfg: dict[str, Any]) -> float:
    unit = cfg.get("unit")
    unit_sec = 86400 if unit == "days" else (3600 if unit == "hours" else 60)
    amount = float(cfg.get("amount") or 1)
    return max(1.0, amount * unit_sec)


def _append_results(
    log_id: Optional[str],
    new_items: list[dict[str, Any]],
    status: Optional[str],
    error_message: Optional[str],
) -> None:
    if not log_id:
        return
    db = supabase_admin()
    res = (
        db.table("automation_logs")
        .select("steps_executed, status")
        .eq("id", log_id)
        .limit(1)
        .execute()
    )
    existing = (res.data[0].get("steps_executed") or []) if res.data else []
    patch: dict[str, Any] = {"steps_executed": existing + new_items}
    if status is not None:
        patch["status"] = status
    if error_message:
        patch["error_message"] = error_message
    db.table("automation_logs").update(patch).eq("id", log_id).execute()


def _finalize_log(
    log_id: Optional[str], status: str, error_message: Optional[str]
) -> None:
    if not log_id:
        return
    supabase_admin().table("automation_logs").update(
        {"status": status, "error_message": error_message}
    ).eq("id", log_id).execute()


def _evaluate_condition(
    cfg: dict[str, Any], contact_id: Optional[str], ctx: dict[str, Any]
) -> bool:
    db = supabase_admin()
    subject = cfg.get("subject")
    operand = cfg.get("operand")
    if subject == "tag_presence":
        if not contact_id or not operand:
            return False
        res = (
            db.table("contact_tags")
            .select("id", count="exact")
            .eq("contact_id", contact_id)
            .eq("tag_id", operand)
            .limit(1)
            .execute()
        )
        return (res.count or 0) > 0
    if subject == "contact_field":
        if not contact_id or not operand:
            return False
        res = (
            db.table("contacts")
            .select(operand)
            .eq("id", contact_id)
            .limit(1)
            .execute()
        )
        row = res.data[0] if res.data else None
        v = row.get(operand) if row else None
        return v is not None and str(v) == str(cfg.get("value") or "")
    if subject == "message_content":
        text = str(ctx.get("message_text") or "").lower()
        return str(cfg.get("value") or "").lower() in text
    if subject == "time_of_day":
        parts = str(operand or "").split("-")
        if len(parts) != 2:
            return False
        now = datetime.now()
        mins = now.hour * 60 + now.minute

        def parse_hm(s: str) -> int:
            hm = s.split(":")
            return (int(hm[0]) if hm[0].isdigit() else 0) * 60 + (
                int(hm[1]) if len(hm) > 1 and hm[1].isdigit() else 0
            )

        f, t = parse_hm(parts[0]), parse_hm(parts[1])
        return (f <= mins < t) if f <= t else (mins >= f or mins < t)
    return False


def _resolve_conversation_id(
    user_id: str, contact_id: Optional[str], ctx: dict[str, Any]
) -> str:
    if ctx.get("conversation_id"):
        return str(ctx["conversation_id"])
    if not contact_id:
        raise ValueError("cannot resolve conversation: no contact")
    res = (
        supabase_admin()
        .table("conversations")
        .select("id")
        .eq("user_id", user_id)
        .eq("contact_id", contact_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        raise ValueError("no conversation for contact")
    return str(res.data[0]["id"])


async def _run_step(
    step: dict[str, Any],
    automation: dict[str, Any],
    contact_id: Optional[str],
    ctx: dict[str, Any],
) -> str:
    db = supabase_admin()
    st = step["step_type"]
    cfg = step.get("step_config") or {}
    user_id = automation["user_id"]

    if st == "send_message":
        if not contact_id:
            raise ValueError("send_message needs a contact")
        text = _interpolate(cfg.get("text", ""), ctx)
        if not text.strip():
            raise ValueError("send_message has empty text")
        conv_id = _resolve_conversation_id(user_id, contact_id, ctx)
        r = await _engine_send_via_meta(
            kind="text",
            user_id=user_id,
            conversation_id=conv_id,
            contact_id=contact_id,
            text=text,
        )
        return f"sent via Meta ({r['whatsapp_message_id']})"

    if st == "send_template":
        if not contact_id:
            raise ValueError("send_template needs a contact")
        if not cfg.get("template_name"):
            raise ValueError("send_template needs template_name")
        conv_id = _resolve_conversation_id(user_id, contact_id, ctx)
        variables = cfg.get("variables") or {}
        if isinstance(variables, dict):
            def sort_key(k: str):
                try:
                    return (0, float(k), "")
                except ValueError:
                    return (1, 0.0, k)

            params = [str(variables[k]) for k in sorted(variables.keys(), key=sort_key)]
        else:
            params = []
        r = await _engine_send_via_meta(
            kind="template",
            user_id=user_id,
            conversation_id=conv_id,
            contact_id=contact_id,
            template_name=cfg["template_name"],
            language=cfg.get("language"),
            params=params,
        )
        return f"template sent via Meta ({r['whatsapp_message_id']})"

    if st == "add_tag":
        if not contact_id or not cfg.get("tag_id"):
            raise ValueError("add_tag needs contact + tag_id")
        db.table("contact_tags").upsert(
            {"contact_id": contact_id, "tag_id": cfg["tag_id"]},
            on_conflict="contact_id,tag_id",
            ignore_duplicates=True,
        ).execute()
        return f"tag {cfg['tag_id']} added"

    if st == "remove_tag":
        if not contact_id or not cfg.get("tag_id"):
            raise ValueError("remove_tag needs contact + tag_id")
        db.table("contact_tags").delete().eq("contact_id", contact_id).eq(
            "tag_id", cfg["tag_id"]
        ).execute()
        return f"tag {cfg['tag_id']} removed"

    if st == "assign_conversation":
        if not contact_id:
            raise ValueError("assign_conversation needs a contact")
        agent_id = cfg.get("agent_id")
        if cfg.get("mode") == "round_robin":
            p_res = (
                db.table("profiles")
                .select("user_id")
                .eq("user_id", user_id)
                .limit(1)
                .execute()
            )
            agent_id = p_res.data[0]["user_id"] if p_res.data else None
        if not agent_id:
            return "no agent resolved"
        db.table("conversations").update({"assigned_agent_id": agent_id}).eq(
            "user_id", user_id
        ).eq("contact_id", contact_id).execute()
        return f"assigned to {agent_id}"

    if st == "update_contact_field":
        if not contact_id:
            raise ValueError("update_contact_field needs a contact")
        field = cfg.get("field")
        if field not in ("name", "email", "company"):
            return f"field {field} not writable from automations"
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        db.table("contacts").update(
            {field: cfg.get("value"), "updated_at": now_iso}
        ).eq("id", contact_id).execute()
        return f"{field} updated"

    if st == "create_deal":
        if not cfg.get("pipeline_id") or not cfg.get("stage_id"):
            raise ValueError("create_deal needs pipeline + stage")
        db.table("deals").insert(
            {
                "user_id": user_id,
                "pipeline_id": cfg["pipeline_id"],
                "stage_id": cfg["stage_id"],
                "contact_id": contact_id,
                "title": _interpolate(cfg.get("title", ""), ctx),
                "value": cfg.get("value") or 0,
                "status": "open",
            }
        ).execute()
        return "deal created"

    if st == "send_webhook":
        if not cfg.get("url"):
            raise ValueError("send_webhook needs url")
        headers = {"content-type": "application/json", **(cfg.get("headers") or {})}
        async with httpx.AsyncClient(timeout=15.0) as client:
            if cfg.get("body_template"):
                res = await client.post(
                    cfg["url"],
                    headers=headers,
                    content=_interpolate(cfg["body_template"], ctx),
                )
            else:
                res = await client.post(cfg["url"], headers=headers, json=ctx)
        if not res.is_success:
            raise ValueError(f"webhook returned {res.status_code}")
        return f"webhook {res.status_code}"

    if st == "close_conversation":
        if not contact_id:
            raise ValueError("close_conversation needs a contact")
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        db.table("conversations").update(
            {"status": "closed", "updated_at": now_iso}
        ).eq("user_id", user_id).eq("contact_id", contact_id).execute()
        return "conversation closed"

    return f"unknown step: {st}"


async def _execute_steps_from(
    *,
    automation: dict[str, Any],
    contact_id: Optional[str],
    ctx: dict[str, Any],
    parent_step_id: Optional[str],
    branch: Optional[str],
    start_position: int,
    log_id: Optional[str],
) -> None:
    db = supabase_admin()
    q = (
        db.table("automation_steps")
        .select("*")
        .eq("automation_id", automation["id"])
        .gte("position", start_position)
        .order("position", desc=False)
    )
    if parent_step_id is None:
        q = q.is_("parent_step_id", "null")
    else:
        q = q.eq("parent_step_id", parent_step_id).eq("branch", branch or "yes")

    try:
        steps = q.execute().data or []
    except Exception as exc:
        _finalize_log(log_id, "failed", str(exc))
        return

    if not steps:
        if parent_step_id is None and log_id:
            _finalize_log(log_id, "success", None)
        return

    results: list[dict[str, Any]] = []
    status = "success"
    error_message: Optional[str] = None

    for step in steps:
        if step["step_type"] == "wait":
            cfg = step.get("step_config") or {}
            run_at = (
                datetime.now(timezone.utc) + timedelta(seconds=_wait_seconds(cfg))
            ).isoformat().replace("+00:00", "Z")
            db.table("automation_pending_executions").insert(
                {
                    "automation_id": automation["id"],
                    "user_id": automation["user_id"],
                    "contact_id": contact_id,
                    "log_id": log_id,
                    "parent_step_id": parent_step_id,
                    "branch": branch,
                    "next_step_position": step["position"] + 1,
                    "context": ctx,
                    "run_at": run_at,
                    "status": "pending",
                }
            ).execute()
            results.append(
                {
                    "step_id": step["id"],
                    "step_type": step["step_type"],
                    "status": "success",
                    "detail": f"waiting {cfg.get('amount')} {cfg.get('unit')}",
                }
            )
            _append_results(log_id, results, "partial", error_message)
            return

        try:
            if step["step_type"] == "condition":
                taken = _evaluate_condition(
                    step.get("step_config") or {}, contact_id, ctx
                )
                results.append(
                    {
                        "step_id": step["id"],
                        "step_type": "condition",
                        "status": "success",
                        "detail": f"branch={'yes' if taken else 'no'}",
                    }
                )
                await _execute_steps_from(
                    automation=automation,
                    contact_id=contact_id,
                    ctx=ctx,
                    parent_step_id=step["id"],
                    branch="yes" if taken else "no",
                    start_position=0,
                    log_id=log_id,
                )
                continue

            detail = await _run_step(step, automation, contact_id, ctx)
            results.append(
                {
                    "step_id": step["id"],
                    "step_type": step["step_type"],
                    "status": "success",
                    "detail": detail,
                }
            )
        except Exception as err:
            msg = str(err)
            results.append(
                {
                    "step_id": step["id"],
                    "step_type": step["step_type"],
                    "status": "failed",
                    "detail": msg,
                }
            )
            status = "failed"
            error_message = msg
            break

    _append_results(
        log_id, results, status if parent_step_id is None else None, error_message
    )


async def run_automations_for_trigger(
    *,
    user_id: str,
    trigger_type: str,
    contact_id: Optional[str] = None,
    context: Optional[dict[str, Any]] = None,
) -> None:
    try:
        db = supabase_admin()
        res = (
            db.table("automations")
            .select("*")
            .eq("user_id", user_id)
            .eq("trigger_type", trigger_type)
            .eq("is_active", True)
            .execute()
        )
        automations = res.data or []
        ctx = context or {}
        for automation in automations:
            if not _trigger_matches(automation, ctx):
                continue
            try:
                log_res = (
                    db.table("automation_logs")
                    .insert(
                        {
                            "automation_id": automation["id"],
                            "user_id": automation["user_id"],
                            "contact_id": contact_id,
                            "trigger_event": trigger_type,
                            "steps_executed": [],
                            "status": "success",
                        }
                    )
                    .execute()
                )
                if not log_res.data:
                    continue
                log_id = log_res.data[0]["id"]
                await _execute_steps_from(
                    automation=automation,
                    contact_id=contact_id,
                    ctx=ctx,
                    parent_step_id=None,
                    branch=None,
                    start_position=0,
                    log_id=log_id,
                )
                try:
                    db.rpc(
                        "increment_automation_execution_count",
                        {"p_automation_id": automation["id"]},
                    ).execute()
                except Exception as rpc_err:
                    logger.error("[automations] increment counter failed: %s", rpc_err)
            except Exception as err:
                logger.error(
                    "[automations] execute failed: %s %s", automation.get("id"), err
                )
    except Exception as err:
        logger.error("[automations] dispatch failed: %s", err)


async def resume_pending_execution(pending: dict[str, Any]) -> None:
    db = supabase_admin()
    res = (
        db.table("automations")
        .select("*")
        .eq("id", pending["automation_id"])
        .limit(1)
        .execute()
    )
    if not res.data:
        db.table("automation_pending_executions").update({"status": "failed"}).eq(
            "id", pending["id"]
        ).execute()
        return

    try:
        await _execute_steps_from(
            automation=res.data[0],
            contact_id=pending.get("contact_id"),
            ctx=pending.get("context") or {},
            parent_step_id=pending.get("parent_step_id"),
            branch=pending.get("branch"),
            start_position=int(pending.get("next_step_position") or 0),
            log_id=pending.get("log_id"),
        )
        db.table("automation_pending_executions").update({"status": "done"}).eq(
            "id", pending["id"]
        ).execute()
    except Exception as err:
        logger.error("[automations] resume failed: %s", err)
        db.table("automation_pending_executions").update({"status": "failed"}).eq(
            "id", pending["id"]
        ).execute()
