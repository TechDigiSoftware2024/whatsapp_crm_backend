"""Unit tests for campaign analytics aggregation."""

from __future__ import annotations

from services.campaign_analytics import (
    build_campaign_analytics,
    parse_analytics_range,
    range_start_iso,
)


def test_parse_analytics_range_defaults():
    assert parse_analytics_range(None) == "30d"
    assert parse_analytics_range("7d") == "7d"
    assert parse_analytics_range("weird") == "30d"


def test_range_start_iso_all_is_none():
    assert range_start_iso("all") is None
    assert range_start_iso("30d") is not None


def test_build_campaign_analytics_funnel_and_templates():
    rows = [
        {
            "id": "1",
            "name": "Diwali push",
            "template_name": "diwali_offer",
            "status": "completed",
            "total_recipients": 100,
            "sent_count": 100,
            "delivered_count": 90,
            "read_count": 45,
            "replied_count": 9,
            "failed_count": 5,
            "scheduled_at": "2026-12-01T10:00:00Z",
            "created_at": "2026-12-01T09:00:00Z",
        },
        {
            "id": "2",
            "name": "Draft skip",
            "template_name": "diwali_offer",
            "status": "draft",
            "sent_count": 0,
            "delivered_count": 0,
            "read_count": 0,
            "replied_count": 0,
            "failed_count": 0,
            "created_at": "2026-12-02T09:00:00Z",
        },
        {
            "id": "3",
            "name": "Utility nudge",
            "template_name": "order_update",
            "status": "completed",
            "total_recipients": 50,
            "sent_count": 50,
            "delivered_count": 48,
            "read_count": 40,
            "replied_count": 2,
            "failed_count": 1,
            "scheduled_at": "2026-12-03T10:00:00Z",
            "created_at": "2026-12-03T09:00:00Z",
        },
    ]

    data = build_campaign_analytics(rows)
    assert data["totals"]["campaigns"] == 2
    assert data["totals"]["sent"] == 150
    assert data["totals"]["opened"] == 85
    assert data["totals"]["clicked"] == 11
    assert data["totals"]["openRate"] == 61.6  # 85/138 delivered
    assert len(data["templates"]) == 2
    # order_update has higher open rate (40/48) than diwali (45/90)
    assert data["templates"][0]["templateName"] == "order_update"
    assert data["bestTimes"]["hours"]
    assert data["bestTimes"]["hours"][0]["hour"] == 10
    assert any(d["label"] == "Tue" for d in data["byDay"])
    assert len(data["recentCampaigns"]) == 2


def test_empty_broadcasts():
    data = build_campaign_analytics([])
    assert data["totals"]["campaigns"] == 0
    assert data["templates"] == []
    assert data["bestTimes"]["hours"] == []
