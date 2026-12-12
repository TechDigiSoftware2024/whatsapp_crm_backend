"""Automations CRUD, duplicate, manual engine trigger, and cron endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from config import get_settings
from deps import AuthContext, get_current_user
from services.automations_engine import (
    get_automation_template,
    insert_steps,
    load_steps_tree,
    replace_steps,
    resume_pending_execution,
    run_automations_for_trigger,
    validate_steps_for_activation,
    validate_trigger_for_activation,
)
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/automations", tags=["automations"])


@router.get("")
async def list_automations(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("automations")
        .select("*")
        .order("created_at", desc=True)
        .execute()
    )
    return {"automations": res.data or []}


@router.post("")
async def create_automation(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    name = body.get("name")
    description = body.get("description")
    trigger_type = body.get("trigger_type")
    trigger_config = body.get("trigger_config")
    is_active = bool(body.get("is_active"))
    steps = body.get("steps")
    template = body.get("template")

    if template and not steps:
        t = get_automation_template(template)
        if t:
            name = name or t["name"]
            description = description if description is not None else t["description"]
            trigger_type = trigger_type or t["trigger_type"]
            trigger_config = trigger_config if trigger_config is not None else t["trigger_config"]
            steps = t["steps"]

    if not name or not trigger_type:
        return JSONResponse(
            {"error": "name and trigger_type are required"}, status_code=400
        )

    if is_active:
        issues = validate_trigger_for_activation(
            trigger_type, trigger_config or {}
        ) + validate_steps_for_activation(steps or [])
        if issues:
            return JSONResponse(
                {
                    "error": "Cannot activate automation with invalid configuration",
                    "issues": issues,
                },
                status_code=400,
            )

    admin = supabase_admin()
    res = (
        admin.table("automations")
        .insert(
            {
                "user_id": auth.user_id,
                "name": name,
                "description": description,
                "trigger_type": trigger_type,
                "trigger_config": trigger_config or {},
                "is_active": is_active,
            }
        )
        .execute()
    )
    if not res.data:
        return JSONResponse({"error": "insert failed"}, status_code=500)
    automation = res.data[0]

    if steps:
        err = insert_steps(automation["id"], steps)
        if err:
            return JSONResponse({"error": err}, status_code=500)

    return JSONResponse({"automation": automation}, status_code=201)


@router.get("/cron")
async def automations_cron(request: Request):
    expected = get_settings().automation_cron_secret
    if not expected:
        return JSONResponse({"error": "cron not configured"}, status_code=503)
    if request.headers.get("x-cron-secret") != expected:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    admin = supabase_admin()
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    due = (
        admin.table("automation_pending_executions")
        .select("*")
        .eq("status", "pending")
        .lte("run_at", now_iso)
        .order("run_at", desc=False)
        .limit(50)
        .execute()
        .data
        or []
    )
    processed = 0
    for row in due:
        claim = (
            admin.table("automation_pending_executions")
            .update({"status": "running"})
            .eq("id", row["id"])
            .eq("status", "pending")
            .execute()
        )
        if not claim.data:
            continue
        await resume_pending_execution(row)
        processed += 1

    return {"processed": processed}


@router.post("/engine")
async def trigger_engine(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    if not body or not body.get("trigger_type"):
        return JSONResponse({"error": "trigger_type required"}, status_code=400)
    await run_automations_for_trigger(
        user_id=auth.user_id,
        trigger_type=body["trigger_type"],
        contact_id=body.get("contact_id"),
        context=body.get("context") or {},
    )
    return {"ok": True}


@router.get("/{automation_id}")
async def get_automation(
    automation_id: str, auth: AuthContext = Depends(get_current_user)
):
    res = (
        supabase_admin()
        .table("automations")
        .select("*")
        .eq("id", automation_id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        return JSONResponse({"error": "Not found"}, status_code=404)
    steps = load_steps_tree(automation_id)
    return {"automation": res.data[0], "steps": steps}


@router.patch("/{automation_id}")
async def update_automation(
    automation_id: str,
    request: Request,
    auth: AuthContext = Depends(get_current_user),
):
    body = await request.json()
    admin = supabase_admin()
    existing_res = (
        admin.table("automations")
        .select("id, user_id, is_active, trigger_type, trigger_config")
        .eq("id", automation_id)
        .limit(1)
        .execute()
    )
    existing = existing_res.data[0] if existing_res.data else None
    if not existing or existing["user_id"] != auth.user_id:
        return JSONResponse({"error": "Not found"}, status_code=404)

    update: dict[str, Any] = {}
    for k in ("name", "description", "trigger_type", "trigger_config", "is_active"):
        if k in body:
            update[k] = body[k]

    will_be_active = (
        update["is_active"]
        if isinstance(update.get("is_active"), bool)
        else existing["is_active"]
    )
    if will_be_active:
        merged_tt = update.get("trigger_type", existing["trigger_type"])
        merged_tc = update.get("trigger_config", existing["trigger_config"])
        merged_steps = (
            body["steps"]
            if isinstance(body.get("steps"), list)
            else load_steps_tree(automation_id)
        )
        issues = validate_trigger_for_activation(
            merged_tt, merged_tc
        ) + validate_steps_for_activation(merged_steps)
        if issues:
            return JSONResponse(
                {
                    "error": "Cannot keep automation active with invalid configuration",
                    "issues": issues,
                },
                status_code=400,
            )

    if update:
        admin.table("automations").update(update).eq("id", automation_id).execute()

    if isinstance(body.get("steps"), list):
        err = replace_steps(automation_id, body["steps"])
        if err:
            return JSONResponse({"error": err}, status_code=500)

    return {"ok": True}


@router.delete("/{automation_id}")
async def delete_automation(
    automation_id: str, auth: AuthContext = Depends(get_current_user)
):
    supabase_admin().table("automations").delete().eq("id", automation_id).eq(
        "user_id", auth.user_id
    ).execute()
    return {"ok": True}


@router.post("/{automation_id}/duplicate")
async def duplicate_automation(
    automation_id: str, auth: AuthContext = Depends(get_current_user)
):
    admin = supabase_admin()
    orig_res = (
        admin.table("automations")
        .select("*")
        .eq("id", automation_id)
        .eq("user_id", auth.user_id)
        .limit(1)
        .execute()
    )
    if not orig_res.data:
        return JSONResponse({"error": "Not found"}, status_code=404)
    original = orig_res.data[0]

    copy_res = (
        admin.table("automations")
        .insert(
            {
                "user_id": auth.user_id,
                "name": f"{original['name']} (Copy)",
                "description": original.get("description"),
                "trigger_type": original["trigger_type"],
                "trigger_config": original.get("trigger_config") or {},
                "is_active": False,
            }
        )
        .execute()
    )
    copy = copy_res.data[0]

    steps = (
        admin.table("automation_steps")
        .select("id, parent_step_id, branch, step_type, step_config, position")
        .eq("automation_id", automation_id)
        .order("position", desc=False)
        .execute()
        .data
        or []
    )
    if steps:
        id_map = {row["id"]: str(uuid.uuid4()) for row in steps}
        new_rows = [
            {
                "id": id_map[row["id"]],
                "automation_id": copy["id"],
                "parent_step_id": id_map.get(row["parent_step_id"]) if row.get("parent_step_id") else None,
                "branch": row.get("branch"),
                "step_type": row["step_type"],
                "step_config": row.get("step_config") or {},
                "position": row["position"],
            }
            for row in steps
        ]
        admin.table("automation_steps").insert(new_rows).execute()

    return JSONResponse({"automation": copy}, status_code=201)
