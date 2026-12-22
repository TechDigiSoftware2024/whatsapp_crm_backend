"""Monthly outbound message quota enforcement."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from services.pg import PgClient as Client

from services.supabase_client import count_outbound_messages


def _month_start_iso(now: Optional[datetime] = None) -> str:
    d = now or datetime.now(timezone.utc)
    start = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat().replace("+00:00", "Z")


def _month_label(now: Optional[datetime] = None) -> str:
    d = now or datetime.now(timezone.utc)
    return d.strftime("%B %Y")


def get_message_quota(admin: Client, user_id: str) -> dict[str, Any]:
    period_start = _month_start_iso()
    period_label = _month_label()

    prof_res = (
        admin.table("profiles")
        .select("role")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    profile = prof_res.data[0] if prof_res.data else None

    if profile and profile.get("role") == "super_admin":
        used = count_outbound_messages(admin, user_id, period_start)
        return {
            "limit": None,
            "used": used,
            "remaining": None,
            "unlimited": True,
            "periodStart": period_start,
            "periodLabel": period_label,
            "exhausted": False,
        }

    try:
        admin_res = (
            admin.table("admins")
            .select("max_messages_per_month, is_active")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        admin_row = admin_res.data[0] if admin_res.data else None
    except Exception:
        admin_row = None

    used = count_outbound_messages(admin, user_id, period_start)
    raw_limit = admin_row.get("max_messages_per_month") if admin_row else None

    if raw_limit is None or int(raw_limit) <= 0:
        return {
            "limit": None,
            "used": used,
            "remaining": None,
            "unlimited": True,
            "periodStart": period_start,
            "periodLabel": period_label,
            "exhausted": False,
        }

    limit = int(raw_limit)
    remaining = max(0, limit - used)
    return {
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "unlimited": False,
        "periodStart": period_start,
        "periodLabel": period_label,
        "exhausted": used >= limit,
    }


def assert_can_send(
    admin: Client,
    user_id: str,
    count: int = 1,
) -> Optional[dict[str, Any]]:
    quota = get_message_quota(admin, user_id)
    if quota["unlimited"]:
        return None
    if quota["exhausted"] or (
        quota["remaining"] is not None and count > quota["remaining"]
    ):
        err_msg = (
            f"Message limit reached. You have used {quota['used']}/{quota['limit']} messages "
            f"for {quota['periodLabel']}. Contact your Super Admin to increase the limit."
            if quota["exhausted"]
            else f"Not enough messages remaining. You need {count} but only have "
            f"{quota['remaining']} left this month ({quota['used']}/{quota['limit']} used)."
        )
        return {
            "status": 403,
            "body": {
                "error": err_msg,
                "code": "MESSAGE_LIMIT_REACHED",
                "quota": quota,
            },
        }
    return None
