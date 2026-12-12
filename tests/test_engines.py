"""Tests for automations validation, flows validation/fallback, and billing insights."""

from __future__ import annotations

from services.automations_engine import (
    AUTOMATION_TEMPLATES,
    get_automation_template,
    validate_steps_for_activation,
    validate_trigger_for_activation,
)
from services.billing_insights import build_delivery_insights, parse_billing_range
from services.flows_engine import (
    decide_fallback,
    get_flow_template,
    list_flow_templates,
    resolve_fallback_policy,
    validate_flow_for_activation,
)


def test_automation_validation_and_templates():
    first_slug = next(iter(AUTOMATION_TEMPLATES.keys()))
    tpl = get_automation_template(first_slug)
    assert tpl is not None

    errors = validate_steps_for_activation([])
    assert len(errors) > 0

    ok_errors = validate_steps_for_activation(
        [
            {
                "id": "s1",
                "step_type": "send_message",
                "step_config": {"text": "Hello!"},
            }
        ]
    )
    assert ok_errors == []

    trig_err = validate_trigger_for_activation("keyword_match", {"keywords": []})
    assert len(trig_err) > 0


def test_flow_fallback_policy():
    policy = resolve_fallback_policy(
        {"on_unknown_reply": "reprompt", "max_reprompts": 2, "on_exhaust": "handoff"}
    )
    assert decide_fallback(policy, 1)["type"] == "reprompt"
    assert decide_fallback(policy, 2)["type"] == "reprompt"
    assert decide_fallback(policy, 3)["type"] == "handoff"


def test_flow_templates_and_validation():
    templates = list_flow_templates()
    assert len(templates) > 0
    first = get_flow_template(templates[0]["slug"])
    assert first is not None

    # Empty graph cannot be activated
    issues = validate_flow_for_activation({"name": "", "trigger_type": "keyword"}, [])
    assert any(i["severity"] == "error" for i in issues)


def test_billing_insights():
    assert parse_billing_range("30d") == "30d"
    assert parse_billing_range("invalid") == "month"

    insights = build_delivery_insights(
        [
            {"senderType": "agent", "status": "delivered", "contentType": "template", "templateCategory": "MARKETING"},
            {"senderType": "agent", "status": "read", "contentType": "template", "templateCategory": "UTILITY"},
            {"senderType": "agent", "status": "failed", "contentType": "template", "templateCategory": "MARKETING"},
            {"senderType": "customer", "status": "delivered", "contentType": "text"},
        ]
    )
    assert insights["messagesSent"] == 2
    assert insights["messagesDelivered"] == 2
    assert insights["messagesFailed"] == 1
    assert insights["messagesReceived"] == 1
