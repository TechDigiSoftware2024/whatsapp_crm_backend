"""Interactive Flows engine, validation, fallback policy, and starter templates."""

from __future__ import annotations

import logging
import re
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

from services.encryption import decrypt
from services.meta_api import (
    send_interactive_buttons,
    send_interactive_list,
    send_text_message,
)
from services.phone_utils import (
    is_recipient_not_allowed_error,
    is_valid_e164,
    phone_variants,
    sanitize_phone_for_meta,
)
from services.supabase_client import supabase_admin
from services.template_utils import INTERACTIVE_LIMITS

logger = logging.getLogger(__name__)


DEFAULT_FALLBACK_POLICY: dict[str, Any] = {
    "on_unknown_reply": "reprompt",
    "max_reprompts": 2,
    "on_timeout_hours": 24,
    "on_exhaust": "handoff",
}


def resolve_fallback_policy(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return dict(DEFAULT_FALLBACK_POLICY)
    on_unknown = raw.get("on_unknown_reply")
    max_rep = raw.get("max_reprompts")
    timeout = raw.get("on_timeout_hours")
    on_exhaust = raw.get("on_exhaust")
    return {
        "on_unknown_reply": (
            on_unknown
            if on_unknown in ("handoff", "ignore", "reprompt")
            else DEFAULT_FALLBACK_POLICY["on_unknown_reply"]
        ),
        "max_reprompts": (
            int(max_rep)
            if isinstance(max_rep, (int, float)) and not isinstance(max_rep, bool) and max_rep >= 0
            else DEFAULT_FALLBACK_POLICY["max_reprompts"]
        ),
        "on_timeout_hours": (
            float(timeout)
            if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0
            else DEFAULT_FALLBACK_POLICY["on_timeout_hours"]
        ),
        "on_exhaust": (
            on_exhaust
            if on_exhaust in ("handoff", "end")
            else DEFAULT_FALLBACK_POLICY["on_exhaust"]
        ),
    }


def decide_fallback(policy: dict[str, Any], reprompt_count: int) -> dict[str, str]:
    mode = policy["on_unknown_reply"]
    if mode == "ignore":
        return {"type": "ignore"}
    if mode == "handoff":
        return {"type": "handoff"}
    if reprompt_count <= policy["max_reprompts"]:
        return {"type": "reprompt"}
    return {"type": "end" if policy["on_exhaust"] == "end" else "handoff"}


# ------------------------------------------------------------
# Starter templates
# ------------------------------------------------------------

FLOW_TEMPLATES: dict[str, dict[str, Any]] = {
    "welcome_menu": {
        "slug": "welcome_menu",
        "name": "Welcome menu",
        "description": "Greet customers who type a keyword and route them to the right agent based on whether they're new or existing.",
        "icon": "MessageSquare",
        "trigger_type": "keyword",
        "trigger_config": {"keywords": ["support", "help", "hi"], "match_type": "contains"},
        "entry_node_id": "start",
        "nodes": [
            {"node_key": "start", "node_type": "start", "config": {"next_node_key": "welcome"}},
            {
                "node_key": "welcome",
                "node_type": "send_buttons",
                "config": {
                    "text": "Hi! 👋 Welcome to support. Are you an existing customer or new here?",
                    "footer_text": "Tap a button below to continue.",
                    "buttons": [
                        {"reply_id": "existing", "title": "Existing customer", "next_node_key": "existing_handoff"},
                        {"reply_id": "new", "title": "New customer", "next_node_key": "new_handoff"},
                    ],
                },
            },
            {
                "node_key": "existing_handoff",
                "node_type": "handoff",
                "config": {"note": "Existing customer needs assistance — please check account history before replying."},
            },
            {
                "node_key": "new_handoff",
                "node_type": "handoff",
                "config": {"note": "New customer — share pricing + onboarding link."},
            },
        ],
    },
    "faq_bot": {
        "slug": "faq_bot",
        "name": "FAQ bot",
        "description": "Answer common questions automatically. Customer picks a topic from a list; the bot replies with the answer and ends.",
        "icon": "HelpCircle",
        "trigger_type": "keyword",
        "trigger_config": {"keywords": ["faq", "question", "info"], "match_type": "contains"},
        "entry_node_id": "start",
        "nodes": [
            {"node_key": "start", "node_type": "start", "config": {"next_node_key": "topics"}},
            {
                "node_key": "topics",
                "node_type": "send_list",
                "config": {
                    "text": "What can I help you with?",
                    "button_label": "View topics",
                    "sections": [
                        {
                            "title": "Common questions",
                            "rows": [
                                {"reply_id": "hours", "title": "Opening hours", "next_node_key": "answer_hours"},
                                {"reply_id": "pricing", "title": "Pricing", "next_node_key": "answer_pricing"},
                                {"reply_id": "refunds", "title": "Refund policy", "next_node_key": "answer_refunds"},
                            ],
                        },
                        {
                            "title": "Other",
                            "rows": [
                                {"reply_id": "human", "title": "Talk to a human", "next_node_key": "human_handoff"},
                            ],
                        },
                    ],
                },
            },
            {
                "node_key": "answer_hours",
                "node_type": "send_message",
                "config": {"text": "We're open Mon–Fri, 9am–6pm local time. Weekend support is limited to urgent issues.", "next_node_key": "end"},
            },
            {
                "node_key": "answer_pricing",
                "node_type": "send_message",
                "config": {"text": "Our pricing starts at $9/mo. Visit https://example.com/pricing for the full breakdown.", "next_node_key": "end"},
            },
            {
                "node_key": "answer_refunds",
                "node_type": "send_message",
                "config": {"text": "Refunds are honored within 30 days of purchase. Reply with your order number and we'll process it.", "next_node_key": "end"},
            },
            {
                "node_key": "human_handoff",
                "node_type": "handoff",
                "config": {"note": "Customer asked to talk to a human from the FAQ bot."},
            },
            {"node_key": "end", "node_type": "end", "config": {}},
        ],
    },
    "lead_capture": {
        "slug": "lead_capture",
        "name": "Lead capture",
        "description": "Greet first-time inbounds, capture name + email + company, then hand off to sales with the answers in the note.",
        "icon": "UserPlus",
        "trigger_type": "first_inbound_message",
        "trigger_config": {},
        "entry_node_id": "start",
        "nodes": [
            {"node_key": "start", "node_type": "start", "config": {"next_node_key": "intro"}},
            {
                "node_key": "intro",
                "node_type": "send_message",
                "config": {"text": "Welcome! 👋 I'll ask a few quick questions so we can get you to the right person.", "next_node_key": "ask_name"},
            },
            {
                "node_key": "ask_name",
                "node_type": "collect_input",
                "config": {"prompt_text": "What's your name?", "var_key": "name", "next_node_key": "ask_email"},
            },
            {
                "node_key": "ask_email",
                "node_type": "collect_input",
                "config": {"prompt_text": "Thanks {{vars.name}}! What's your work email?", "var_key": "email", "next_node_key": "ask_company"},
            },
            {
                "node_key": "ask_company",
                "node_type": "collect_input",
                "config": {"prompt_text": "Almost done — what's your company name?", "var_key": "company", "next_node_key": "handoff"},
            },
            {
                "node_key": "handoff",
                "node_type": "handoff",
                "config": {"note": "New lead — name={{vars.name}}, email={{vars.email}}, company={{vars.company}}."},
            },
        ],
    },
}


def get_flow_template(slug: str) -> Optional[dict[str, Any]]:
    return FLOW_TEMPLATES.get(slug)


def list_flow_templates() -> list[dict[str, Any]]:
    return list(FLOW_TEMPLATES.values())


# ------------------------------------------------------------
# Save-time activation validator
# ------------------------------------------------------------


def _outgoing_edges(node: dict[str, Any]) -> list[str]:
    nt = node.get("node_type")
    cfg = node.get("config") or {}
    if nt in ("start", "send_message", "collect_input", "set_tag"):
        return [cfg["next_node_key"]] if cfg.get("next_node_key") else []
    if nt == "condition":
        out: list[str] = []
        if cfg.get("true_next"):
            out.append(cfg["true_next"])
        if cfg.get("false_next"):
            out.append(cfg["false_next"])
        return out
    if nt == "send_buttons":
        return [b["next_node_key"] for b in (cfg.get("buttons") or []) if b.get("next_node_key")]
    if nt == "send_list":
        out = []
        for s in cfg.get("sections") or []:
            for r in s.get("rows") or []:
                if r.get("next_node_key"):
                    out.append(r["next_node_key"])
        return out
    return []


def _reachable_from_entry(entry_key: str, nodes: list[dict[str, Any]]) -> set[str]:
    by_key = {n["node_key"]: n for n in nodes}
    visited: set[str] = set()
    queue = deque([entry_key])
    while queue:
        key = queue.popleft()
        if key in visited:
            continue
        visited.add(key)
        node = by_key.get(key)
        if not node:
            continue
        for nxt in _outgoing_edges(node):
            if nxt not in visited:
                queue.append(nxt)
    return visited


def validate_flow_for_activation(
    flow: dict[str, Any], nodes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if not (flow.get("name") or "").strip():
        issues.append({"severity": "error", "scope": "flow", "field": "name", "message": "Flow name is required."})

    t_type = flow.get("trigger_type")
    t_cfg = flow.get("trigger_config") or {}
    if t_type == "keyword":
        kws = t_cfg.get("keywords")
        if not isinstance(kws, list) or len(kws) == 0:
            issues.append({"severity": "error", "scope": "trigger", "field": "trigger_config.keywords", "message": "Keyword triggers need at least one keyword."})
        else:
            blanks = sum(1 for k in kws if not isinstance(k, str) or not k.strip())
            if blanks > 0:
                issues.append({"severity": "warning", "scope": "trigger", "field": "trigger_config.keywords", "message": f"{blanks} keyword{' is' if blanks == 1 else 's are'} blank — they won't match anything."})

    entry_id = flow.get("entry_node_id")
    if not entry_id:
        issues.append({"severity": "error", "scope": "flow", "field": "entry_node_id", "message": "Pick an entry node before activating."})

    keys = {n["node_key"] for n in nodes}
    if not nodes:
        issues.append({"severity": "error", "scope": "flow", "message": "A flow needs at least one node before activation."})
    if entry_id and entry_id not in keys:
        issues.append({"severity": "error", "scope": "flow", "field": "entry_node_id", "message": f'Entry node "{entry_id}" doesn\'t exist.'})

    seen: set[str] = set()
    for n in nodes:
        nk = n["node_key"]
        if nk in seen:
            issues.append({"severity": "error", "scope": "node", "node_key": nk, "message": f'Duplicate node_key "{nk}".'})
        seen.add(nk)
        _validate_flow_node(n, keys, issues)

    if entry_id and entry_id in keys:
        reached = _reachable_from_entry(entry_id, nodes)
        for n in nodes:
            if n["node_key"] not in reached:
                issues.append({"severity": "warning", "scope": "node", "node_key": n["node_key"], "message": f'Node "{n["node_key"]}" is unreachable from the entry node.'})

    return issues


def _validate_flow_node(
    node: dict[str, Any], known_keys: set[str], issues: list[dict[str, Any]]
) -> None:
    nk = node["node_key"]
    nt = node["node_type"]
    cfg = node.get("config") or {}

    def add_err(field: Optional[str], msg: str, severity: str = "error") -> None:
        item: dict[str, Any] = {"severity": severity, "scope": "node", "node_key": nk, "message": msg}
        if field:
            item["field"] = field
        issues.append(item)

    if nt == "start":
        nxt = cfg.get("next_node_key")
        if not nxt:
            add_err("next_node_key", "Start node must point to a next node.")
        elif nxt not in known_keys:
            add_err("next_node_key", f'Start points to non-existent node "{nxt}".')
    elif nt == "send_message":
        if not (cfg.get("text") or "").strip():
            add_err("text", "Send-message node needs a text body.")
        nxt = cfg.get("next_node_key")
        if not nxt:
            add_err("next_node_key", "Send-message node must point to a next node.")
        elif nxt not in known_keys:
            add_err("next_node_key", f'Send-message points to non-existent node "{nxt}".')
    elif nt == "send_buttons":
        if not (cfg.get("text") or "").strip():
            add_err("text", "Send-buttons node needs a text body.")
        btns = cfg.get("buttons") or []
        if len(btns) < 1:
            add_err("buttons", "Send-buttons needs at least one button.")
        if len(btns) > INTERACTIVE_LIMITS["max_buttons"]:
            add_err("buttons", f"WhatsApp allows at most {INTERACTIVE_LIMITS['max_buttons']} buttons per message.")
        seen_ids: set[str] = set()
        for i, b in enumerate(btns):
            f = f"buttons.{i}"
            rid = (b.get("reply_id") or "").strip()
            if not rid:
                add_err(f"{f}.reply_id", f"Button {i + 1} needs a reply id.")
            elif rid in seen_ids:
                add_err(f"{f}.reply_id", f'Duplicate button reply id "{rid}".')
            if rid:
                seen_ids.add(rid)
            title = b.get("title") or ""
            if not title.strip():
                add_err(f"{f}.title", f"Button {i + 1} needs a title.")
            elif len(title) > INTERACTIVE_LIMITS["button_title_max_length"]:
                add_err(f"{f}.title", f"Button {i + 1} title is over {INTERACTIVE_LIMITS['button_title_max_length']} chars (WhatsApp limit).")
            nxt = b.get("next_node_key")
            if not nxt:
                add_err(f"{f}.next_node_key", f"Button {i + 1} needs a next node.")
            elif nxt not in known_keys:
                add_err(f"{f}.next_node_key", f'Button {i + 1} points to non-existent node "{nxt}".')
    elif nt == "send_list":
        if not (cfg.get("text") or "").strip():
            add_err("text", "Send-list node needs a text body.")
        if not (cfg.get("button_label") or "").strip():
            add_err("button_label", "Send-list needs a button label (the tap-to-expand text).")
        sections = cfg.get("sections") or []
        total_rows = sum(len(s.get("rows") or []) for s in sections)
        if total_rows < 1:
            add_err("sections", "Send-list needs at least one row.")
        if total_rows > INTERACTIVE_LIMITS["max_list_rows_total"]:
            add_err("sections", f"Send-list allows at most {INTERACTIVE_LIMITS['max_list_rows_total']} rows total across sections.")
        seen_ids = set()
        for si, sec in enumerate(sections):
            for ri, row in enumerate(sec.get("rows") or []):
                f = f"sections.{si}.rows.{ri}"
                rid = (row.get("reply_id") or "").strip()
                if not rid:
                    add_err(f"{f}.reply_id", f"Row {ri + 1} in section {si + 1} needs a reply id.")
                elif rid in seen_ids:
                    add_err(f"{f}.reply_id", f'Duplicate list row id "{rid}".')
                if rid:
                    seen_ids.add(rid)
                title = row.get("title") or ""
                if not title.strip():
                    add_err(f"{f}.title", f"Row {ri + 1} needs a title.")
                elif len(title) > INTERACTIVE_LIMITS["list_row_title_max_length"]:
                    add_err(f"{f}.title", f"Row {ri + 1} title exceeds {INTERACTIVE_LIMITS['list_row_title_max_length']} chars.")
                desc = row.get("description") or ""
                if desc and len(desc) > INTERACTIVE_LIMITS["list_row_description_max_length"]:
                    add_err(f"{f}.description", f"Row {ri + 1} description exceeds {INTERACTIVE_LIMITS['list_row_description_max_length']} chars.")
                nxt = row.get("next_node_key")
                if not nxt:
                    add_err(f"{f}.next_node_key", f"Row {ri + 1} needs a next node.")
                elif nxt not in known_keys:
                    add_err(f"{f}.next_node_key", f'Row {ri + 1} points to non-existent node "{nxt}".')
    elif nt == "collect_input":
        if not (cfg.get("prompt_text") or "").strip():
            add_err("prompt_text", "Collect-input needs a prompt to send the customer.")
        vk = (cfg.get("var_key") or "").strip()
        if not vk:
            add_err("var_key", "Collect-input needs a var_key to store the answer under.")
        elif not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", vk):
            add_err("var_key", f'var_key "{vk}" must be alphanumeric+underscore and start with a letter or underscore.')
        nxt = cfg.get("next_node_key")
        if not nxt:
            add_err("next_node_key", "Collect-input must point to a next node.")
        elif nxt not in known_keys:
            add_err("next_node_key", f'Collect-input points to non-existent node "{nxt}".')
    elif nt == "condition":
        if cfg.get("subject") not in ("var", "tag", "contact_field"):
            add_err("subject", "Condition needs a subject (var / tag / contact_field).")
        if not (cfg.get("subject_key") or "").strip():
            add_err("subject_key", "Condition needs a subject_key (var name, tag id, or field name).")
        op = cfg.get("operator")
        if op not in ("equals", "contains", "present", "absent"):
            add_err("operator", "Condition needs an operator.")
        elif op in ("equals", "contains") and not cfg.get("value"):
            add_err("value", f'Operator "{op}" usually expects a comparison value — empty value will only match empty subjects.', severity="warning")
        for br in ("true_next", "false_next"):
            key = cfg.get(br)
            if not key:
                add_err(br, f'Condition needs a node for the "{"true" if br == "true_next" else "false"}" branch.')
            elif key not in known_keys:
                add_err(br, f'Condition\'s "{br}" points to non-existent node "{key}".')
    elif nt == "set_tag":
        if cfg.get("mode") not in ("add", "remove"):
            add_err("mode", "Set-tag needs a mode (add or remove).")
        if not cfg.get("tag_id"):
            add_err("tag_id", "Set-tag needs a tag to apply.")
        nxt = cfg.get("next_node_key")
        if not nxt:
            add_err("next_node_key", "Set-tag must point to a next node.")
        elif nxt not in known_keys:
            add_err("next_node_key", f'Set-tag points to non-existent node "{nxt}".')
    elif nt in ("handoff", "end"):
        pass
    else:
        add_err(None, f'Unknown node type "{nt}".')


# ------------------------------------------------------------
# Flows Meta senders
# ------------------------------------------------------------


async def _flow_send_meta(
    *,
    kind: str,
    user_id: str,
    conversation_id: str,
    contact_id: str,
    body_text: str,
    buttons: Optional[list[dict[str, str]]] = None,
    button_label: Optional[str] = None,
    sections: Optional[list[dict[str, Any]]] = None,
    header_text: Optional[str] = None,
    footer_text: Optional[str] = None,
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

    working_phone = sanitized
    wa_message_id = ""
    last_error: Optional[Exception] = None
    for v in phone_variants(sanitized):
        try:
            if kind == "text":
                r = await send_text_message(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=v,
                    text=body_text,
                )
            elif kind == "buttons":
                r = await send_interactive_buttons(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=v,
                    body_text=body_text,
                    buttons=buttons or [],
                    header_text=header_text,
                    footer_text=footer_text,
                )
            else:
                r = await send_interactive_list(
                    phone_number_id=config["phone_number_id"],
                    access_token=access_token,
                    to=v,
                    body_text=body_text,
                    button_label=button_label or "Options",
                    sections=sections or [],
                    header_text=header_text,
                    footer_text=footer_text,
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
            "content_type": "text" if kind == "text" else "interactive",
            "content_text": body_text,
            "message_id": wa_message_id,
            "status": "sent",
        }
    ).execute()

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.table("conversations").update(
        {
            "last_message_text": body_text,
            "last_message_at": now_iso,
            "updated_at": now_iso,
        }
    ).eq("id", conversation_id).execute()

    return {"whatsapp_message_id": wa_message_id}


# ------------------------------------------------------------
# Runtime runner
# ------------------------------------------------------------


def _match_reply_id(node: dict[str, Any], reply_id: str) -> Optional[str]:
    nt = node["node_type"]
    cfg = node.get("config") or {}
    if nt == "send_buttons":
        for b in cfg.get("buttons") or []:
            if b.get("reply_id") == reply_id:
                return b.get("next_node_key")
    elif nt == "send_list":
        for sec in cfg.get("sections") or []:
            for r in sec.get("rows") or []:
                if r.get("reply_id") == reply_id:
                    return r.get("next_node_key")
    return None


def _matches_keyword_trigger(text: str, cfg: dict[str, Any]) -> bool:
    kws = cfg.get("keywords") or []
    if not text or not kws:
        return False
    match_type = cfg.get("match_type") or "contains"
    cs = bool(cfg.get("case_sensitive"))
    hay = text if cs else text.lower()
    for raw in kws:
        if not raw:
            continue
        needle = raw if cs else str(raw).lower()
        if (hay == needle) if match_type == "exact" else (needle in hay):
            return True
    return False


def _interpolate_vars(template: str, vars_map: dict[str, Any]) -> str:
    if not template:
        return ""
    return re.sub(
        r"\{\{vars\.([a-zA-Z0-9_]+)\}\}",
        lambda m: "" if vars_map.get(m.group(1)) is None else str(vars_map.get(m.group(1))),
        template,
    )


def _log_event(
    flow_run_id: str,
    event_type: str,
    node_key: Optional[str],
    payload: Optional[dict[str, Any]] = None,
) -> None:
    try:
        supabase_admin().table("flow_run_events").insert(
            {
                "flow_run_id": flow_run_id,
                "event_type": event_type,
                "node_key": node_key,
                "payload": payload or {},
            }
        ).execute()
    except Exception as exc:
        logger.error("[flows] logEvent error: %s", exc)


def _end_run(run_id: str, status: str, reason: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    supabase_admin().table("flow_runs").update(
        {"status": status, "ended_at": now_iso, "end_reason": reason}
    ).eq("id", run_id).execute()


def _advance_current_node_key(
    run_id: str, expected_old: Optional[str], new_key: str
) -> bool:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    q = (
        supabase_admin()
        .table("flow_runs")
        .update({"current_node_key": new_key, "last_advanced_at": now_iso})
        .eq("id", run_id)
        .eq("status", "active")
    )
    if expected_old is None:
        q = q.is_("current_node_key", "null")
    else:
        q = q.eq("current_node_key", expected_old)
    res = q.execute()
    return bool(res.data)


def _evaluate_condition_node(run: dict[str, Any], cfg: dict[str, Any]) -> bool:
    db = supabase_admin()
    subject = cfg.get("subject")
    skey = cfg.get("subject_key")
    subject_val: Optional[str] = None
    if subject == "var":
        v = (run.get("vars") or {}).get(skey)
        subject_val = None if v is None else str(v)
    elif subject == "tag":
        res = (
            db.table("contact_tags")
            .select("contact_id", count="exact")
            .eq("contact_id", run["contact_id"])
            .eq("tag_id", skey)
            .limit(1)
            .execute()
        )
        subject_val = skey if (res.count or 0) > 0 else None
    else:
        if skey not in ("name", "email", "phone", "company"):
            raise ValueError(f"unsupported contact_field: {skey}")
        res = (
            db.table("contacts")
            .select(skey)
            .eq("id", run["contact_id"])
            .limit(1)
            .execute()
        )
        raw = res.data[0].get(skey) if res.data else None
        subject_val = raw if isinstance(raw, str) and len(raw) > 0 else None

    op = cfg.get("operator")
    cval = cfg.get("value") or ""
    if op == "present":
        return subject_val is not None and subject_val != ""
    if op == "absent":
        return subject_val is None or subject_val == ""
    if op == "equals":
        return subject_val is not None and subject_val == cval
    if op == "contains":
        return subject_val is not None and cval in subject_val
    return False


async def _send_buttons_and_suspend(run: dict[str, Any], node: dict[str, Any]) -> None:
    cfg = node.get("config") or {}
    r = await _flow_send_meta(
        kind="buttons",
        user_id=run["user_id"],
        conversation_id=run["conversation_id"],
        contact_id=run["contact_id"],
        body_text=cfg.get("text", ""),
        header_text=cfg.get("header_text"),
        footer_text=cfg.get("footer_text"),
        buttons=[
            {"id": b["reply_id"], "title": b["title"]}
            for b in (cfg.get("buttons") or [])
        ],
    )
    wamid = r["whatsapp_message_id"]
    _log_event(run["id"], "message_sent", node["node_key"], {"node_type": "send_buttons", "whatsapp_message_id": wamid})
    msg_res = supabase_admin().table("messages").select("id").eq("message_id", wamid).limit(1).execute()
    msg_id = msg_res.data[0]["id"] if msg_res.data else None
    supabase_admin().table("flow_runs").update({"last_prompt_message_id": msg_id}).eq("id", run["id"]).execute()


async def _send_list_and_suspend(run: dict[str, Any], node: dict[str, Any]) -> None:
    cfg = node.get("config") or {}
    r = await _flow_send_meta(
        kind="list",
        user_id=run["user_id"],
        conversation_id=run["conversation_id"],
        contact_id=run["contact_id"],
        body_text=cfg.get("text", ""),
        button_label=cfg.get("button_label", "Options"),
        header_text=cfg.get("header_text"),
        footer_text=cfg.get("footer_text"),
        sections=[
            {
                "title": s.get("title"),
                "rows": [
                    {
                        "id": row["reply_id"],
                        "title": row["title"],
                        "description": row.get("description"),
                    }
                    for row in (s.get("rows") or [])
                ],
            }
            for s in (cfg.get("sections") or [])
        ],
    )
    wamid = r["whatsapp_message_id"]
    _log_event(run["id"], "message_sent", node["node_key"], {"node_type": "send_list", "whatsapp_message_id": wamid})
    msg_res = supabase_admin().table("messages").select("id").eq("message_id", wamid).limit(1).execute()
    msg_id = msg_res.data[0]["id"] if msg_res.data else None
    supabase_admin().table("flow_runs").update({"last_prompt_message_id": msg_id}).eq("id", run["id"]).execute()


async def _advance_from_node_key(
    run: dict[str, Any],
    start_node_key: str,
    nodes: dict[str, dict[str, Any]],
) -> str:
    db = supabase_admin()
    current_key: Optional[str] = start_node_key

    for _ in range(64):
        if not current_key:
            _log_event(run["id"], "error", None, {"reason": "next_node_key was null mid-advance"})
            _end_run(run["id"], "failed", "missing_next_node")
            return "completed"
        node = nodes.get(current_key)
        if not node:
            _log_event(run["id"], "error", current_key, {"reason": "node_not_found"})
            _end_run(run["id"], "failed", "node_not_found")
            return "completed"

        nt = node["node_type"]
        cfg = node.get("config") or {}
        _log_event(run["id"], "node_entered", node["node_key"], {"node_type": nt})

        if nt == "start":
            current_key = cfg.get("next_node_key")
            continue
        if nt == "send_message":
            try:
                r = await _flow_send_meta(
                    kind="text",
                    user_id=run["user_id"],
                    conversation_id=run["conversation_id"],
                    contact_id=run["contact_id"],
                    body_text=_interpolate_vars(cfg.get("text", ""), run.get("vars") or {}),
                )
                _log_event(run["id"], "message_sent", node["node_key"], {"node_type": "send_message", "whatsapp_message_id": r["whatsapp_message_id"]})
            except Exception as err:
                _log_event(run["id"], "error", node["node_key"], {"reason": "send_text_failed", "detail": str(err)})
                _end_run(run["id"], "failed", "send_text_failed")
                return "completed"
            current_key = cfg.get("next_node_key")
            continue
        if nt == "collect_input":
            try:
                r = await _flow_send_meta(
                    kind="text",
                    user_id=run["user_id"],
                    conversation_id=run["conversation_id"],
                    contact_id=run["contact_id"],
                    body_text=_interpolate_vars(cfg.get("prompt_text", ""), run.get("vars") or {}),
                )
                wamid = r["whatsapp_message_id"]
                _log_event(run["id"], "message_sent", node["node_key"], {"node_type": "collect_input", "whatsapp_message_id": wamid})
                msg_res = db.table("messages").select("id").eq("message_id", wamid).limit(1).execute()
                msg_id = msg_res.data[0]["id"] if msg_res.data else None
                db.table("flow_runs").update({"last_prompt_message_id": msg_id}).eq("id", run["id"]).execute()
            except Exception as err:
                _log_event(run["id"], "error", node["node_key"], {"reason": "collect_input_prompt_failed", "detail": str(err)})
                _end_run(run["id"], "failed", "collect_input_prompt_failed")
                return "completed"
            if not _advance_current_node_key(run["id"], run.get("current_node_key"), node["node_key"]):
                _log_event(run["id"], "error", node["node_key"], {"reason": "lost_race_during_advance"})
            return "advanced"
        if nt == "condition":
            try:
                branch = "true" if _evaluate_condition_node(run, cfg) else "false"
            except Exception as err:
                _log_event(run["id"], "error", node["node_key"], {"reason": "condition_evaluation_failed", "detail": str(err)})
                _end_run(run["id"], "failed", "condition_evaluation_failed")
                return "completed"
            current_key = cfg.get("true_next") if branch == "true" else cfg.get("false_next")
            _log_event(run["id"], "node_entered", node["node_key"], {"condition_result": branch, "advancing_to": current_key})
            continue
        if nt == "set_tag":
            try:
                if cfg.get("mode") == "add":
                    db.table("contact_tags").upsert(
                        {"contact_id": run["contact_id"], "tag_id": cfg["tag_id"]},
                        on_conflict="contact_id,tag_id",
                    ).execute()
                else:
                    db.table("contact_tags").delete().eq("contact_id", run["contact_id"]).eq("tag_id", cfg["tag_id"]).execute()
            except Exception as err:
                _log_event(run["id"], "error", node["node_key"], {"reason": "set_tag_failed", "detail": str(err)})
            current_key = cfg.get("next_node_key")
            continue
        if nt == "send_buttons":
            await _send_buttons_and_suspend(run, node)
            if not _advance_current_node_key(run["id"], run.get("current_node_key"), node["node_key"]):
                _log_event(run["id"], "error", node["node_key"], {"reason": "lost_race_during_advance"})
            return "advanced"
        if nt == "send_list":
            await _send_list_and_suspend(run, node)
            if not _advance_current_node_key(run["id"], run.get("current_node_key"), node["node_key"]):
                _log_event(run["id"], "error", node["node_key"], {"reason": "lost_race_during_advance"})
            return "advanced"
        if nt == "handoff":
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            conv_update: dict[str, Any] = {"status": "pending", "updated_at": now_iso}
            if cfg.get("assign_to"):
                conv_update["assigned_agent_id"] = cfg["assign_to"]
            if run.get("conversation_id"):
                db.table("conversations").update(conv_update).eq("id", run["conversation_id"]).execute()
            _log_event(run["id"], "handoff", node["node_key"], {"note": cfg.get("note"), "assigned_to": cfg.get("assign_to")})
            _end_run(run["id"], "handed_off", "handoff_node")
            return "handed_off"
        if nt == "end":
            _log_event(run["id"], "completed", node["node_key"])
            _end_run(run["id"], "completed", "end_node")
            return "completed"

        _log_event(run["id"], "error", node["node_key"], {"reason": f"unknown_node_type:{nt}"})
        _end_run(run["id"], "failed", "unknown_node_type")
        return "completed"

    _log_event(run["id"], "error", current_key, {"reason": "advance_loop_safety_break"})
    _end_run(run["id"], "failed", "advance_loop_overflow")
    return "completed"


async def dispatch_inbound_to_flows(
    *,
    user_id: str,
    contact_id: str,
    conversation_id: str,
    message: dict[str, Any],
    is_first_inbound_message: bool,
) -> dict[str, Any]:
    db = supabase_admin()
    try:
        active_res = (
            db.table("flow_runs")
            .select("*")
            .eq("user_id", user_id)
            .eq("contact_id", contact_id)
            .eq("status", "active")
            .order("started_at", desc=True)
            .limit(1)
            .execute()
        )
        active_run = active_res.data[0] if active_res.data else None

        if active_run:
            # Idempotency check
            all_runs = (
                db.table("flow_runs")
                .select("id")
                .eq("user_id", user_id)
                .eq("contact_id", contact_id)
                .execute()
            )
            run_ids = [r["id"] for r in (all_runs.data or [])]
            if run_ids and message.get("meta_message_id"):
                dupe = (
                    db.table("flow_run_events")
                    .select("id", count="exact")
                    .in_("flow_run_id", run_ids)
                    .eq("event_type", "reply_received")
                    .filter("payload->>meta_message_id", "eq", message["meta_message_id"])
                    .limit(1)
                    .execute()
                )
                if (dupe.count or 0) > 0:
                    return {
                        "consumed": True,
                        "flow_run_id": active_run["id"],
                        "outcome": "duplicate_inbound_ignored",
                    }

            nodes_res = (
                db.table("flow_nodes")
                .select("*")
                .eq("flow_id", active_run["flow_id"])
                .execute()
            )
            nodes = {n["node_key"]: n for n in (nodes_res.data or [])}
            return await _handle_reply_for_active_run(active_run, message, nodes)

        # Find entry flow
        if message.get("kind") != "text":
            return {"consumed": False, "outcome": "no_match"}
        flows_res = (
            db.table("flows")
            .select("*")
            .eq("user_id", user_id)
            .eq("status", "active")
            .order("created_at", desc=False)
            .execute()
        )
        matched_flow: Optional[dict[str, Any]] = None
        for flow in flows_res.data or []:
            if flow["trigger_type"] == "keyword":
                if _matches_keyword_trigger(
                    message.get("text", ""), flow.get("trigger_config") or {}
                ):
                    matched_flow = flow
                    break
            elif flow["trigger_type"] == "first_inbound_message" and is_first_inbound_message:
                matched_flow = flow
                break

        if not matched_flow or not matched_flow.get("entry_node_id"):
            return {"consumed": False, "outcome": "no_match"}

        nodes_res = (
            db.table("flow_nodes")
            .select("*")
            .eq("flow_id", matched_flow["id"])
            .execute()
        )
        nodes = {n["node_key"]: n for n in (nodes_res.data or [])}

        try:
            ins_res = (
                db.table("flow_runs")
                .insert(
                    {
                        "flow_id": matched_flow["id"],
                        "user_id": matched_flow["user_id"],
                        "contact_id": contact_id,
                        "conversation_id": conversation_id,
                        "status": "active",
                        "current_node_key": matched_flow["entry_node_id"],
                    }
                )
                .execute()
            )
        except Exception as ins_err:
            if "23505" in str(ins_err) or "duplicate key" in str(ins_err):
                return {"consumed": True, "outcome": "duplicate_inbound_ignored"}
            logger.error("[flows] startNewRun insert error: %s", ins_err)
            return {"consumed": False, "outcome": "no_match"}

        run = ins_res.data[0]
        _log_event(
            run["id"],
            "started",
            matched_flow["entry_node_id"],
            {
                "flow_id": matched_flow["id"],
                "trigger_type": matched_flow["trigger_type"],
                "meta_message_id": message.get("meta_message_id"),
            },
        )
        try:
            db.rpc("increment_flow_execution_count", {"p_flow_id": matched_flow["id"]}).execute()
        except Exception as inc_err:
            logger.error("[flows] execution_count rpc error: %s", inc_err)

        outcome = await _advance_from_node_key(run, matched_flow["entry_node_id"], nodes)
        return {
            "consumed": True,
            "flow_run_id": run["id"],
            "outcome": "started" if outcome == "advanced" else outcome,
        }
    except Exception as exc:
        logger.error("[flows] dispatch_inbound_to_flows threw: %s", exc)
        return {"consumed": False, "outcome": "no_match"}


async def _handle_reply_for_active_run(
    run: dict[str, Any],
    message: dict[str, Any],
    nodes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    db = supabase_admin()
    _log_event(
        run["id"],
        "reply_received",
        run.get("current_node_key"),
        {
            "meta_message_id": message.get("meta_message_id"),
            "reply_kind": message.get("kind"),
            "reply_id": message.get("reply_id") if message.get("kind") == "interactive_reply" else None,
            "text_length": len(message.get("text", "")) if message.get("kind") == "text" else None,
        },
    )

    if not run.get("current_node_key"):
        _end_run(run["id"], "failed", "active_run_missing_current_node")
        return {"consumed": True, "flow_run_id": run["id"], "outcome": "no_match"}

    current_node = nodes.get(run["current_node_key"])
    if not current_node:
        _end_run(run["id"], "failed", "current_node_not_found")
        return {"consumed": True, "flow_run_id": run["id"], "outcome": "no_match"}

    matched: Optional[str] = None
    if message.get("kind") == "interactive_reply" and current_node["node_type"] in ("send_buttons", "send_list"):
        matched = _match_reply_id(current_node, message.get("reply_id", ""))
    elif message.get("kind") == "text" and current_node["node_type"] == "collect_input":
        cfg = current_node.get("config") or {}
        captured = (message.get("text") or "").strip()
        if captured and cfg.get("var_key"):
            new_vars = {**(run.get("vars") or {}), cfg["var_key"]: captured}
            db.table("flow_runs").update({"vars": new_vars, "reprompt_count": 0}).eq("id", run["id"]).execute()
            run["vars"] = new_vars
            run["reprompt_count"] = 0
            _log_event(run["id"], "node_entered", current_node["node_key"], {"captured_key": cfg["var_key"], "captured_length": len(captured)})
            matched = cfg.get("next_node_key")

    if matched:
        if run.get("reprompt_count", 0) != 0:
            db.table("flow_runs").update({"reprompt_count": 0}).eq("id", run["id"]).execute()
            run["reprompt_count"] = 0
        outcome = await _advance_from_node_key(run, matched, nodes)
        return {"consumed": True, "flow_run_id": run["id"], "outcome": outcome}

    flow_res = db.table("flows").select("fallback_policy").eq("id", run["flow_id"]).limit(1).execute()
    raw_policy = flow_res.data[0].get("fallback_policy") if flow_res.data else None
    policy = resolve_fallback_policy(raw_policy)
    new_reprompts = int(run.get("reprompt_count") or 0) + 1
    db.table("flow_runs").update({"reprompt_count": new_reprompts}).eq("id", run["id"]).execute()

    action = decide_fallback(policy, new_reprompts)
    _log_event(run["id"], "fallback_fired", run.get("current_node_key"), {"action": action["type"], "reprompt_count": new_reprompts})

    if action["type"] == "ignore":
        return {"consumed": False, "flow_run_id": run["id"], "outcome": "no_match"}
    if action["type"] == "reprompt":
        if current_node["node_type"] == "send_buttons":
            await _send_buttons_and_suspend(run, current_node)
        elif current_node["node_type"] == "send_list":
            await _send_list_and_suspend(run, current_node)
        elif current_node["node_type"] == "collect_input":
            cfg = current_node.get("config") or {}
            try:
                await _flow_send_meta(
                    kind="text",
                    user_id=run["user_id"],
                    conversation_id=run["conversation_id"],
                    contact_id=run["contact_id"],
                    body_text=_interpolate_vars(cfg.get("prompt_text", ""), run.get("vars") or {}),
                )
            except Exception as err:
                _log_event(run["id"], "error", current_node["node_key"], {"reason": "reprompt_send_failed", "detail": str(err)})
        return {"consumed": True, "flow_run_id": run["id"], "outcome": "fallback_fired"}
    if action["type"] == "handoff":
        if run.get("conversation_id"):
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            db.table("conversations").update({"status": "pending", "updated_at": now_iso}).eq("id", run["conversation_id"]).execute()
        _log_event(run["id"], "handoff", run.get("current_node_key"), {"reason": "fallback_exhausted"})
        _end_run(run["id"], "handed_off", "fallback_exhausted")
        return {"consumed": True, "flow_run_id": run["id"], "outcome": "handed_off"}

    _end_run(run["id"], "completed", "fallback_exhausted_end")
    return {"consumed": True, "flow_run_id": run["id"], "outcome": "completed"}
