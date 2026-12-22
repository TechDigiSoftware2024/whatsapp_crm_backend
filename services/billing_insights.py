"""Approximate INR delivery & billing insights from stored messages."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from services.pg import PgClient as Client

USD_TO_INR = 83.5
PAGE_SIZE = 1000
IN_CHUNK = 150

CHARGED_STATUSES = {"sent", "delivered", "read"}
DELIVERED_STATUSES = {"delivered", "read"}

MESSAGE_RATES: list[dict[str, Any]] = [
    {
        "country": "India",
        "countryCode": "91",
        "marketing": 0.0107,
        "utility": 0.0014,
        "authentication": 0.0014,
        "auth_international": 0.0299,
        "inr": {
            "marketing": 0.8631,
            "utility": 0.115,
            "authentication": 0.115,
            "auth_international": 2.4971,
        },
    },
    {"country": "United States", "countryCode": "1", "marketing": 0.025, "utility": 0.004, "authentication": 0.0135, "auth_international": None},
    {"country": "North America", "countryCode": "1", "marketing": 0.025, "utility": 0.004, "authentication": 0.0135, "auth_international": None},
    {"country": "United Kingdom", "countryCode": "44", "marketing": 0.0529, "utility": 0.022, "authentication": 0.022, "auth_international": None},
    {"country": "United Arab Emirates", "countryCode": "971", "marketing": 0.0516, "utility": 0.0157, "authentication": 0.0157, "auth_international": None},
    {"country": "Saudi Arabia", "countryCode": "966", "marketing": 0.0455, "utility": 0.0118, "authentication": 0.0118, "auth_international": None},
    {"country": "Indonesia", "countryCode": "62", "marketing": 0.0411, "utility": 0.02, "authentication": 0.03, "auth_international": None},
    {"country": "Brazil", "countryCode": "55", "marketing": 0.0625, "utility": 0.008, "authentication": 0.0315, "auth_international": None},
    {"country": "Mexico", "countryCode": "52", "marketing": 0.0436, "utility": 0.01, "authentication": 0.0255, "auth_international": None},
    {"country": "Germany", "countryCode": "49", "marketing": 0.1365, "utility": 0.055, "authentication": 0.0768, "auth_international": None},
    {"country": "France", "countryCode": "33", "marketing": 0.1432, "utility": 0.03, "authentication": 0.0691, "auth_international": None},
    {"country": "Spain", "countryCode": "34", "marketing": 0.0615, "utility": 0.02, "authentication": 0.034, "auth_international": None},
    {"country": "Italy", "countryCode": "39", "marketing": 0.0691, "utility": 0.03, "authentication": 0.0378, "auth_international": None},
    {"country": "Netherlands", "countryCode": "31", "marketing": 0.1597, "utility": 0.05, "authentication": 0.072, "auth_international": None},
    {"country": "Singapore", "countryCode": "65", "marketing": 0.0473, "utility": 0.019, "authentication": 0.019, "auth_international": None},
    {"country": "Malaysia", "countryCode": "60", "marketing": 0.086, "utility": 0.014, "authentication": 0.018, "auth_international": None},
    {"country": "Pakistan", "countryCode": "92", "marketing": 0.0473, "utility": 0.0054, "authentication": 0.023, "auth_international": None},
    {"country": "Nigeria", "countryCode": "234", "marketing": 0.0516, "utility": 0.0067, "authentication": 0.0067, "auth_international": None},
    {"country": "South Africa", "countryCode": "27", "marketing": 0.0379, "utility": 0.0076, "authentication": 0.018, "auth_international": None},
    {"country": "Egypt", "countryCode": "20", "marketing": 0.1073, "utility": 0.0052, "authentication": 0.0052, "auth_international": None},
    {"country": "Turkey", "countryCode": "90", "marketing": 0.0109, "utility": 0.0053, "authentication": 0.0083, "auth_international": None},
    {"country": "Argentina", "countryCode": "54", "marketing": 0.0618, "utility": 0.026, "authentication": 0.026, "auth_international": None},
    {"country": "Colombia", "countryCode": "57", "marketing": 0.0125, "utility": 0.0008, "authentication": 0.0077, "auth_international": None},
    {"country": "Chile", "countryCode": "56", "marketing": 0.0889, "utility": 0.02, "authentication": 0.0527, "auth_international": None},
    {"country": "Peru", "countryCode": "51", "marketing": 0.0703, "utility": 0.02, "authentication": 0.0375, "auth_international": None},
    {"country": "Israel", "countryCode": "972", "marketing": 0.0353, "utility": 0.0053, "authentication": 0.0169, "auth_international": None},
    {"country": "Australia", "countryCode": "61", "marketing": 0.0732, "utility": 0.0113, "authentication": 0.0113, "auth_international": None},
    {"country": "Canada", "countryCode": "1", "marketing": 0.025, "utility": 0.004, "authentication": 0.0135, "auth_international": None},
    {"country": "Hong Kong", "countryCode": "852", "marketing": 0.0725, "utility": 0.0157, "authentication": 0.0157, "auth_international": None},
    {"country": "Other", "countryCode": "", "marketing": 0.0604, "utility": 0.0077, "authentication": 0.0304, "auth_international": None},
]


def _get_market(country: str) -> dict[str, Any]:
    for r in MESSAGE_RATES:
        if r["country"] == country:
            return r
    return MESSAGE_RATES[-1]


def _find_market_by_calling_code(code: str) -> dict[str, Any]:
    normalized = re.sub(r"\D", "", code)
    best: Optional[dict[str, Any]] = None
    for market in MESSAGE_RATES:
        cc = market["countryCode"]
        if not cc or not normalized.startswith(cc):
            continue
        if best is None or len(cc) > len(best["countryCode"]):
            best = market
    return best or MESSAGE_RATES[-1]


def _market_for_phone(phone: Optional[str]) -> dict[str, Any]:
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return _get_market("India")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) == 10 and re.match(r"^[6-9]", digits):
        digits = f"91{digits}"
    return _find_market_by_calling_code(digits)


def _get_per_message_rate_inr(country: str, category: str) -> float:
    if category == "service":
        return 0.0
    market = _get_market(country)
    inr = market.get("inr")
    if inr:
        if category == "auth_international":
            return float(inr.get("auth_international") or inr["authentication"])
        return float(inr[category])
    usd = (
        market.get("auth_international") or market["authentication"]
        if category == "auth_international"
        else market[category]
    )
    return float(usd) * USD_TO_INR


def parse_billing_range(value: Optional[str]) -> str:
    if value in ("30d", "all", "month"):
        return value
    return "month"


def billing_range_start(range_name: str, now: Optional[datetime] = None) -> Optional[str]:
    d = now or datetime.now(timezone.utc)
    if range_name == "all":
        return None
    if range_name == "30d":
        return (d - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")


def billing_period_label(range_name: str, now: Optional[datetime] = None) -> str:
    d = now or datetime.now(timezone.utc)
    if range_name == "all":
        return "All time"
    if range_name == "30d":
        return "Last 30 days"
    return d.strftime("%B %Y")


def _category_for(msg: dict[str, Any]) -> str:
    if msg["contentType"] != "template":
        return "service"
    raw = (msg.get("templateCategory") or "Marketing").strip().lower()
    if raw == "utility":
        return "utility"
    if raw == "authentication":
        market = _market_for_phone(msg.get("phone"))
        return "authentication" if market["country"] == "India" else "auth_international"
    return "marketing"


def build_delivery_insights(messages: list[dict[str, Any]]) -> dict[str, Any]:
    categories: dict[str, dict[str, Any]] = {
        "marketing": {"count": 0, "amountInr": 0.0},
        "utility": {"count": 0, "amountInr": 0.0},
        "authentication": {"count": 0, "amountInr": 0.0},
        "auth_international": {"count": 0, "amountInr": 0.0},
        "service": {"count": 0, "amountInr": 0.0},
    }
    messages_sent = 0
    messages_delivered = 0
    awaiting_delivery = 0
    messages_received = 0
    messages_failed = 0
    approximate_total_inr = 0.0

    for msg in messages:
        sender = msg["senderType"]
        status = msg["status"]
        if sender == "customer":
            if status != "failed":
                messages_received += 1
            continue
        if sender not in ("agent", "bot"):
            continue
        if status == "failed":
            messages_failed += 1
            continue
        if status not in CHARGED_STATUSES:
            continue

        messages_sent += 1
        if status in DELIVERED_STATUSES:
            messages_delivered += 1
        else:
            awaiting_delivery += 1

        cat = _category_for(msg)
        market = _market_for_phone(msg.get("phone"))
        amount = _get_per_message_rate_inr(market["country"], cat)
        categories[cat]["count"] += 1
        categories[cat]["amountInr"] += amount
        approximate_total_inr += amount

    free_service = categories["service"]["count"]
    return {
        "messagesSent": messages_sent,
        "messagesDelivered": messages_delivered,
        "awaitingDelivery": awaiting_delivery,
        "messagesReceived": messages_received,
        "messagesFailed": messages_failed,
        "categories": categories,
        "freeCustomerService": free_service,
        "freeEntryPoint": 0,
        "paidMessages": messages_sent - free_service,
        "approximateTotalInr": approximate_total_inr,
    }


def _fetch_all(make_query: Callable[[int, int], Any]) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        res = make_query(offset, offset + PAGE_SIZE - 1).execute()
        rows = res.data or []
        all_rows.extend(rows)
        if len(rows) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return all_rows


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _collect_messages(
    db: Client,
    user_id: Optional[str],
    range_name: str,
) -> dict[str, list[dict[str, Any]]]:
    since = billing_range_start(range_name)
    grouped: dict[str, list[dict[str, Any]]] = {}

    def conv_query(start: int, end: int):
        q = db.table("conversations").select("id, user_id, contact_id")
        if user_id:
            q = q.eq("user_id", user_id)
        return q.range(start, end)

    conversations = _fetch_all(conv_query)
    if not conversations:
        return grouped

    contact_ids = list({c["contact_id"] for c in conversations if c.get("contact_id")})
    phone_by_contact: dict[str, Optional[str]] = {}
    for ids in _chunks(contact_ids, IN_CHUNK):
        contacts = _fetch_all(
            lambda s, e, ids=ids: db.table("contacts").select("id, phone").in_("id", ids).range(s, e)
        )
        for c in contacts:
            phone_by_contact[c["id"]] = c.get("phone")

    def tmpl_query(start: int, end: int):
        q = db.table("message_templates").select("user_id, name, category")
        if user_id:
            q = q.eq("user_id", user_id)
        return q.range(start, end)

    templates = _fetch_all(tmpl_query)
    cat_by_tmpl: dict[str, str] = {}
    for t in templates:
        cat_by_tmpl[f"{t['user_id']}:{(t.get('name') or '').strip().lower()}"] = t.get("category", "Marketing")

    conv_by_id = {
        c["id"]: {
            "userId": c["user_id"],
            "phone": phone_by_contact.get(c["contact_id"]),
        }
        for c in conversations
    }

    for ids in _chunks([c["id"] for c in conversations], IN_CHUNK):
        def msg_query(start: int, end: int, ids=ids):
            q = (
                db.table("messages")
                .select("conversation_id, sender_type, content_type, template_name, status")
                .in_("conversation_id", ids)
            )
            if since:
                q = q.gte("created_at", since)
            return q.range(start, end)

        for m in _fetch_all(msg_query):
            conv = conv_by_id.get(m["conversation_id"])
            if not conv:
                continue
            tname = (m.get("template_name") or "").strip().lower()
            entry = {
                "senderType": m["sender_type"],
                "contentType": m["content_type"],
                "templateCategory": cat_by_tmpl.get(f"{conv['userId']}:{tname}") if tname else None,
                "status": m["status"],
                "phone": conv["phone"],
            }
            grouped.setdefault(conv["userId"], []).append(entry)

    return grouped


def load_delivery_insights(db: Client, user_id: str, range_name: str) -> dict[str, Any]:
    grouped = _collect_messages(db, user_id, range_name)
    return build_delivery_insights(grouped.get(user_id, []))


def sum_approximate_charges_inr(db: Client, range_name: str) -> float:
    grouped = _collect_messages(db, None, range_name)
    return sum(build_delivery_insights(msgs)["approximateTotalInr"] for msgs in grouped.values())
