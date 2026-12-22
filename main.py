"""TechDigi WhatsApp CRM — FastAPI Backend Entry Point."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from config import get_settings
from routers import (
    ai,
    analytics,
    auth,
    automations,
    billing,
    db,
    flows,
    message_quota,
    realtime,
    storage,
    super_admin,
    uploads,
    user_messages,
    whatsapp,
)

settings = get_settings()

app = FastAPI(
    title="TechDigi WhatsApp CRM API",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault(
        "Strict-Transport-Security",
        "max-age=63072000; includeSubDomains; preload",
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/api/health", tags=["health"])
async def health():
    return {"status": "ok", "service": "techdigi-wcrm-api"}


app.include_router(auth.router)
app.include_router(db.router)
app.include_router(realtime.router)
app.include_router(storage.router)
app.include_router(whatsapp.router)
app.include_router(automations.router)
app.include_router(flows.router)
app.include_router(ai.router)
app.include_router(analytics.router)
app.include_router(billing.router)
app.include_router(message_quota.router)
app.include_router(user_messages.router)
app.include_router(super_admin.router)
app.include_router(uploads.router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "detail": str(exc)},
    )


if __name__ == "__main__":
    import os
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        reload=True,
    )
