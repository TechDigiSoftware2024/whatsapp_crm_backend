"""Polling endpoint that replaces Supabase Realtime.

Triggers (migration 021) append every insert/update/delete on
conversations, messages and message_reactions to public.realtime_changes.
The browser polls with the last cursor it saw and receives only its own rows.
"""

from __future__ import annotations

import random
from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.pg import PgError, run_sql

router = APIRouter(prefix="/api/realtime", tags=["realtime"])

_MAX_EVENTS = 500


@router.get("/poll")
async def poll(
    after: Optional[int] = Query(default=None),
    auth: AuthContext = Depends(get_current_user),
):
    try:
        if after is None or after < 0:
            rows = run_sql("SELECT COALESCE(MAX(id), 0) AS id FROM public.realtime_changes")
            return {"cursor": int(rows[0]["id"]) if rows else 0, "events": []}

        rows = run_sql(
            """
            SELECT id, table_name, op, new_row, old_row
            FROM public.realtime_changes
            WHERE id > %s AND user_id = %s::uuid
            ORDER BY id
            LIMIT %s
            """,
            [after, auth.user_id, _MAX_EVENTS],
        )

        if random.random() < 0.01:
            run_sql("DELETE FROM public.realtime_changes WHERE created_at < NOW() - INTERVAL '1 day'")
    except PgError:
        return JSONResponse({"error": "Database unavailable"}, status_code=503)

    events = [
        {
            "id": int(r["id"]),
            "table": r["table_name"],
            "eventType": r["op"],
            "new": r.get("new_row") or {},
            "old": r.get("old_row") or {},
        }
        for r in rows
    ]
    cursor = events[-1]["id"] if events else after
    return {"cursor": cursor, "events": events}
