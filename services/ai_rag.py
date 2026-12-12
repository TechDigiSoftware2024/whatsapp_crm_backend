"""RAG knowledge base — PDF/text extract, chunk, retrieve, compose reply (no OpenAI)."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from config import get_settings
from services.ai_chatbot import _normalize, _tokenize, detect_language
from services.supabase_client import supabase_admin

logger = logging.getLogger(__name__)

ALLOWED_MIME = {
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
}
MAX_DOC_BYTES = 8 * 1024 * 1024  # 8 MB
CHUNK_SIZE = 900
CHUNK_OVERLAP = 120


@dataclass
class RetrievedChunk:
    chunk: dict[str, Any]
    score: float
    document_title: str = ""


def get_knowledge_dir() -> Path:
    settings = get_settings()
    raw = (settings.marketing_upload_dir or "").strip()
    if raw:
        base = Path(raw).resolve().parent / "knowledge"
    else:
        base = Path(__file__).resolve().parents[2] / "uploads" / "knowledge"
    base.mkdir(parents=True, exist_ok=True)
    return base


def ensure_user_knowledge_dir(user_id: str) -> Path:
    path = get_knowledge_dir() / user_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def extract_text_from_bytes(data: bytes, mime_type: str, file_name: str = "") -> str:
    mime = (mime_type or "").lower().strip()
    name = (file_name or "").lower()

    if mime in ("text/plain", "text/markdown") or name.endswith((".txt", ".md")):
        for enc in ("utf-8", "utf-16", "latin-1"):
            try:
                return data.decode(enc)
            except Exception:
                continue
        return data.decode("utf-8", errors="ignore")

    if mime == "application/pdf" or name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError(
                "pypdf is required for PDF RAG. Run: pip install pypdf"
            ) from exc
        reader = PdfReader(BytesIO(data))
        parts: list[str] = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                continue
        text = "\n".join(parts).strip()
        if not text:
            raise RuntimeError(
                "Could not extract text from this PDF (it may be scanned/image-only)."
            )
        return text

    raise RuntimeError(f"Unsupported document type: {mime_type or file_name}")


def chunk_text(text: str, *, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    cleaned = re.sub(r"\r\n?", "\n", text or "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return []

    # Prefer paragraph splits, then pack into ~chunk_size windows
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    pieces: list[str] = []
    buf = ""
    for para in paragraphs:
        if len(para) <= chunk_size:
            if not buf:
                buf = para
            elif len(buf) + 2 + len(para) <= chunk_size:
                buf = f"{buf}\n\n{para}"
            else:
                pieces.append(buf)
                buf = para
        else:
            if buf:
                pieces.append(buf)
                buf = ""
            start = 0
            while start < len(para):
                end = min(len(para), start + chunk_size)
                pieces.append(para[start:end].strip())
                if end >= len(para):
                    break
                start = max(end - overlap, start + 1)
    if buf:
        pieces.append(buf)

    # Add sliding overlap copies for long adjacent pieces (light)
    out: list[str] = []
    for p in pieces:
        p = p.strip()
        if p:
            out.append(p)
    return out


def score_chunk(query: str, content: str) -> float:
    q = _normalize(query)
    c = _normalize(content)
    if not q or not c:
        return 0.0

    score = 0.0
    if q in c:
        score = max(score, 0.85)

    q_tokens = _tokenize(q)
    c_tokens = _tokenize(c)
    if q_tokens and c_tokens:
        overlap = len(q_tokens & c_tokens)
        recall = overlap / max(1, len(q_tokens))
        precision = overlap / max(1, len(c_tokens))
        # Weight recall higher for short customer questions
        score = max(score, (0.7 * recall) + (0.3 * precision))

    # Bonus for multi-word phrase hits
    words = [w for w in q.split(" ") if len(w) > 2]
    if len(words) >= 2:
        hits = sum(1 for w in words if w in c)
        score = max(score, hits / len(words) * 0.75)

    return float(min(1.0, score))


def compose_rag_reply(
    *,
    query: str,
    chunks: list[RetrievedChunk],
    language: str,
    max_chars: int = 900,
) -> str:
    if not chunks:
        return ""

    best = chunks[0]
    body = (best.chunk.get("content") or "").strip()
    # Keep reply chat-sized: first 1-2 chunks
    extras: list[str] = []
    used = len(body)
    for extra in chunks[1:3]:
        text = (extra.chunk.get("content") or "").strip()
        if not text or text == body:
            continue
        if used + len(text) + 4 > max_chars:
            break
        extras.append(text)
        used += len(text) + 4

    combined = body
    if extras:
        combined = body + "\n\n" + "\n\n".join(extras)

    if len(combined) > max_chars:
        combined = combined[: max_chars - 1].rstrip() + "…"

    title = (best.document_title or "").strip()
    if language == "hi":
        prefix = "Hamare documents ke hisaab se:\n\n" if title else ""
        suffix = (
            "\n\nAur madad chahiye to 'agent' likhein."
            if best.score < 0.55
            else ""
        )
    else:
        prefix = "Based on our documents:\n\n" if title else ""
        suffix = (
            "\n\nNeed more help? Reply with 'agent'."
            if best.score < 0.55
            else ""
        )

    reply = f"{prefix}{combined}{suffix}".strip()
    if len(reply) > max_chars:
        reply = reply[: max_chars - 1].rstrip() + "…"
    return reply


def list_active_chunks(user_id: str, *, limit: int = 400) -> list[dict[str, Any]]:
    db = supabase_admin()
    # Join document title via separate lookup for simplicity
    docs = (
        db.table("ai_documents")
        .select("id, title, is_active, status")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .eq("status", "ready")
        .execute()
        .data
        or []
    )
    if not docs:
        return []
    doc_map = {d["id"]: d for d in docs}
    doc_ids = list(doc_map.keys())

    chunks_res = (
        db.table("ai_document_chunks")
        .select("id, document_id, user_id, chunk_index, content, token_estimate")
        .eq("user_id", user_id)
        .in_("document_id", doc_ids)
        .order("chunk_index", desc=False)
        .limit(limit)
        .execute()
    )
    rows = []
    for ch in chunks_res.data or []:
        doc = doc_map.get(ch["document_id"]) or {}
        rows.append({**ch, "document_title": doc.get("title") or ""})
    return rows


def retrieve_chunks(
    user_id: str,
    query: str,
    *,
    min_score: float = 0.28,
    top_k: int = 3,
) -> list[RetrievedChunk]:
    chunks = list_active_chunks(user_id)
    scored: list[RetrievedChunk] = []
    for ch in chunks:
        s = score_chunk(query, ch.get("content") or "")
        if s >= min_score:
            scored.append(
                RetrievedChunk(
                    chunk=ch,
                    score=s,
                    document_title=ch.get("document_title") or "",
                )
            )
    scored.sort(key=lambda x: x.score, reverse=True)
    return scored[:top_k]


def index_document_bytes(
    *,
    user_id: str,
    title: str,
    file_name: str,
    mime_type: str,
    data: bytes,
) -> dict[str, Any]:
    if len(data) > MAX_DOC_BYTES:
        raise RuntimeError("Document is too large. Maximum 8 MB.")
    if mime_type not in ALLOWED_MIME and not file_name.lower().endswith(
        (".pdf", ".txt", ".md")
    ):
        raise RuntimeError("Unsupported file. Use PDF, TXT, or MD.")

    text = extract_text_from_bytes(data, mime_type, file_name)
    pieces = chunk_text(text)
    if not pieces:
        raise RuntimeError("No readable text found in document.")

    ext = ALLOWED_MIME.get(mime_type) or Path(file_name).suffix or ".bin"
    stored_name = f"{uuid.uuid4().hex}{ext}"
    user_dir = ensure_user_knowledge_dir(user_id)
    disk_path = user_dir / stored_name
    disk_path.write_bytes(data)
    relative = f"{user_id}/{stored_name}"

    db = supabase_admin()
    doc_ins = (
        db.table("ai_documents")
        .insert(
            {
                "user_id": user_id,
                "title": (title or file_name).strip()[:200],
                "file_name": file_name[:255],
                "mime_type": mime_type or "application/octet-stream",
                "size_bytes": len(data),
                "storage_path": relative,
                "status": "processing",
                "chunk_count": 0,
                "is_active": True,
            }
        )
        .execute()
    )
    doc = (doc_ins.data or [None])[0]
    if not doc:
        raise RuntimeError("Failed to create document row")

    try:
        rows = [
            {
                "document_id": doc["id"],
                "user_id": user_id,
                "chunk_index": idx,
                "content": piece,
                "token_estimate": max(1, len(piece) // 4),
            }
            for idx, piece in enumerate(pieces)
        ]
        # Insert in batches
        for i in range(0, len(rows), 50):
            db.table("ai_document_chunks").insert(rows[i : i + 50]).execute()

        updated = (
            db.table("ai_documents")
            .update({"status": "ready", "chunk_count": len(pieces), "error_message": None})
            .eq("id", doc["id"])
            .eq("user_id", user_id)
            .execute()
        )
        return (updated.data or [doc])[0]
    except Exception as exc:
        db.table("ai_documents").update(
            {"status": "failed", "error_message": str(exc)[:500]}
        ).eq("id", doc["id"]).execute()
        raise


def delete_document(*, user_id: str, document_id: str) -> None:
    db = supabase_admin()
    res = (
        db.table("ai_documents")
        .select("id, storage_path")
        .eq("id", document_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    row = (res.data or [None])[0]
    if not row:
        raise RuntimeError("Document not found")

    db.table("ai_document_chunks").delete().eq("document_id", document_id).eq(
        "user_id", user_id
    ).execute()
    db.table("ai_documents").delete().eq("id", document_id).eq(
        "user_id", user_id
    ).execute()

    try:
        path = get_knowledge_dir() / row["storage_path"]
        if path.exists() and path.is_file():
            path.unlink()
    except Exception as exc:
        logger.warning("[rag] failed to delete file %s: %s", row.get("storage_path"), exc)


def answer_from_rag(
    *,
    user_id: str,
    query: str,
    language: Optional[str] = None,
    min_score: float = 0.28,
    max_chars: int = 900,
) -> Optional[dict[str, Any]]:
    lang = language or detect_language(query)
    hits = retrieve_chunks(user_id, query, min_score=min_score, top_k=3)
    if not hits:
        return None
    reply = compose_rag_reply(
        query=query,
        chunks=hits,
        language=lang,
        max_chars=max_chars,
    )
    if not reply:
        return None
    return {
        "reply": reply,
        "language": lang,
        "score": hits[0].score,
        "chunk_ids": [h.chunk.get("id") for h in hits],
        "document_titles": list(
            dict.fromkeys(h.document_title for h in hits if h.document_title)
        ),
    }
