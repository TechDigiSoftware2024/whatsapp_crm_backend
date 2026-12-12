"""Tests for free RAG retrieval (no OpenAI)."""

from __future__ import annotations

from services.ai_rag import chunk_text, compose_rag_reply, extract_text_from_bytes, score_chunk, RetrievedChunk


def test_chunk_text_splits_long_content():
    text = "Paragraph one about pricing.\n\n" + ("Delivery is pan India. " * 40)
    chunks = chunk_text(text, chunk_size=200, overlap=40)
    assert len(chunks) >= 2
    assert all(len(c) <= 220 for c in chunks)


def test_score_chunk_prefers_overlap():
    q = "what are your delivery charges"
    high = score_chunk(q, "Our delivery charges are Rs 50 across India.")
    low = score_chunk(q, "We love cricket and monsoon season.")
    assert high > low
    assert high >= 0.28


def test_extract_plain_text():
    data = "Office hours 10 AM to 7 PM.".encode("utf-8")
    assert "Office hours" in extract_text_from_bytes(data, "text/plain", "hours.txt")


def test_compose_rag_reply_english():
    chunk = {
        "content": "Return policy: 7 days for unused products with invoice.",
        "id": "c1",
    }
    reply = compose_rag_reply(
        query="return policy?",
        chunks=[RetrievedChunk(chunk=chunk, score=0.7, document_title="Policy")],
        language="en",
        max_chars=500,
    )
    assert "Return policy" in reply
    assert "Based on our documents" in reply
