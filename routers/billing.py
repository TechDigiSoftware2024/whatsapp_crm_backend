"""Billing insights endpoint."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.billing_insights import (
    billing_period_label,
    load_delivery_insights,
    parse_billing_range,
)
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/billing", tags=["billing"])


@router.get("/insights")
async def get_billing_insights(
    range: Optional[str] = Query(default=None),
    userId: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_current_user),
):
    parsed_range = parse_billing_range(range)
    admin = supabase_admin()
    subject_user_id = auth.user_id

    if userId and userId != auth.user_id:
        caller_res = (
            admin.table("profiles")
            .select("role")
            .eq("user_id", auth.user_id)
            .limit(1)
            .execute()
        )
        caller = caller_res.data[0] if caller_res.data else None
        if not caller or caller.get("role") != "super_admin":
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        subject_user_id = userId

    insights = load_delivery_insights(admin, subject_user_id, parsed_range)
    return {
        "range": parsed_range,
        "periodLabel": billing_period_label(parsed_range),
        "currency": "INR",
        "insights": insights,
    }
