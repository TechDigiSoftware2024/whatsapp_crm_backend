"""Current user monthly message quota endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from deps import AuthContext, get_current_user
from services.message_quota import get_message_quota
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/message-quota", tags=["message-quota"])


@router.get("")
async def read_message_quota(auth: AuthContext = Depends(get_current_user)):
    quota = get_message_quota(supabase_admin(), auth.user_id)
    return {"quota": quota}
