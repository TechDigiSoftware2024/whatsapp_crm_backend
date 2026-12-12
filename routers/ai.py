"""AI Chatbot settings, FAQ CRUD, and smart-reply suggestions."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from deps import AuthContext, get_current_user
from services.ai_chatbot import (
    detect_language,
    generate_gpt_reply,
    generate_smart_replies,
    get_or_default_ai_settings,
    list_active_faqs,
    load_recent_conversation_messages,
    match_faq,
    resolve_reply_language,
)
from services.ai_rag import (
    ALLOWED_MIME,
    answer_from_rag,
    delete_document,
    index_document_bytes,
)
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/ai", tags=["ai"])


class AiSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    auto_reply_enabled: Optional[bool] = None
    smart_reply_enabled: Optional[bool] = None
    language_mode: Optional[str] = None
    model: Optional[str] = None
    temperature: Optional[float] = None
    system_prompt: Optional[str] = None
    business_context: Optional[str] = None
    handoff_keywords: Optional[list[str]] = None
    max_reply_chars: Optional[int] = None
    rag_enabled: Optional[bool] = None
    gpt_fallback_enabled: Optional[bool] = None
    rag_min_score: Optional[float] = None


class FaqCreate(BaseModel):
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    keywords: list[str] = Field(default_factory=list)
    language: str = "both"
    is_active: bool = True
    sort_order: int = 0


class FaqUpdate(BaseModel):
    question: Optional[str] = None
    answer: Optional[str] = None
    keywords: Optional[list[str]] = None
    language: Optional[str] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None


class SmartReplyRequest(BaseModel):
    conversation_id: str
    inbound_text: Optional[str] = None
    count: int = 3


class PreviewRequest(BaseModel):
    text: str = Field(min_length=1)
    language: Optional[str] = None


@router.get("/settings")
async def get_settings(auth: AuthContext = Depends(get_current_user)):
    return {"settings": get_or_default_ai_settings(auth.user_id)}


@router.put("/settings")
async def upsert_settings(
    body: AiSettingsUpdate,
    auth: AuthContext = Depends(get_current_user),
):
    db = supabase_admin()
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    if "language_mode" in payload and payload["language_mode"] not in ("auto", "en", "hi"):
        raise HTTPException(status_code=400, detail="language_mode must be auto|en|hi")
    if "temperature" in payload:
        t = float(payload["temperature"])
        if t < 0 or t > 2:
            raise HTTPException(status_code=400, detail="temperature must be 0..2")
        payload["temperature"] = t
    if "max_reply_chars" in payload:
        payload["max_reply_chars"] = max(120, min(4000, int(payload["max_reply_chars"])))
    if "rag_min_score" in payload:
        score = float(payload["rag_min_score"])
        if score < 0.05 or score > 0.95:
            raise HTTPException(status_code=400, detail="rag_min_score must be 0.05..0.95")
        payload["rag_min_score"] = score
    if "handoff_keywords" in payload:
        payload["handoff_keywords"] = [
            str(x).strip() for x in (payload["handoff_keywords"] or []) if str(x).strip()
        ]

    payload["user_id"] = auth.user_id
    existing = (
        db.table("ai_settings")
        .select("id")
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if existing.data:
        res = (
            db.table("ai_settings")
            .update(payload)
            .eq("user_id", auth.user_id)
            .execute()
        )
        row = (res.data or [None])[0]
    else:
        res = db.table("ai_settings").insert(payload).execute()
        row = (res.data or [None])[0]
    if not row:
        # Fallback read
        row = get_or_default_ai_settings(auth.user_id)
    return {"settings": row}


@router.get("/faqs")
async def list_faqs(auth: AuthContext = Depends(get_current_user)):
    db = supabase_admin()
    res = (
        db.table("ai_faqs")
        .select("*")
        .eq("user_id", auth.user_id)
        .order("sort_order", desc=False)
        .order("created_at", desc=False)
        .execute()
    )
    return {"faqs": res.data or []}


@router.post("/faqs")
async def create_faq(body: FaqCreate, auth: AuthContext = Depends(get_current_user)):
    if body.language not in ("en", "hi", "both"):
        raise HTTPException(status_code=400, detail="language must be en|hi|both")
    db = supabase_admin()
    res = (
        db.table("ai_faqs")
        .insert(
            {
                "user_id": auth.user_id,
                "question": body.question.strip(),
                "answer": body.answer.strip(),
                "keywords": [k.strip() for k in body.keywords if k and k.strip()],
                "language": body.language,
                "is_active": body.is_active,
                "sort_order": body.sort_order,
            }
        )
        .execute()
    )
    row = (res.data or [None])[0]
    if not row:
        raise HTTPException(status_code=500, detail="Failed to create FAQ")
    return {"faq": row}


@router.patch("/faqs/{faq_id}")
async def update_faq(
    faq_id: str,
    body: FaqUpdate,
    auth: AuthContext = Depends(get_current_user),
):
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    if "language" in payload and payload["language"] not in ("en", "hi", "both"):
        raise HTTPException(status_code=400, detail="language must be en|hi|both")
    if "question" in payload:
        payload["question"] = str(payload["question"]).strip()
    if "answer" in payload:
        payload["answer"] = str(payload["answer"]).strip()
    if "keywords" in payload:
        payload["keywords"] = [
            str(k).strip() for k in (payload["keywords"] or []) if str(k).strip()
        ]
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")

    db = supabase_admin()
    res = (
        db.table("ai_faqs")
        .update(payload)
        .eq("id", faq_id)
        .eq("user_id", auth.user_id)
        .execute()
    )
    row = (res.data or [None])[0]
    if not row:
        raise HTTPException(status_code=404, detail="FAQ not found")
    return {"faq": row}


@router.delete("/faqs/{faq_id}")
async def delete_faq(faq_id: str, auth: AuthContext = Depends(get_current_user)):
    db = supabase_admin()
    existing = (
        db.table("ai_faqs")
        .select("id")
        .eq("id", faq_id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if not existing.data:
        raise HTTPException(status_code=404, detail="FAQ not found")
    db.table("ai_faqs").delete().eq("id", faq_id).eq("user_id", auth.user_id).execute()
    return {"ok": True}


@router.post("/preview")
async def preview_reply(
    body: PreviewRequest,
    auth: AuthContext = Depends(get_current_user),
):
    settings = get_or_default_ai_settings(auth.user_id)
    language = body.language if body.language in ("en", "hi") else resolve_reply_language(
        settings, body.text
    )
    faqs = list_active_faqs(auth.user_id)
    faq_hit = match_faq(body.text, faqs, language)
    if faq_hit:
        return {
            "source": "faq",
            "language": language,
            "reply": faq_hit.faq.get("answer"),
            "score": faq_hit.score,
            "faq_id": faq_hit.faq.get("id"),
        }

    if settings.get("rag_enabled", True):
        rag = answer_from_rag(
            user_id=auth.user_id,
            query=body.text,
            language=language,
            min_score=float(settings.get("rag_min_score") or 0.28),
            max_chars=int(settings.get("max_reply_chars") or 900),
        )
        if rag:
            return {
                "source": "rag",
                "language": language,
                "reply": rag["reply"],
                "score": rag.get("score"),
                "documents": rag.get("document_titles") or [],
            }

    if not settings.get("gpt_fallback_enabled"):
        raise HTTPException(
            status_code=404,
            detail="No FAQ/RAG match. Upload docs or enable GPT fallback.",
        )
    try:
        reply = await generate_gpt_reply(
            settings=settings,
            inbound_text=body.text,
            language=language,
            faqs=faqs,
        )
        return {"source": "gpt", "language": language, "reply": reply}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/smart-reply")
async def smart_reply(
    body: SmartReplyRequest,
    auth: AuthContext = Depends(get_current_user),
):
    db = supabase_admin()
    conv = (
        db.table("conversations")
        .select("id, user_id")
        .eq("id", body.conversation_id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if not conv.data:
        raise HTTPException(status_code=404, detail="Conversation not found")

    settings = get_or_default_ai_settings(auth.user_id)
    if settings.get("enabled") is False and settings.get("smart_reply_enabled") is False:
        raise HTTPException(status_code=400, detail="Smart Reply is disabled in AI settings")

    inbound = (body.inbound_text or "").strip()
    if not inbound:
        recent_rows = (
            db.table("messages")
            .select("content_text, sender_type")
            .eq("conversation_id", body.conversation_id)
            .eq("sender_type", "customer")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
        inbound = ((recent_rows[0].get("content_text") if recent_rows else "") or "").strip()
    if not inbound:
        raise HTTPException(status_code=400, detail="No customer message to reply to")

    language = resolve_reply_language(settings, inbound)
    faqs = list_active_faqs(auth.user_id)
    recent = load_recent_conversation_messages(body.conversation_id, limit=10)

    suggestions: list[str] = []
    faq_hit = match_faq(inbound, faqs, language, min_score=0.6)
    if faq_hit and (faq_hit.faq.get("answer") or "").strip():
        suggestions.append(str(faq_hit.faq["answer"]).strip())

    rag_matched = False
    if settings.get("rag_enabled", True):
        rag = answer_from_rag(
            user_id=auth.user_id,
            query=inbound,
            language=language,
            min_score=float(settings.get("rag_min_score") or 0.28),
            max_chars=int(settings.get("max_reply_chars") or 900),
        )
        if rag and rag.get("reply"):
            rag_matched = True
            if rag["reply"] not in suggestions:
                suggestions.append(rag["reply"])

    if settings.get("gpt_fallback_enabled"):
        try:
            gpt_suggestions = await generate_smart_replies(
                settings=settings,
                inbound_text=inbound,
                language=language,
                faqs=faqs,
                recent_messages=recent,
                count=max(1, min(5, body.count)),
            )
            for s in gpt_suggestions:
                if s not in suggestions:
                    suggestions.append(s)
        except Exception as exc:
            if not suggestions:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not suggestions:
        raise HTTPException(
            status_code=404,
            detail="No smart replies found from FAQ/RAG. Add FAQs or upload documents.",
        )

    return {
        "language": language,
        "detected_language": detect_language(inbound),
        "inbound_text": inbound,
        "suggestions": suggestions[: max(1, min(5, body.count))],
        "faq_matched": bool(faq_hit),
        "rag_matched": rag_matched,
    }


@router.get("/documents")
async def list_documents(auth: AuthContext = Depends(get_current_user)):
    db = supabase_admin()
    res = (
        db.table("ai_documents")
        .select(
            "id, title, file_name, mime_type, size_bytes, status, error_message, "
            "chunk_count, is_active, created_at, updated_at"
        )
        .eq("user_id", auth.user_id)
        .order("created_at", desc=True)
        .execute()
    )
    return {"documents": res.data or []}


@router.post("/documents")
async def upload_document(
    file: UploadFile = File(...),
    title: str = Form(default=""),
    auth: AuthContext = Depends(get_current_user),
):
    data = await file.read()
    mime = file.content_type or "application/octet-stream"
    name = file.filename or "document.pdf"
    if mime not in ALLOWED_MIME and not name.lower().endswith((".pdf", ".txt", ".md")):
        # Browsers sometimes send application/octet-stream for PDFs
        if name.lower().endswith(".pdf"):
            mime = "application/pdf"
        elif name.lower().endswith(".md"):
            mime = "text/markdown"
        elif name.lower().endswith(".txt"):
            mime = "text/plain"
        else:
            raise HTTPException(
                status_code=400,
                detail="Unsupported file. Upload PDF, TXT, or Markdown.",
            )
    try:
        doc = index_document_bytes(
            user_id=auth.user_id,
            title=(title or name).strip(),
            file_name=name,
            mime_type=mime,
            data=data,
        )
        return {"document": doc}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/documents/{document_id}")
async def remove_document(
    document_id: str,
    auth: AuthContext = Depends(get_current_user),
):
    try:
        delete_document(user_id=auth.user_id, document_id=document_id)
        return {"ok": True}
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/documents/{document_id}")
async def patch_document(
    document_id: str,
    body: dict[str, Any],
    auth: AuthContext = Depends(get_current_user),
):
    payload: dict[str, Any] = {}
    if "is_active" in body:
        payload["is_active"] = bool(body["is_active"])
    if "title" in body and str(body["title"]).strip():
        payload["title"] = str(body["title"]).strip()[:200]
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    db = supabase_admin()
    res = (
        db.table("ai_documents")
        .update(payload)
        .eq("id", document_id)
        .eq("user_id", auth.user_id)
        .execute()
    )
    row = (res.data or [None])[0]
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"document": row}


@router.get("/detect-language")
async def api_detect_language(
    text: str = Query(..., min_length=1),
    auth: AuthContext = Depends(get_current_user),
):
    _ = auth
    return {"language": detect_language(text)}
