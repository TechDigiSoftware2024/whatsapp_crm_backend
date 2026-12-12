"""Super-admin stats and tenant admin management endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from deps import AuthContext, require_super_admin
from services.billing_insights import sum_approximate_charges_inr
from services.encryption import encrypt
from services.message_quota import get_message_quota
from services.supabase_client import (
    count_all_outbound_messages,
    count_outbound_messages,
    supabase_admin,
)

router = APIRouter(prefix="/api/super-admin", tags=["super-admin"])


def _today_start_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")


@router.get("/stats")
async def get_stats(auth: AuthContext = Depends(require_super_admin)):
    _ = auth
    admin = supabase_admin()
    try:
        admin_rows = admin.table("admins").select("user_id, is_active").execute().data or []
    except Exception:
        admin_rows = []

    if admin_rows:
        admin_user_ids = [r["user_id"] for r in admin_rows]
    else:
        profiles = (
            admin.table("profiles").select("user_id").eq("role", "admin").execute().data
            or []
        )
        admin_user_ids = [p["user_id"] for p in profiles]

    configs = (
        admin.table("whatsapp_config")
        .select("user_id, status")
        .in_("user_id", admin_user_ids if admin_user_ids else ["__none__"])
        .execute()
        .data
        or []
    )
    active_admins = sum(1 for c in configs if c.get("status") == "connected")
    today_start = _today_start_iso()

    total_messages = count_all_outbound_messages(admin)
    today_messages = count_all_outbound_messages(admin, today_start)
    approx_inr = sum_approximate_charges_inr(admin, "all")
    per_admin = [
        {"user_id": uid, "total": count_outbound_messages(admin, uid)}
        for uid in admin_user_ids[:20]
    ]

    return {
        "totalAdmins": len(admin_user_ids),
        "activeAdmins": active_admins,
        "totalMessages": total_messages,
        "todayMessages": today_messages,
        "totalCost": approx_inr,
        "approximateChargesInr": approx_inr,
        "perAdmin": per_admin,
    }


@router.get("/admins")
async def list_admins(auth: AuthContext = Depends(require_super_admin)):
    _ = auth
    admin = supabase_admin()
    today_start = _today_start_iso()

    try:
        admin_rows = (
            admin.table("admins")
            .select("*")
            .order("created_at", desc=True)
            .execute()
            .data
            or []
        )
        has_admins_table = True
    except Exception:
        admin_rows = []
        has_admins_table = False

    if not has_admins_table:
        profiles = (
            admin.table("profiles")
            .select("id, user_id, full_name, email, avatar_url, role, created_at")
            .eq("role", "admin")
            .order("created_at", desc=True)
            .execute()
            .data
            or []
        )
        out = []
        for p in profiles:
            cfg_res = (
                admin.table("whatsapp_config")
                .select("phone_number_id, waba_id, status")
                .eq("user_id", p["user_id"])
                .limit(1)
                .execute()
            )
            cfg = cfg_res.data[0] if cfg_res.data else None
            out.append(
                {
                    **p,
                    "business_name": None,
                    "is_active": True,
                    "max_messages_per_month": None,
                    "whatsapp_connected": (cfg or {}).get("status") == "connected",
                    "whatsapp_status": (cfg or {}).get("status"),
                    "phone_number_id": (cfg or {}).get("phone_number_id"),
                    "totalMessages": count_outbound_messages(admin, p["user_id"]),
                    "todayMessages": count_outbound_messages(admin, p["user_id"], today_start),
                    "quota": get_message_quota(admin, p["user_id"]),
                }
            )
        return {"admins": out}

    out = []
    for row in admin_rows:
        uid = row["user_id"]
        p_res = (
            admin.table("profiles")
            .select("id, avatar_url, role")
            .eq("user_id", uid)
            .limit(1)
            .execute()
        )
        prof = p_res.data[0] if p_res.data else None
        c_res = (
            admin.table("whatsapp_config")
            .select("phone_number_id, waba_id, status")
            .eq("user_id", uid)
            .limit(1)
            .execute()
        )
        cfg = c_res.data[0] if c_res.data else None
        out.append(
            {
                "id": (prof or {}).get("id") or row["id"],
                "user_id": uid,
                "full_name": row.get("full_name"),
                "email": row.get("email"),
                "avatar_url": (prof or {}).get("avatar_url"),
                "role": (prof or {}).get("role") or "admin",
                "business_name": row.get("business_name"),
                "is_active": row.get("is_active"),
                "max_messages_per_month": row.get("max_messages_per_month"),
                "created_at": row.get("created_at"),
                "whatsapp_connected": (cfg or {}).get("status") == "connected",
                "whatsapp_status": (cfg or {}).get("status"),
                "phone_number_id": (cfg or {}).get("phone_number_id"),
                "totalMessages": count_outbound_messages(admin, uid),
                "todayMessages": count_outbound_messages(admin, uid, today_start),
                "quota": get_message_quota(admin, uid),
            }
        )
    return {"admins": out}


@router.post("/admins")
async def create_admin(
    request: Request, auth: AuthContext = Depends(require_super_admin)
):
    body = await request.json()
    full_name = body.get("full_name")
    email = body.get("email")
    password = body.get("password")
    if not email or not password or not full_name:
        return JSONResponse(
            {"error": "full_name, email, and password are required"}, status_code=400
        )
    if len(str(password)) < 8:
        return JSONResponse(
            {"error": "Password must be at least 8 characters"}, status_code=400
        )

    raw_limit = body.get("max_messages_per_month")
    unlimited = body.get("unlimited_messages") is True
    message_limit = (
        None
        if unlimited or raw_limit in (None, "") or int(raw_limit) <= 0
        else int(raw_limit)
    )

    clean_email = str(email).strip().lower()
    clean_name = str(full_name).strip()
    admin = supabase_admin()

    try:
        created = admin.auth.admin.create_user(
            {
                "email": clean_email,
                "password": str(password),
                "email_confirm": True,
                "user_metadata": {"full_name": clean_name},
            }
        )
        user_id = created.user.id
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    admin.table("profiles").update(
        {"role": "admin", "full_name": clean_name, "email": clean_email}
    ).eq("user_id", user_id).execute()

    admin.table("admins").upsert(
        {
            "user_id": user_id,
            "created_by": auth.user_id,
            "business_name": str(body["business_name"]).strip() if body.get("business_name") else None,
            "email": clean_email,
            "full_name": clean_name,
            "is_active": True,
            "notes": str(body["notes"]).strip() if body.get("notes") else None,
            "max_messages_per_month": message_limit,
        },
        on_conflict="user_id",
    ).execute()

    if body.get("phone_number_id") and body.get("access_token"):
        admin.table("whatsapp_config").upsert(
            {
                "user_id": user_id,
                "phone_number_id": str(body["phone_number_id"]).strip(),
                "waba_id": str(body["waba_id"]).strip() if body.get("waba_id") else None,
                "access_token": encrypt(str(body["access_token"]).strip()),
                "verify_token": (
                    encrypt(str(body["verify_token"]).strip())
                    if body.get("verify_token")
                    else None
                ),
                "status": "disconnected",
            },
            on_conflict="user_id",
        ).execute()

    return {
        "success": True,
        "user": {"id": user_id, "email": clean_email, "full_name": clean_name},
        "credentials": {"email": clean_email, "password": str(password)},
    }


@router.get("/admins/{admin_user_id}")
async def get_admin_detail(
    admin_user_id: str, auth: AuthContext = Depends(require_super_admin)
):
    _ = auth
    admin = supabase_admin()
    p_res = (
        admin.table("profiles")
        .select("id, user_id, full_name, email, avatar_url, role, created_at")
        .eq("user_id", admin_user_id)
        .limit(1)
        .execute()
    )
    if not p_res.data:
        return JSONResponse({"error": "Admin not found"}, status_code=404)
    profile = p_res.data[0]

    a_res = admin.table("admins").select("*").eq("user_id", admin_user_id).limit(1).execute()
    admin_row = a_res.data[0] if a_res.data else None

    c_res = (
        admin.table("whatsapp_config")
        .select("phone_number_id, waba_id, status, connected_at")
        .eq("user_id", admin_user_id)
        .limit(1)
        .execute()
    )
    config = c_res.data[0] if c_res.data else None

    today_start = _today_start_iso()
    total_messages = count_outbound_messages(admin, admin_user_id)
    today_messages = count_outbound_messages(admin, admin_user_id, today_start)
    quota = get_message_quota(admin, admin_user_id)

    contacts_res = (
        admin.table("contacts").select("*", count="exact").eq("user_id", admin_user_id).limit(1).execute()
    )
    broadcasts_res = (
        admin.table("broadcasts").select("*", count="exact").eq("user_id", admin_user_id).limit(1).execute()
    )

    auth_user = None
    try:
        auth_user = admin.auth.admin.get_user_by_id(admin_user_id).user
    except Exception:
        pass

    return {
        "admin": {
            **profile,
            "business_name": (admin_row or {}).get("business_name"),
            "is_active": (admin_row or {}).get("is_active", True),
            "notes": (admin_row or {}).get("notes"),
            "max_messages_per_month": (admin_row or {}).get("max_messages_per_month"),
            "whatsapp_config": config,
            "quota": quota,
            "stats": {
                "totalMessages": total_messages,
                "todayMessages": today_messages,
                "totalContacts": contacts_res.count or 0,
                "totalBroadcasts": broadcasts_res.count or 0,
                "messagesByCategory": {
                    "marketing": 0,
                    "utility": 0,
                    "authentication": 0,
                    "service": 0,
                },
            },
            "disabled": bool(getattr(auth_user, "banned_until", None)),
            "last_sign_in_at": getattr(auth_user, "last_sign_in_at", None),
        }
    }


@router.patch("/admins/{admin_user_id}")
async def patch_admin(
    admin_user_id: str,
    request: Request,
    auth: AuthContext = Depends(require_super_admin),
):
    _ = auth
    body = await request.json()
    admin = supabase_admin()

    if "full_name" in body:
        admin.table("profiles").update({"full_name": body["full_name"]}).eq(
            "user_id", admin_user_id
        ).execute()

    admin_update: dict[str, Any] = {}
    for k in ("full_name", "business_name", "notes", "is_active"):
        if k in body:
            admin_update[k] = body[k]

    if "max_messages_per_month" in body or "unlimited_messages" in body:
        raw = body.get("max_messages_per_month")
        if body.get("unlimited_messages") is True or raw in (None, "") or int(raw) <= 0:
            admin_update["max_messages_per_month"] = None
        else:
            admin_update["max_messages_per_month"] = int(raw)

    if admin_update:
        ex = admin.table("admins").select("email").eq("user_id", admin_user_id).limit(1).execute().data
        pr = admin.table("profiles").select("email, full_name").eq("user_id", admin_user_id).limit(1).execute().data
        admin.table("admins").upsert(
            {
                "user_id": admin_user_id,
                "email": body.get("email") or (ex[0]["email"] if ex else None) or (pr[0]["email"] if pr else None) or "unknown@local",
                "full_name": admin_update.get("full_name") or (pr[0]["full_name"] if pr else None),
                **admin_update,
            },
            on_conflict="user_id",
        ).execute()

    if "disabled" in body:
        admin.auth.admin.update_user_by_id(
            admin_user_id,
            {"ban_duration": "876000h" if body["disabled"] else "none"},
        )
        admin.table("admins").update({"is_active": not body["disabled"]}).eq(
            "user_id", admin_user_id
        ).execute()

    if body.get("password"):
        admin.auth.admin.update_user_by_id(admin_user_id, {"password": body["password"]})

    if any(body.get(k) for k in ("phone_number_id", "access_token", "waba_id", "verify_token")):
        cfg_upd: dict[str, Any] = {}
        if body.get("phone_number_id"):
            cfg_upd["phone_number_id"] = body["phone_number_id"]
        if "waba_id" in body:
            cfg_upd["waba_id"] = body["waba_id"] or None
        if body.get("access_token"):
            cfg_upd["access_token"] = encrypt(body["access_token"])
        if body.get("verify_token"):
            cfg_upd["verify_token"] = encrypt(body["verify_token"])

        existing = (
            admin.table("whatsapp_config").select("id").eq("user_id", admin_user_id).limit(1).execute()
        )
        if existing.data:
            admin.table("whatsapp_config").update(cfg_upd).eq("user_id", admin_user_id).execute()
        else:
            if not body.get("phone_number_id") or not body.get("access_token"):
                return JSONResponse(
                    {"error": "phone_number_id and access_token required for new config"},
                    status_code=400,
                )
            admin.table("whatsapp_config").insert(
                {
                    "user_id": admin_user_id,
                    "phone_number_id": body["phone_number_id"],
                    "access_token": encrypt(body["access_token"]),
                    "waba_id": body.get("waba_id") or None,
                    "verify_token": encrypt(body["verify_token"]) if body.get("verify_token") else None,
                    "status": "disconnected",
                }
            ).execute()

    return {"success": True}


@router.delete("/admins/{admin_user_id}")
async def delete_admin(
    admin_user_id: str, auth: AuthContext = Depends(require_super_admin)
):
    _ = auth
    admin = supabase_admin()
    admin.table("admins").update({"is_active": False}).eq("user_id", admin_user_id).execute()
    admin.auth.admin.update_user_by_id(admin_user_id, {"ban_duration": "876000h"})
    return {"success": True}
