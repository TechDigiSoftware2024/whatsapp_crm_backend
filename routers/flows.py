"""Interactive Flows CRUD, templates gallery, activation, runs, and stale-run cron."""

from __future__ import annotations

import hmac
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from config import get_settings
from deps import AuthContext, get_current_user
from services.flows_engine import (
    get_flow_template,
    list_flow_templates,
    resolve_fallback_policy,
    validate_flow_for_activation,
)
from services.supabase_client import supabase_admin

router = APIRouter(prefix="/api/flows", tags=["flows"])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@router.get("")
async def list_flows(auth: AuthContext = Depends(get_current_user)):
    res = (
        auth.supabase.table("flows")
        .select("*")
        .order("created_at", desc=True)
        .execute()
    )
    return {"flows": res.data or []}


@router.post("")
async def create_flow(
    request: Request, auth: AuthContext = Depends(get_current_user)
):
    body = await request.json()
    admin = supabase_admin()

    template_slug = body.get("template_slug")
    if template_slug:
        template = get_flow_template(template_slug)
        if not template:
            return JSONResponse(
                {"error": f'Unknown template_slug "{template_slug}"'},
                status_code=400,
            )
        flow_res = (
            admin.table("flows")
            .insert(
                {
                    "user_id": auth.user_id,
                    "name": (body.get("name") or "").strip() or template["name"],
                    "description": template["description"],
                    "status": "draft",
                    "trigger_type": template["trigger_type"],
                    "trigger_config": template["trigger_config"],
                    "entry_node_id": template["entry_node_id"],
                }
            )
            .execute()
        )
        flow = flow_res.data[0]
        if template["nodes"]:
            try:
                admin.table("flow_nodes").insert(
                    [
                        {
                            "flow_id": flow["id"],
                            "node_key": n["node_key"],
                            "node_type": n["node_type"],
                            "config": n["config"],
                        }
                        for n in template["nodes"]
                    ]
                ).execute()
            except Exception as err:
                admin.table("flows").delete().eq("id", flow["id"]).execute()
                return JSONResponse({"error": str(err)}, status_code=500)
        return JSONResponse({"flow": flow}, status_code=201)

    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name is required"}, status_code=400)

    flow_res = (
        admin.table("flows")
        .insert(
            {
                "user_id": auth.user_id,
                "name": name,
                "description": body.get("description"),
                "status": "draft",
                "trigger_type": body.get("trigger_type") or "keyword",
                "trigger_config": body.get("trigger_config") or {},
            }
        )
        .execute()
    )
    return JSONResponse({"flow": flow_res.data[0]}, status_code=201)


@router.get("/templates")
async def get_templates(auth: AuthContext = Depends(get_current_user)):
    _ = auth
    templates = [
        {
            "slug": t["slug"],
            "name": t["name"],
            "description": t["description"],
            "icon": t["icon"],
            "trigger_type": t["trigger_type"],
            "node_count": len(t["nodes"]),
        }
        for t in list_flow_templates()
    ]
    return {"templates": templates}


@router.get("/cron")
async def flows_cron(request: Request):
    expected = get_settings().automation_cron_secret
    if not expected:
        return JSONResponse({"error": "cron not configured"}, status_code=503)
    supplied = request.headers.get("x-cron-secret") or ""
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    admin = supabase_admin()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat().replace("+00:00", "Z")
    runs = (
        admin.table("flow_runs")
        .select("id, flow_id, user_id, contact_id, last_advanced_at, flows ( fallback_policy )")
        .eq("status", "active")
        .execute()
        .data
        or []
    )
    swept = 0
    for r in runs:
        ff = r.get("flows")
        if isinstance(ff, list):
            ff = ff[0] if ff else None
        policy = resolve_fallback_policy((ff or {}).get("fallback_policy"))
        last_adv = datetime.fromisoformat(
            r["last_advanced_at"].replace("Z", "+00:00")
        )
        age_hours = (now - last_adv).total_seconds() / 3600.0
        if age_hours < policy["on_timeout_hours"]:
            continue
        upd = (
            admin.table("flow_runs")
            .update({"status": "timed_out", "ended_at": now_iso, "end_reason": "stale_sweep"})
            .eq("id", r["id"])
            .eq("status", "active")
            .execute()
        )
        if upd.data:
            admin.table("flow_run_events").insert(
                {
                    "flow_run_id": r["id"],
                    "event_type": "timeout",
                    "payload": {
                        "age_hours": round(age_hours, 1),
                        "policy_hours": policy["on_timeout_hours"],
                    },
                }
            ).execute()
            swept += 1

    return {"swept": swept}


@router.get("/{flow_id}")
async def get_flow(flow_id: str, auth: AuthContext = Depends(get_current_user)):
    f_res = auth.supabase.table("flows").select("*").eq("id", flow_id).limit(1).execute()
    if not f_res.data:
        return JSONResponse({"error": "Not found"}, status_code=404)
    n_res = (
        auth.supabase.table("flow_nodes")
        .select("*")
        .eq("flow_id", flow_id)
        .order("created_at", desc=False)
        .execute()
    )
    return {"flow": f_res.data[0], "nodes": n_res.data or []}


@router.put("/{flow_id}")
async def update_flow(
    flow_id: str,
    request: Request,
    auth: AuthContext = Depends(get_current_user),
):
    own = auth.supabase.table("flows").select("id").eq("id", flow_id).limit(1).execute()
    if not own.data:
        return JSONResponse({"error": "Not found"}, status_code=404)

    body = await request.json()
    if "name" in body and not (body["name"] or "").strip():
        return JSONResponse({"error": "name cannot be empty"}, status_code=400)

    admin = supabase_admin()
    patch: dict[str, Any] = {"updated_at": _now_iso()}
    for k in (
        "description",
        "trigger_type",
        "trigger_config",
        "entry_node_id",
        "fallback_policy",
    ):
        if k in body:
            patch[k] = body[k]
    if "name" in body:
        patch["name"] = body["name"].strip()

    admin.table("flows").update(patch).eq("id", flow_id).execute()

    if "nodes" in body and isinstance(body["nodes"], list):
        admin.table("flow_nodes").delete().eq("flow_id", flow_id).execute()
        if body["nodes"]:
            admin.table("flow_nodes").insert(
                [
                    {
                        "flow_id": flow_id,
                        "node_key": n["node_key"],
                        "node_type": n["node_type"],
                        "config": n.get("config") or {},
                        "position_x": n.get("position_x", 0),
                        "position_y": n.get("position_y", 0),
                    }
                    for n in body["nodes"]
                ]
            ).execute()

    flow = admin.table("flows").select("*").eq("id", flow_id).limit(1).execute().data[0]
    nodes = (
        admin.table("flow_nodes")
        .select("*")
        .eq("flow_id", flow_id)
        .order("created_at", desc=False)
        .execute()
        .data
        or []
    )
    return {"flow": flow, "nodes": nodes}


@router.delete("/{flow_id}")
async def delete_flow(flow_id: str, auth: AuthContext = Depends(get_current_user)):
    own = auth.supabase.table("flows").select("id").eq("id", flow_id).limit(1).execute()
    if not own.data:
        return JSONResponse({"error": "Not found"}, status_code=404)
    supabase_admin().table("flows").delete().eq("id", flow_id).execute()
    return {"ok": True}


@router.post("/{flow_id}/activate")
async def activate_flow(
    flow_id: str,
    request: Request,
    auth: AuthContext = Depends(get_current_user),
):
    body = await request.json()
    status = body.get("status")
    if status not in ("draft", "active", "archived"):
        return JSONResponse(
            {"error": "status must be one of 'draft' | 'active' | 'archived'"},
            status_code=400,
        )

    own = auth.supabase.table("flows").select("id").eq("id", flow_id).limit(1).execute()
    if not own.data:
        return JSONResponse({"error": "Not found"}, status_code=404)

    admin = supabase_admin()
    if status == "active":
        flow_res = (
            admin.table("flows")
            .select("name, trigger_type, trigger_config, entry_node_id")
            .eq("id", flow_id)
            .limit(1)
            .execute()
        )
        if not flow_res.data:
            return JSONResponse({"error": "Not found"}, status_code=404)
        nodes = (
            admin.table("flow_nodes")
            .select("node_key, node_type, config")
            .eq("flow_id", flow_id)
            .execute()
            .data
            or []
        )
        issues = validate_flow_for_activation(flow_res.data[0], nodes)
        blockers = [i for i in issues if i["severity"] == "error"]
        if blockers:
            return JSONResponse(
                {
                    "error": "Cannot activate flow — fix the issues below first.",
                    "issues": issues,
                },
                status_code=422,
            )

    upd = (
        admin.table("flows")
        .update({"status": status, "updated_at": _now_iso()})
        .eq("id", flow_id)
        .execute()
    )
    return {"flow": upd.data[0] if upd.data else None}


@router.get("/{flow_id}/runs")
async def get_flow_runs(flow_id: str, auth: AuthContext = Depends(get_current_user)):
    f_res = (
        auth.supabase.table("flows")
        .select("id, name")
        .eq("id", flow_id)
        .limit(1)
        .execute()
    )
    if not f_res.data:
        return JSONResponse({"error": "Not found"}, status_code=404)

    runs = (
        auth.supabase.table("flow_runs")
        .select(
            "id, status, current_node_key, started_at, last_advanced_at, ended_at, end_reason, vars, reprompt_count, contact:contacts(id, name, phone)"
        )
        .eq("flow_id", flow_id)
        .order("started_at", desc=True)
        .limit(50)
        .execute()
        .data
        or []
    )
    run_ids = [r["id"] for r in runs]
    events: list[dict[str, Any]] = []
    if run_ids:
        events = (
            auth.supabase.table("flow_run_events")
            .select("flow_run_id, event_type, node_key, payload, created_at")
            .in_("flow_run_id", run_ids)
            .order("created_at", desc=False)
            .execute()
            .data
            or []
        )

    return {"flow": f_res.data[0], "runs": runs, "events": events}
