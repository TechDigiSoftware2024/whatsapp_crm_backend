"""AI Chatbot / Smart Reply — language detect, FAQ match, GPT generation."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from config import get_settings
from services.encryption import decrypt
from services.meta_api import send_text_message
from services.phone_utils import (
    is_recipient_not_allowed_error,
    is_valid_e164,
    phone_variants,
    sanitize_phone_for_meta,
)
from services.supabase_client import supabase_admin

logger = logging.getLogger(__name__)

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
WORD_RE = re.compile(r"[a-z0-9\u0900-\u097F]+", re.IGNORECASE)


@dataclass
class FaqMatch:
    faq: dict[str, Any]
    score: float


def detect_language(text: str) -> str:
    """Return 'hi' or 'en' using a lightweight heuristic (no extra ML dependency)."""
    raw = (text or "").strip()
    if not raw:
        return "en"
    devanagari = len(DEVANAGARI_RE.findall(raw))
    latin = len(re.findall(r"[A-Za-z]", raw))
    if devanagari >= 2 and devanagari >= latin:
        return "hi"
    # Common Hinglish / Hindi roman cues
    hinglish_cues = {
        "hai",
        "hain",
        "kya",
        "kaise",
        "kitna",
        "kitne",
        "mujhe",
        "mera",
        "meri",
        "aap",
        "please",
        "kripya",
        "dhanyavad",
        "shukriya",
        "bhai",
        "ji",
        "nahi",
        "haan",
        "kab",
        "kahan",
        "kyun",
        "chahiye",
    }
    tokens = {t.lower() for t in WORD_RE.findall(raw)}
    if len(tokens & hinglish_cues) >= 2 and latin > 0:
        return "hi"
    return "en"


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _tokenize(text: str) -> set[str]:
    return {t for t in WORD_RE.findall(_normalize(text)) if len(t) > 1}


def score_faq(question_text: str, faq: dict[str, Any], language: str) -> float:
    faq_lang = faq.get("language") or "both"
    if faq_lang not in ("both", language):
        return 0.0

    q = _normalize(question_text)
    if not q:
        return 0.0

    faq_q = _normalize(faq.get("question") or "")
    score = 0.0

    if faq_q and (faq_q in q or q in faq_q):
        score = max(score, 0.92)

    q_tokens = _tokenize(q)
    faq_tokens = _tokenize(faq_q)
    if q_tokens and faq_tokens:
        overlap = len(q_tokens & faq_tokens) / max(1, len(faq_tokens))
        score = max(score, overlap)

    keywords = faq.get("keywords") or []
    if isinstance(keywords, list) and keywords:
        kw_hits = 0
        for raw_kw in keywords:
            kw = _normalize(str(raw_kw))
            if not kw:
                continue
            if kw in q or any(kw == t or kw in t for t in q_tokens):
                kw_hits += 1
        if kw_hits:
            score = max(score, min(1.0, 0.45 + 0.2 * kw_hits))

    return score


def match_faq(
    question_text: str,
    faqs: list[dict[str, Any]],
    language: str,
    *,
    min_score: float = 0.55,
) -> Optional[FaqMatch]:
    best: Optional[FaqMatch] = None
    for faq in faqs:
        if not faq.get("is_active", True):
            continue
        s = score_faq(question_text, faq, language)
        if s < min_score:
            continue
        if best is None or s > best.score:
            best = FaqMatch(faq=faq, score=s)
    return best


def wants_human_handoff(text: str, keywords: list[str]) -> bool:
    q = _normalize(text)
    if not q:
        return False
    for raw in keywords or []:
        kw = _normalize(str(raw))
        if kw and kw in q:
            return True
    return False


def get_ai_settings(user_id: str) -> Optional[dict[str, Any]]:
    db = supabase_admin()
    res = (
        db.table("ai_settings")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


_AI_SETTING_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "auto_reply_enabled": False,
    "smart_reply_enabled": True,
    "language_mode": "auto",
    "model": "gpt-4o-mini",
    "temperature": 0.4,
    "system_prompt": (
        "You are a helpful WhatsApp customer-support assistant for a business. "
        "Be concise, friendly, and accurate. Prefer short replies suitable for chat. "
        "If you are unsure, say so and offer to connect the customer with a human agent."
    ),
    "business_context": "",
    "handoff_keywords": [
        "agent",
        "human",
        "support",
        "help desk",
        "talk to person",
        "agent se baat",
        "insan se baat",
        "बात करो",
        "एजेंट",
        "सपोर्ट",
    ],
    "max_reply_chars": 900,
    "rag_enabled": True,
    "gpt_fallback_enabled": False,
    "rag_min_score": 0.28,
}


def get_or_default_ai_settings(user_id: str) -> dict[str, Any]:
    existing = get_ai_settings(user_id)
    merged = {"user_id": user_id, **_AI_SETTING_DEFAULTS}
    if existing:
        merged.update({k: v for k, v in existing.items() if v is not None})
    return merged


def list_active_faqs(user_id: str) -> list[dict[str, Any]]:
    db = supabase_admin()
    res = (
        db.table("ai_faqs")
        .select("*")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .order("sort_order", desc=False)
        .execute()
    )
    return res.data or []


def resolve_reply_language(settings: dict[str, Any], inbound_text: str) -> str:
    mode = (settings.get("language_mode") or "auto").lower()
    if mode in ("en", "hi"):
        return mode
    return detect_language(inbound_text)


def _openai_api_key() -> str:
    return (get_settings().openai_api_key or "").strip()


async def _chat_completion(
    *,
    model: str,
    temperature: float,
    messages: list[dict[str, str]],
) -> str:
    api_key = _openai_api_key()
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not configured. Add it to server/.env or root .env.local."
        )

    async with httpx.AsyncClient(timeout=45.0) as client:
        res = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model or "gpt-4o-mini",
                "temperature": float(temperature if temperature is not None else 0.4),
                "messages": messages,
            },
        )
        if res.status_code >= 400:
            detail = res.text[:500]
            raise RuntimeError(f"OpenAI error {res.status_code}: {detail}")
        data = res.json()
        content = (
            (((data.get("choices") or [{}])[0]).get("message") or {}).get("content")
            or ""
        ).strip()
        if not content:
            raise RuntimeError("OpenAI returned an empty reply")
        return content


def _build_system_prompt(settings: dict[str, Any], language: str, faqs: list[dict[str, Any]]) -> str:
    base = (settings.get("system_prompt") or "").strip()
    context = (settings.get("business_context") or "").strip()
    lang_line = (
        "Reply in Hindi (Devanagari or natural Hinglish if the customer used Roman Hindi)."
        if language == "hi"
        else "Reply in clear, simple English."
    )
    faq_block = ""
    if faqs:
        lines = []
        for f in faqs[:20]:
            lines.append(f"Q: {f.get('question', '').strip()}\nA: {f.get('answer', '').strip()}")
        faq_block = "Known FAQs (prefer these when relevant):\n" + "\n\n".join(lines)

    parts = [base, lang_line]
    if context:
        parts.append(f"Business context:\n{context}")
    if faq_block:
        parts.append(faq_block)
    parts.append(
        "Rules:\n"
        "- Keep replies under 900 characters when possible.\n"
        "- Do not invent prices, policies, or promises not present in the FAQs/context.\n"
        "- If the customer asks for a human agent, acknowledge and say an agent will follow up.\n"
        "- No markdown headings; plain WhatsApp-friendly text only."
    )
    return "\n\n".join(p for p in parts if p)


async def generate_gpt_reply(
    *,
    settings: dict[str, Any],
    inbound_text: str,
    language: str,
    faqs: list[dict[str, Any]],
    recent_messages: Optional[list[dict[str, str]]] = None,
) -> str:
    system = _build_system_prompt(settings, language, faqs)
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for m in recent_messages or []:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:1500]})
    messages.append({"role": "user", "content": inbound_text.strip()[:2000]})

    reply = await _chat_completion(
        model=str(settings.get("model") or "gpt-4o-mini"),
        temperature=float(settings.get("temperature") or 0.4),
        messages=messages,
    )
    max_chars = int(settings.get("max_reply_chars") or 900)
    if max_chars > 0 and len(reply) > max_chars:
        reply = reply[: max_chars - 1].rstrip() + "…"
    return reply


async def generate_smart_replies(
    *,
    settings: dict[str, Any],
    inbound_text: str,
    language: str,
    faqs: list[dict[str, Any]],
    recent_messages: Optional[list[dict[str, str]]] = None,
    count: int = 3,
) -> list[str]:
    system = _build_system_prompt(settings, language, faqs)
    system += (
        f"\n\nReturn exactly {count} alternative short replies the human agent could send. "
        "Return them as a plain numbered list (1. 2. 3.), nothing else."
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for m in (recent_messages or [])[-8:]:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:800]})
    messages.append(
        {
            "role": "user",
            "content": (
                "Customer just said:\n"
                f"{inbound_text.strip()[:1500]}\n\n"
                f"Suggest {count} smart replies."
            ),
        }
    )
    raw = await _chat_completion(
        model=str(settings.get("model") or "gpt-4o-mini"),
        temperature=min(0.7, float(settings.get("temperature") or 0.4) + 0.2),
        messages=messages,
    )
    suggestions: list[str] = []
    for line in raw.splitlines():
        cleaned = re.sub(r"^\s*[\-\*\d]+[\.)]\s*", "", line).strip()
        cleaned = cleaned.strip("\"'` ")
        if cleaned and len(cleaned) > 2:
            suggestions.append(cleaned)
        if len(suggestions) >= count:
            break
    if not suggestions and raw.strip():
        suggestions = [raw.strip()[:900]]
    return suggestions[:count]


def load_recent_conversation_messages(
    conversation_id: str, *, limit: int = 10
) -> list[dict[str, str]]:
    db = supabase_admin()
    res = (
        db.table("messages")
        .select("sender_type, content_text, content_type")
        .eq("conversation_id", conversation_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    rows = list(reversed(res.data or []))
    out: list[dict[str, str]] = []
    for row in rows:
        text = (row.get("content_text") or "").strip()
        if not text:
            continue
        sender = row.get("sender_type")
        if sender == "customer":
            out.append({"role": "user", "content": text})
        elif sender in ("agent", "bot"):
            out.append({"role": "assistant", "content": text})
    return out


def _log_ai_reply(
    *,
    user_id: str,
    conversation_id: Optional[str],
    contact_id: Optional[str],
    source: str,
    detected_language: Optional[str],
    inbound_text: Optional[str],
    reply_text: Optional[str],
    matched_faq_id: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
) -> None:
    try:
        supabase_admin().table("ai_reply_logs").insert(
            {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "contact_id": contact_id,
                "source": source,
                "detected_language": detected_language,
                "inbound_text": (inbound_text or "")[:2000],
                "reply_text": (reply_text or "")[:4000],
                "matched_faq_id": matched_faq_id,
                "meta": meta or {},
            }
        ).execute()
    except Exception as exc:
        logger.warning("[ai] failed to write ai_reply_logs: %s", exc)


async def _send_bot_text(
    *,
    user_id: str,
    contact_id: str,
    conversation_id: str,
    text: str,
) -> Optional[str]:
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
        raise RuntimeError("contact phone missing")

    sanitized = sanitize_phone_for_meta(contact["phone"])
    if not is_valid_e164(sanitized):
        raise RuntimeError(f"invalid contact phone: {contact['phone']}")

    cfg_res = (
        db.table("whatsapp_config")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    config = cfg_res.data[0] if cfg_res.data else None
    if not config:
        raise RuntimeError("WhatsApp not configured")

    access_token = decrypt(config["access_token"])
    working_phone = sanitized
    wa_message_id = ""
    last_error: Optional[Exception] = None
    for v in phone_variants(sanitized):
        try:
            r = await send_text_message(
                phone_number_id=config["phone_number_id"],
                access_token=access_token,
                to=v,
                text=text,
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

    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.table("messages").insert(
        {
            "conversation_id": conversation_id,
            "sender_type": "bot",
            "content_type": "text",
            "content_text": text,
            "message_id": wa_message_id,
            "status": "sent",
            "created_at": now_iso,
        }
    ).execute()
    db.table("conversations").update(
        {
            "last_message_text": text[:500],
            "last_message_at": now_iso,
            "updated_at": now_iso,
        }
    ).eq("id", conversation_id).execute()
    return wa_message_id


def keyword_automation_would_match(user_id: str, message_text: str) -> bool:
    """Avoid double-replies when a keyword automation will also fire."""
    db = supabase_admin()
    autos = (
        db.table("automations")
        .select("id, trigger_config")
        .eq("user_id", user_id)
        .eq("status", "active")
        .eq("trigger_type", "keyword_match")
        .execute()
        .data
        or []
    )
    text = _normalize(message_text)
    if not text:
        return False
    for auto in autos:
        cfg = auto.get("trigger_config") or {}
        keywords = cfg.get("keywords") or []
        match_type = (cfg.get("match_type") or "contains").lower()
        for raw in keywords:
            kw = _normalize(str(raw))
            if not kw:
                continue
            if match_type == "exact" and text == kw:
                return True
            if match_type != "exact" and kw in text:
                return True
    return False


async def handle_inbound_ai_auto_reply(
    *,
    user_id: str,
    contact_id: str,
    conversation_id: str,
    inbound_text: str,
    flow_consumed: bool,
) -> dict[str, Any]:
    """
    Called from the WhatsApp webhook after flows run.
    Returns a small status dict for logging/tests.
    """
    text = (inbound_text or "").strip()
    if flow_consumed or not text:
        return {"ok": False, "reason": "skipped_flow_or_empty"}

    settings = get_ai_settings(user_id)
    if not settings or not settings.get("enabled") or not settings.get("auto_reply_enabled"):
        return {"ok": False, "reason": "disabled"}

    if keyword_automation_would_match(user_id, text):
        return {"ok": False, "reason": "keyword_automation_matched"}

    language = resolve_reply_language(settings, text)
    faqs = list_active_faqs(user_id)

    if wants_human_handoff(text, settings.get("handoff_keywords") or []):
        handoff_msg = (
            "Zaroor — main aapko human agent se connect kar deta/deti hoon. "
            "Kripya thoda intezaar karein."
            if language == "hi"
            else "Of course — I'll connect you with a human agent. Please wait a moment."
        )
        try:
            await _send_bot_text(
                user_id=user_id,
                contact_id=contact_id,
                conversation_id=conversation_id,
                text=handoff_msg,
            )
            # Soft-flag conversation for agents
            try:
                supabase_admin().table("conversations").update(
                    {"status": "open"}
                ).eq("id", conversation_id).execute()
            except Exception:
                pass
            _log_ai_reply(
                user_id=user_id,
                conversation_id=conversation_id,
                contact_id=contact_id,
                source="handoff",
                detected_language=language,
                inbound_text=text,
                reply_text=handoff_msg,
                meta={"reason": "handoff_keyword"},
            )
            return {"ok": True, "source": "handoff", "language": language}
        except Exception as exc:
            logger.error("[ai] handoff send failed: %s", exc)
            return {"ok": False, "reason": f"handoff_send_failed:{exc}"}

    faq_hit = match_faq(text, faqs, language)
    if faq_hit:
        answer = (faq_hit.faq.get("answer") or "").strip()
        if answer:
            try:
                await _send_bot_text(
                    user_id=user_id,
                    contact_id=contact_id,
                    conversation_id=conversation_id,
                    text=answer,
                )
                _log_ai_reply(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    contact_id=contact_id,
                    source="faq",
                    detected_language=language,
                    inbound_text=text,
                    reply_text=answer,
                    matched_faq_id=faq_hit.faq.get("id"),
                    meta={"score": faq_hit.score},
                )
                return {
                    "ok": True,
                    "source": "faq",
                    "language": language,
                    "score": faq_hit.score,
                }
            except Exception as exc:
                logger.error("[ai] FAQ send failed: %s", exc)
                return {"ok": False, "reason": f"faq_send_failed:{exc}"}

    # RAG from uploaded PDFs / text docs (no OpenAI required)
    settings = {**_AI_SETTING_DEFAULTS, **(settings or {})}
    if settings.get("rag_enabled", True):
        try:
            from services.ai_rag import answer_from_rag

            rag = answer_from_rag(
                user_id=user_id,
                query=text,
                language=language,
                min_score=float(settings.get("rag_min_score") or 0.28),
                max_chars=int(settings.get("max_reply_chars") or 900),
            )
            if rag and rag.get("reply"):
                await _send_bot_text(
                    user_id=user_id,
                    contact_id=contact_id,
                    conversation_id=conversation_id,
                    text=rag["reply"],
                )
                _log_ai_reply(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    contact_id=contact_id,
                    source="rag",
                    detected_language=language,
                    inbound_text=text,
                    reply_text=rag["reply"],
                    meta={
                        "score": rag.get("score"),
                        "documents": rag.get("document_titles") or [],
                        "chunk_ids": rag.get("chunk_ids") or [],
                    },
                )
                return {
                    "ok": True,
                    "source": "rag",
                    "language": language,
                    "score": rag.get("score"),
                }
        except Exception as exc:
            logger.error("[ai] RAG auto-reply failed: %s", exc)

    # Optional GPT fallback (off by default — costs money)
    if not settings.get("gpt_fallback_enabled"):
        return {"ok": False, "reason": "no_faq_or_rag_match"}
    if not _openai_api_key():
        return {"ok": False, "reason": "openai_key_missing"}

    try:
        recent = load_recent_conversation_messages(conversation_id, limit=10)
        reply = await generate_gpt_reply(
            settings=settings,
            inbound_text=text,
            language=language,
            faqs=faqs,
            recent_messages=recent,
        )
        await _send_bot_text(
            user_id=user_id,
            contact_id=contact_id,
            conversation_id=conversation_id,
            text=reply,
        )
        _log_ai_reply(
            user_id=user_id,
            conversation_id=conversation_id,
            contact_id=contact_id,
            source="gpt",
            detected_language=language,
            inbound_text=text,
            reply_text=reply,
            meta={"model": settings.get("model")},
        )
        return {"ok": True, "source": "gpt", "language": language}
    except Exception as exc:
        logger.error("[ai] GPT auto-reply failed: %s", exc)
        return {"ok": False, "reason": f"gpt_failed:{exc}"}
