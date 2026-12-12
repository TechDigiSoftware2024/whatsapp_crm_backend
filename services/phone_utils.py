"""WhatsApp phone number sanitization, matching, and retry variants."""

from __future__ import annotations

import re


def sanitize_phone_for_meta(phone: str) -> str:
    if not phone:
        return ""
    return re.sub(r"\D", "", phone)


def normalize_phone(phone: str) -> str:
    if not phone:
        return ""
    return re.sub(r"\D", "", phone)


def phones_match(phone1: str, phone2: str) -> bool:
    n1 = normalize_phone(phone1)
    n2 = normalize_phone(phone2)
    if n1 == n2:
        return True
    if len(n1) >= 8 and len(n2) >= 8:
        return n1[-8:] == n2[-8:]
    return False


def is_valid_e164(phone: str) -> bool:
    return bool(re.match(r"^\+?[1-9]\d{6,14}$", phone))


def phone_variants(sanitized: str) -> list[str]:
    if not sanitized:
        return []
    seen: list[str] = []

    def push(v: str) -> None:
        if v and v not in seen:
            seen.append(v)

    push(sanitized)

    for cc_len in (1, 2, 3):
        if len(sanitized) <= cc_len:
            continue
        cc, rest = sanitized[:cc_len], sanitized[cc_len:]
        if not rest.startswith("0"):
            push(cc + "0" + rest)

    for cc_len in (1, 2, 3):
        if len(sanitized) <= cc_len + 1:
            continue
        cc, rest = sanitized[:cc_len], sanitized[cc_len:]
        if rest.startswith("0"):
            push(cc + rest[1:])

    return seen


def is_recipient_not_allowed_error(message: str) -> bool:
    return bool(
        re.search(r"131030|not in allowed list|not in the allowed list", message, re.I)
    )
