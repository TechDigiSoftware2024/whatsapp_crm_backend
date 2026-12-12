"""Unit tests for AI language detection and FAQ matching."""

from __future__ import annotations

from services.ai_chatbot import detect_language, match_faq, score_faq, wants_human_handoff


def test_detect_language_english():
    assert detect_language("What are your business hours?") == "en"


def test_detect_language_hindi_devanagari():
    assert detect_language("आपके ऑफिस का समय क्या है?") == "hi"


def test_detect_language_hinglish():
    assert detect_language("Mujhe pricing kya hai batao") == "hi"


def test_faq_match_by_keyword_and_question():
    faqs = [
        {
            "id": "1",
            "question": "What are your timings?",
            "answer": "We are open 10 AM to 7 PM.",
            "keywords": ["hours", "timing", "timings", "समय"],
            "language": "both",
            "is_active": True,
        },
        {
            "id": "2",
            "question": "Do you deliver?",
            "answer": "Yes, pan-India delivery.",
            "keywords": ["delivery", "shipping"],
            "language": "en",
            "is_active": True,
        },
    ]
    hit = match_faq("can you share your timings please", faqs, "en")
    assert hit is not None
    assert hit.faq["id"] == "1"
    assert hit.score >= 0.55

    hi_hit = match_faq("आपका समय क्या है", faqs, "hi")
    assert hi_hit is not None


def test_faq_language_filter():
    faqs = [
        {
            "id": "1",
            "question": "Delivery?",
            "answer": "Yes",
            "keywords": ["delivery"],
            "language": "en",
            "is_active": True,
        }
    ]
    assert score_faq("delivery info", faqs[0], "hi") == 0.0
    assert score_faq("delivery info", faqs[0], "en") > 0.0


def test_handoff_keywords():
    assert wants_human_handoff("I want to talk to an agent", ["agent", "human"]) is True
    assert wants_human_handoff("What is the price?", ["agent", "human"]) is False
