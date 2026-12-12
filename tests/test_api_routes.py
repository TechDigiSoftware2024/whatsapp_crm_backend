"""FastAPI route & middleware smoke tests using TestClient."""

from __future__ import annotations

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_health_and_security_headers():
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"
    assert res.headers.get("cache-control") == "no-store"
    assert "max-age=" in (res.headers.get("strict-transport-security") or "")


def test_protected_routes_require_auth():
    for method, path in [
        ("GET", "/api/flows"),
        ("GET", "/api/automations"),
        ("GET", "/api/billing/insights"),
        ("GET", "/api/message-quota"),
        ("GET", "/api/user-messages"),
        ("GET", "/api/whatsapp/config"),
        ("GET", "/api/super-admin/stats"),
    ]:
        res = client.request(method, path)
        assert res.status_code == 401, f"Expected 401 for {method} {path}, got {res.status_code}"


def test_openapi_has_all_expected_routes():
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/api/health",
        "/api/whatsapp/config",
        "/api/whatsapp/send",
        "/api/whatsapp/webhook",
        "/api/automations",
        "/api/flows",
        "/api/billing/insights",
        "/api/message-quota",
        "/api/super-admin/stats",
        "/api/uploads/marketing-image",
        "/api/ai/settings",
        "/api/ai/faqs",
        "/api/ai/smart-reply",
        "/api/ai/preview",
    }
    missing = expected - paths
    assert not missing, f"Missing routes: {missing}"
