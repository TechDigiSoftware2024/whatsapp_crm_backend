"""Generic data endpoint for the browser's query builder.

The frontend's `createClient().from(...)` calls are serialized and sent here.
Every query runs through a client scoped to the signed-in user, so users only
ever read or write their own rows (the rules Supabase RLS used to enforce).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from deps import AuthContext, get_current_user
from services.pg import PgError, query_from_payload

router = APIRouter(prefix="/api/db", tags=["db"])

# Written only by the server (engines, webhook, super-admin API).
READ_ONLY_TABLES = {
    "admins",
    "admin_message_logs",
    "ai_reply_logs",
    "flow_runs",
    "flow_run_events",
}

# Columns a user may never set on their own rows.
PROTECTED_COLUMNS: dict[str, set[str]] = {
    "profiles": {"role", "user_id"},
}

_STATUS_BY_CODE = {
    "42501": 403,
    "PGRST116": 406,
    "23505": 409,
    "42P01": 404,
    "CONFIG": 500,
}


def _error_response(exc: PgError) -> JSONResponse:
    status = _STATUS_BY_CODE.get(exc.code or "", 400)
    if exc.code and exc.code.startswith("08"):
        status = 503
    return JSONResponse({"data": None, "count": None, "error": exc.to_dict()}, status_code=status)


def _touched_columns(values: Any) -> set[str]:
    if isinstance(values, dict):
        return set(values.keys())
    if isinstance(values, list):
        out: set[str] = set()
        for v in values:
            if isinstance(v, dict):
                out.update(v.keys())
        return out
    return set()


@router.post("/query")
async def run_query(request: Request, auth: AuthContext = Depends(get_current_user)):
    try:
        payload = await request.json()
    except Exception:
        return _error_response(PgError("Invalid JSON body", code="PGRST102"))
    if not isinstance(payload, dict):
        return _error_response(PgError("Invalid query payload", code="PGRST102"))

    table = str(payload.get("table") or "")
    action = str(payload.get("action") or "select")

    if action != "select" and table in READ_ONLY_TABLES:
        return _error_response(PgError(f"permission denied for table {table}", code="42501"))
    blocked = PROTECTED_COLUMNS.get(table, set()) & _touched_columns(payload.get("values"))
    if action in ("insert", "upsert", "update") and blocked:
        return _error_response(
            PgError(f"column(s) {', '.join(sorted(blocked))} cannot be changed", code="42501")
        )

    try:
        res = query_from_payload(auth.supabase, payload).execute()
    except PgError as exc:
        return _error_response(exc)
    return {"data": res.data, "count": res.count, "error": None}
