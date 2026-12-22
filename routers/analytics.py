"""Campaign analytics API routes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query

from deps import AuthContext, get_current_user
from services.campaign_analytics import load_campaign_analytics, parse_analytics_range
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


@router.get("/campaigns")
async def get_campaign_analytics(
    range: Optional[str] = Query(default="30d"),
    auth: AuthContext = Depends(get_current_user),
):
    parsed = parse_analytics_range(range)
    data = load_campaign_analytics(supabase_admin(), auth.user_id, parsed)
    return data
