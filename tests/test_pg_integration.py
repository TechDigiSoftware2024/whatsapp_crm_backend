"""End-to-end checks against a real Postgres (migrations 001-021 applied).

Skipped unless TEST_DATABASE_URL is set. Expects the fixture data from a
restored dump: users 1111.../2222... with contacts, conversations, messages
(see the seeding used during migration testing).
"""

from __future__ import annotations

import os
import uuid

import pytest

TEST_DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")

OLD_USER = "11111111-1111-1111-1111-111111111111"
OTHER_USER = "22222222-2222-2222-2222-222222222222"
OLD_CONV = "cccccccc-0000-0000-0000-000000000001"
OTHER_CONV = "dddddddd-0000-0000-0000-000000000001"
OTHER_CONTACT = "bbbbbbbb-0000-0000-0000-000000000001"
PASSWORD = "test-password-123"


@pytest.fixture(scope="module")
def client():
    os.environ["DATABASE_URL"] = TEST_DB or ""
    os.environ["JWT_SECRET"] = "x" * 48
    from config import get_settings

    get_settings.cache_clear()

    from fastapi.testclient import TestClient

    from main import app
    from services.pg import run_sql

    run_sql("DELETE FROM public.app_users WHERE email IN ('old@example.com', 'fresh@example.com')")
    return TestClient(app)


def _login(client, email: str) -> dict:
    from services.auth_service import create_user
    from services.pg import run_sql

    if not run_sql("SELECT 1 FROM public.app_users WHERE lower(email) = %s", [email]):
        create_user(email, PASSWORD, "Test")
    res = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _q(client, headers, payload):
    return client.post("/api/db/query", json=payload, headers=headers)


def test_restored_user_relinks_by_email(client):
    headers = _login(client, "old@example.com")
    me = client.get("/api/auth/me", headers=headers).json()["user"]
    assert me["id"] == OLD_USER


def test_wrong_password_rejected(client):
    _login(client, "old@example.com")
    res = client.post("/api/auth/login", json={"email": "old@example.com", "password": "nope-nope-nope"})
    assert res.status_code in (400, 401)


def test_select_is_scoped_and_embeds_work(client):
    headers = _login(client, "old@example.com")

    contacts = _q(client, headers, {"table": "contacts", "select": "*", "order": [{"column": "name"}]}).json()
    assert [c["name"] for c in contacts["data"]] == ["Ravi Kumar", "Sita"]

    convs = _q(client, headers, {"table": "conversations", "select": "*, contact:contacts(*)"}).json()["data"]
    assert len(convs) == 1 and convs[0]["contact"]["name"] == "Ravi Kumar"

    msgs = _q(client, headers, {"table": "messages", "select": "*"}).json()["data"]
    texts = [m["content_text"] for m in msgs]
    assert "hello" in texts and "secret of other user" not in texts
    assert {m["conversation_id"] for m in msgs} == {OLD_CONV}

    inner = _q(
        client,
        headers,
        {
            "table": "conversations",
            "select": "id, contacts!inner(name)",
            "filters": [{"column": "contacts.name", "op": "eq", "value": "Nobody"}],
        },
    ).json()["data"]
    assert inner == []


def test_or_count_and_single(client):
    headers = _login(client, "old@example.com")
    found = _q(
        client,
        headers,
        {"table": "contacts", "select": "id", "filters": [{"or": "name.ilike.%rav%,phone.ilike.%rav%"}]},
    ).json()["data"]
    assert len(found) == 1

    counted = _q(client, headers, {"table": "contacts", "select": "*", "count": "exact", "head": True}).json()
    assert counted["count"] == 2

    missing = _q(
        client,
        headers,
        {"table": "contacts", "select": "*", "filters": [{"column": "id", "op": "eq", "value": OTHER_CONTACT}], "single": "single"},
    )
    assert missing.status_code == 406

    maybe = _q(
        client,
        headers,
        {"table": "contacts", "select": "*", "filters": [{"column": "id", "op": "eq", "value": OTHER_CONTACT}], "single": "maybe"},
    )
    assert maybe.status_code == 200 and maybe.json()["data"] is None


def test_writes_cannot_touch_other_users(client):
    headers = _login(client, "old@example.com")

    phone = f"91{uuid.uuid4().int % 10**10:010d}"
    created = _q(
        client,
        headers,
        {"table": "contacts", "action": "insert", "values": {"phone": phone, "name": "New"}, "returning": True, "single": "single"},
    ).json()["data"]
    assert created["user_id"] == OLD_USER

    spoof = _q(
        client,
        headers,
        {"table": "contacts", "action": "insert", "values": {"phone": phone + "9", "user_id": OTHER_USER}},
    )
    assert spoof.status_code == 403

    hijack = _q(
        client,
        headers,
        {
            "table": "contacts",
            "action": "update",
            "values": {"name": "hacked"},
            "filters": [{"column": "id", "op": "eq", "value": OTHER_CONTACT}],
            "returning": True,
        },
    ).json()["data"]
    assert hijack == []

    foreign_msg = _q(
        client,
        headers,
        {"table": "messages", "action": "insert", "values": {"conversation_id": OTHER_CONV, "sender_type": "agent", "content_text": "x"}},
    )
    assert foreign_msg.status_code == 403

    role = _q(
        client,
        headers,
        {"table": "profiles", "action": "update", "values": {"role": "super_admin"}, "filters": [{"column": "user_id", "op": "eq", "value": OLD_USER}]},
    )
    assert role.status_code == 403

    assert _q(client, headers, {"table": "admins", "action": "insert", "values": {"email": "x"}}).status_code == 403
    assert _q(client, headers, {"table": "user_messages", "select": "*"}).status_code == 403

    _q(client, headers, {"table": "contacts", "action": "delete", "filters": [{"column": "id", "op": "eq", "value": created["id"]}]})


def test_realtime_poll_only_returns_own_events(client):
    headers = _login(client, "old@example.com")
    cursor = client.get("/api/realtime/poll", headers=headers).json()["cursor"]

    from services.pg import get_admin_client

    admin = get_admin_client()
    admin.table("messages").insert({"conversation_id": OTHER_CONV, "sender_type": "customer", "content_text": "not yours"}).execute()
    admin.table("messages").insert({"conversation_id": OLD_CONV, "sender_type": "customer", "content_text": "yours"}).execute()

    events = client.get(f"/api/realtime/poll?after={cursor}", headers=headers).json()["events"]
    texts = [e["new"].get("content_text") for e in events if e["table"] == "messages"]
    assert texts == ["yours"]
    assert any(e["table"] == "messages" and e["eventType"] == "INSERT" for e in events)

    from services.pg import run_sql

    run_sql("DELETE FROM public.messages WHERE content_text IN ('yours', 'not yours')")


def test_super_admin_creates_and_disables_admin(client):
    from services.pg import run_sql

    run_sql("DELETE FROM public.app_users WHERE email = 'newadmin@example.com'")
    headers = _login(client, "old@example.com")
    run_sql("UPDATE public.profiles SET role = 'super_admin' WHERE user_id = %s::uuid", [OLD_USER])

    created = client.post(
        "/api/super-admin/admins",
        json={"full_name": "New Admin", "email": "newadmin@example.com", "password": PASSWORD},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    new_id = created.json()["user"]["id"]

    detail = client.get(f"/api/super-admin/admins/{new_id}", headers=headers).json()["admin"]
    assert detail["role"] == "admin" and detail["disabled"] is False

    login = client.post("/api/auth/login", json={"email": "newadmin@example.com", "password": PASSWORD})
    assert login.status_code == 200
    admin_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert client.delete(f"/api/super-admin/admins/{new_id}", headers=headers).status_code == 200
    assert client.get("/api/auth/me", headers=admin_headers).status_code == 401
    relogin = client.post("/api/auth/login", json={"email": "newadmin@example.com", "password": PASSWORD})
    assert relogin.status_code in (401, 403)

    run_sql("UPDATE public.profiles SET role = 'user' WHERE user_id = %s::uuid", [OLD_USER])


def test_fresh_user_sees_nothing_and_global_logout_revokes(client):
    headers = _login(client, "fresh@example.com")
    assert _q(client, headers, {"table": "contacts", "select": "*"}).json()["data"] == []

    assert client.post("/api/auth/logout", json={"scope": "global"}, headers=headers).status_code == 200
    assert client.get("/api/auth/me", headers=headers).status_code == 401
