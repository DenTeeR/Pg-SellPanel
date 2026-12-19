"""The HTTP client against a mock transport that mirrors the PasarGuard 5.6 endpoints the bot uses
(app/routers/admin.py, app/routers/authentication.py, app/models/admin.py in PasarGuard)."""

from __future__ import annotations

import json

import httpx
import pytest

from bot.pasarguard import PanelConflict, PanelError, PanelNotFound, PanelUnavailable, PasarGuardClient


class MockPanel:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.admins: dict[int, dict] = {}
        self.next_id = 10
        self.fail_with: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("X-Api-Key") != "secret":
            return httpx.Response(401, json={"detail": "Not authenticated"})
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"detail": "boom"})
        path, method = request.url.path, request.method
        if method == "POST" and path == "/api/admin":
            body = json.loads(request.content)
            if any(a["username"] == body["username"] for a in self.admins.values()):
                return httpx.Response(409, json={"detail": "Admin already exists"})
            if body.get("telegram_id") and any(a.get("telegram_id") == body["telegram_id"] for a in self.admins.values()):
                return httpx.Response(409, json={"detail": "Telegram ID is already assigned to another admin."})
            self.next_id += 1
            admin = {
                "id": self.next_id,
                "username": body["username"],
                "telegram_id": body.get("telegram_id"),
                "data_limit": body.get("data_limit"),
                "used_traffic": 0,
                "total_users": 0,
                "status": "active",
                "note": body.get("note"),
                "permission_overrides": (
                    {"max_users": None, "data_limit_min": None} | body["permission_overrides"]
                    if body.get("permission_overrides")
                    else None
                ),
                "role": {"id": body["role_id"], "name": "reseller", "is_owner": False},
            }
            self.admins[admin["id"]] = admin
            return httpx.Response(201, json=admin)
        if path.startswith("/api/admin/by-id/"):
            admin_id = int(path.rsplit("/", 1)[1])
            admin = self.admins.get(admin_id)
            if admin is None:
                return httpx.Response(404, json={"detail": "Admin not found"})
            if method == "DELETE":
                del self.admins[admin_id]
                return httpx.Response(204)
            if method == "PUT":
                body = json.loads(request.content)
                if "data_limit" in body:
                    admin["data_limit"] = body["data_limit"] or None
                if "status" in body:
                    admin["status"] = body["status"]
                if "permission_overrides" in body:
                    admin["permission_overrides"] = body["permission_overrides"]
                return httpx.Response(200, json=admin)
        if method == "GET" and path == "/api/admins":
            ids = request.url.params.get_list("ids")
            names = request.url.params.get_list("usernames")
            found = [a for a in self.admins.values() if str(a["id"]) in ids or a["username"] in names]
            return httpx.Response(200, json={"admins": found, "total": len(found), "active": 0, "disabled": 0})
        if method == "POST" and path == "/api/admin/validation-error":
            return httpx.Response(422, json={"detail": [{"msg": "Password must be at least 12 characters long"}]})
        return httpx.Response(404, json={"detail": "Not Found"})


@pytest.fixture
def mock():
    return MockPanel()


@pytest.fixture
async def client(mock):
    c = PasarGuardClient("https://panel.example.com/", "secret", transport=httpx.MockTransport(mock.handler))
    yield c
    await c.close()


async def test_create_sends_pasarguard_shape(client, mock):
    admin = await client.create_admin(
        username="rsab12cd34ef",
        password="Aa11!xxxxxxxxx",
        role_id=3,
        data_limit=100 * 1024**3,
        max_users=50,
        telegram_id=1001,
        note="bot-order:1",
    )
    request = mock.requests[-1]
    assert request.url == "https://panel.example.com/api/admin"
    assert request.headers["X-Api-Key"] == "secret"
    body = json.loads(request.content)
    assert body == {
        "username": "rsab12cd34ef",
        "password": "Aa11!xxxxxxxxx",
        "role_id": 3,
        "data_limit": 100 * 1024**3,
        "telegram_id": 1001,
        "note": "bot-order:1",
        "permission_overrides": {"max_users": 50},
    }
    assert (admin.id, admin.max_users, admin.data_limit, admin.note) == (11, 50, 100 * 1024**3, "bot-order:1")


async def test_unlimited_values_are_sent_as_null(client, mock):
    admin = await client.create_admin(
        username="u1", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=None, note="n"
    )
    body = json.loads(mock.requests[-1].content)
    assert body["data_limit"] is None and body["permission_overrides"] is None
    assert admin.data_limit is None and admin.max_users is None


async def test_conflicts_are_told_apart(client):
    await client.create_admin(username="u1", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=5, note="n")
    with pytest.raises(PanelConflict) as same_name:
        await client.create_admin(username="u1", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=None, note="n")
    assert same_name.value.is_username_taken and not same_name.value.is_telegram_taken
    with pytest.raises(PanelConflict) as same_tg:
        await client.create_admin(username="u2", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=5, note="n")
    assert same_tg.value.is_telegram_taken


async def test_modify_sends_only_given_fields(client, mock):
    admin = await client.create_admin(username="u1", password="p", role_id=3, data_limit=1, max_users=None, telegram_id=None, note="n")
    await client.modify_admin(admin.id, data_limit=0, status="active")
    request = mock.requests[-1]
    assert (request.method, request.url.path) == ("PUT", f"/api/admin/by-id/{admin.id}")
    assert json.loads(request.content) == {"data_limit": 0, "status": "active"}
    await client.modify_admin(admin.id, max_users=20, password="Bb22@yyyyyyyyy")
    assert json.loads(mock.requests[-1].content) == {"password": "Bb22@yyyyyyyyy", "permission_overrides": {"max_users": 20}}


async def test_get_by_id_and_username(client, mock):
    created = await client.create_admin(username="u1", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=None, note="n")
    assert (await client.get_admin(admin_id=created.id)).username == "u1"
    assert mock.requests[-1].url.params["ids"] == str(created.id)
    assert (await client.get_admin(username="u1")).id == created.id
    assert mock.requests[-1].url.params["usernames"] == "u1"
    assert await client.get_admin(username="nobody") is None
    with pytest.raises(ValueError):
        await client.get_admin()


async def test_delete_and_not_found(client):
    created = await client.create_admin(username="u1", password="p", role_id=3, data_limit=None, max_users=None, telegram_id=None, note="n")
    await client.delete_admin(created.id)
    with pytest.raises(PanelNotFound):
        await client.delete_admin(created.id)


async def test_server_and_network_errors_are_retryable(client, mock):
    mock.fail_with = 502
    with pytest.raises(PanelUnavailable):
        await client.get_admin(username="u1")

    def broken(request):
        raise httpx.ConnectError("connection refused")

    offline = PasarGuardClient("https://panel.example.com", "secret", transport=httpx.MockTransport(broken))
    with pytest.raises(PanelUnavailable):
        await offline.get_admin(username="u1")
    await offline.close()


async def test_auth_and_validation_errors_are_readable(client, mock):
    bad = PasarGuardClient("https://panel.example.com", "wrong", transport=httpx.MockTransport(mock.handler))
    with pytest.raises(PanelError) as auth:
        await bad.get_admin(username="u1")
    assert auth.value.status == 401 and not isinstance(auth.value, PanelUnavailable)
    await bad.close()
    with pytest.raises(PanelError) as invalid:
        await client._request("POST", "/api/admin/validation-error", json={})
    assert "at least 12 characters" in str(invalid.value)
