"""Campaign analytics — broadcast funnel, template performance, best send times."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from services.pg import PgClient as Client

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def parse_analytics_range(value: Optional[str]) -> str:
    v = (value or "30d").strip().lower()
    if v in ("7d", "30d", "90d", "all"):
        return v
    return "30d"


def range_start_iso(range_name: str, now: Optional[datetime] = None) -> Optional[str]:
    now = now or datetime.now(timezone.utc)
    if range_name == "7d":
        start = now - timedelta(days=7)
    elif range_name == "30d":
        start = now - timedelta(days=30)
    elif range_name == "90d":
        start = now - timedelta(days=90)
    else:
        return None
    return start.isoformat().replace("+00:00", "Z")


def _pct(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round((num / den) * 1000) / 10  # 1 decimal


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def _empty_totals() -> dict[str, Any]:
    return {
        "campaigns": 0,
        "recipients": 0,
        "sent": 0,
        "delivered": 0,
        "opened": 0,  # WhatsApp read receipts
        "clicked": 0,  # replied / engagement proxy
        "failed": 0,
        "deliveryRate": 0.0,
        "openRate": 0.0,
        "clickRate": 0.0,
        "failRate": 0.0,
    }


def build_campaign_analytics(broadcasts: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Aggregate campaign metrics from `broadcasts` rows.

    Mapping (WhatsApp Cloud API reality):
      opened  = read_count
      clicked = replied_count  (reply / button engagement proxy)
    """
    totals = _empty_totals()
    by_template: dict[str, dict[str, Any]] = {}
    hour_stats: dict[int, dict[str, int]] = defaultdict(
        lambda: {"sent": 0, "opened": 0, "clicked": 0, "campaigns": 0}
    )
    day_stats: dict[int, dict[str, int]] = defaultdict(
        lambda: {"sent": 0, "opened": 0, "clicked": 0, "campaigns": 0}
    )
    recent: list[dict[str, Any]] = []

    for b in broadcasts:
        status = (b.get("status") or "").lower()
        if status in ("draft", "scheduled"):
            continue

        sent = int(b.get("sent_count") or 0)
        delivered = int(b.get("delivered_count") or 0)
        opened = int(b.get("read_count") or 0)
        clicked = int(b.get("replied_count") or 0)
        failed = int(b.get("failed_count") or 0)
        recipients = int(b.get("total_recipients") or 0) or max(
            sent + failed, delivered, opened, clicked
        )

        totals["campaigns"] += 1
        totals["recipients"] += recipients
        totals["sent"] += sent
        totals["delivered"] += delivered
        totals["opened"] += opened
        totals["clicked"] += clicked
        totals["failed"] += failed

        tpl = (b.get("template_name") or "unknown").strip() or "unknown"
        if tpl not in by_template:
            by_template[tpl] = {
                "templateName": tpl,
                "campaigns": 0,
                "sent": 0,
                "delivered": 0,
                "opened": 0,
                "clicked": 0,
                "failed": 0,
            }
        row = by_template[tpl]
        row["campaigns"] += 1
        row["sent"] += sent
        row["delivered"] += delivered
        row["opened"] += opened
        row["clicked"] += clicked
        row["failed"] += failed

        # Prefer scheduled_at, else updated_at / created_at for send timing
        when = (
            _parse_dt(b.get("scheduled_at"))
            or _parse_dt(b.get("updated_at"))
            or _parse_dt(b.get("created_at"))
        )
        if when and sent > 0:
            hour = when.astimezone(timezone.utc).hour
            dow = when.astimezone(timezone.utc).weekday()  # Mon=0
            hour_stats[hour]["sent"] += sent
            hour_stats[hour]["opened"] += opened
            hour_stats[hour]["clicked"] += clicked
            hour_stats[hour]["campaigns"] += 1
            day_stats[dow]["sent"] += sent
            day_stats[dow]["opened"] += opened
            day_stats[dow]["clicked"] += clicked
            day_stats[dow]["campaigns"] += 1

        recent.append(
            {
                "id": b.get("id"),
                "name": b.get("name") or "Untitled",
                "templateName": tpl,
                "status": status,
                "sent": sent,
                "delivered": delivered,
                "opened": opened,
                "clicked": clicked,
                "failed": failed,
                "deliveryRate": _pct(delivered, sent),
                "openRate": _pct(opened, delivered if delivered > 0 else sent),
                "clickRate": _pct(clicked, opened if opened > 0 else delivered or sent),
                "createdAt": b.get("created_at"),
                "scheduledAt": b.get("scheduled_at"),
            }
        )

    totals["deliveryRate"] = _pct(totals["delivered"], totals["sent"])
    totals["openRate"] = _pct(
        totals["opened"],
        totals["delivered"] if totals["delivered"] > 0 else totals["sent"],
    )
    totals["clickRate"] = _pct(
        totals["clicked"],
        totals["opened"]
        if totals["opened"] > 0
        else (totals["delivered"] if totals["delivered"] > 0 else totals["sent"]),
    )
    totals["failRate"] = _pct(totals["failed"], totals["sent"] + totals["failed"])

    templates = []
    for row in by_template.values():
        templates.append(
            {
                **row,
                "deliveryRate": _pct(row["delivered"], row["sent"]),
                "openRate": _pct(
                    row["opened"],
                    row["delivered"] if row["delivered"] > 0 else row["sent"],
                ),
                "clickRate": _pct(
                    row["clicked"],
                    row["opened"]
                    if row["opened"] > 0
                    else (row["delivered"] if row["delivered"] > 0 else row["sent"]),
                ),
            }
        )
    templates.sort(key=lambda r: (r["openRate"], r["sent"]), reverse=True)

    by_hour = []
    for hour in range(24):
        s = hour_stats[hour]
        by_hour.append(
            {
                "hour": hour,
                "label": f"{hour:02d}:00",
                "campaigns": s["campaigns"],
                "sent": s["sent"],
                "opened": s["opened"],
                "clicked": s["clicked"],
                "openRate": _pct(s["opened"], s["sent"]),
                "clickRate": _pct(s["clicked"], s["sent"]),
            }
        )

    by_day = []
    for dow in range(7):
        s = day_stats[dow]
        by_day.append(
            {
                "day": dow,
                "label": DAY_NAMES[dow],
                "campaigns": s["campaigns"],
                "sent": s["sent"],
                "opened": s["opened"],
                "clicked": s["clicked"],
                "openRate": _pct(s["opened"], s["sent"]),
                "clickRate": _pct(s["clicked"], s["sent"]),
            }
        )

    # Best windows: prefer hours/days with enough volume (sent >= 10) else any with campaigns
    eligible_hours = [h for h in by_hour if h["sent"] >= 10] or [
        h for h in by_hour if h["campaigns"] > 0
    ]
    eligible_days = [d for d in by_day if d["sent"] >= 10] or [
        d for d in by_day if d["campaigns"] > 0
    ]
    best_hours = sorted(
        eligible_hours, key=lambda h: (h["openRate"], h["clickRate"], h["sent"]), reverse=True
    )[:3]
    best_days = sorted(
        eligible_days, key=lambda d: (d["openRate"], d["clickRate"], d["sent"]), reverse=True
    )[:3]

    recent.sort(key=lambda r: r.get("createdAt") or "", reverse=True)

    return {
        "totals": totals,
        "templates": templates,
        "byHour": by_hour,
        "byDay": by_day,
        "bestTimes": {
            "hours": best_hours,
            "days": best_days,
            "note": (
                "Open = WhatsApp read receipt. Click = reply/engagement "
                "(button tap or customer reply after the broadcast)."
            ),
        },
        "recentCampaigns": recent[:20],
    }


def load_campaign_analytics(
    db: Client, user_id: str, range_name: str
) -> dict[str, Any]:
    query = (
        db.table("broadcasts")
        .select(
            "id, name, template_name, template_language, status, "
            "total_recipients, sent_count, delivered_count, read_count, "
            "replied_count, failed_count, scheduled_at, created_at, updated_at"
        )
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(500)
    )
    start = range_start_iso(range_name)
    if start:
        query = query.gte("created_at", start)
    res = query.execute()
    rows = res.data or []
    analytics = build_campaign_analytics(rows)
    analytics["range"] = range_name
    analytics["periodLabel"] = {
        "7d": "Last 7 days",
        "30d": "Last 30 days",
        "90d": "Last 90 days",
        "all": "All time",
    }.get(range_name, "Last 30 days")
    return analytics
