"""Small async client for the parts of the PasarGuard API the bot uses (admin accounts = reseller panels)."""

from __future__ import annotations

import logging
import secrets
import string
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)


class PanelError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status
        self.detail = message


class PanelUnavailable(PanelError):
    """Network error, timeout or 5xx: the request may or may not have been applied."""


class PanelConflict(PanelError):
    @property
    def is_telegram_taken(self) -> bool:
        return "telegram id" in self.detail.lower()

    @property
    def is_username_taken(self) -> bool:
        return "already exists" in self.detail.lower()


class PanelNotFound(PanelError):
    pass


@dataclass(slots=True)
class PanelAdmin:
    id: int
    username: str
    status: str  # active | disabled | limited
    data_limit: int | None  # bytes; None or 0 = unlimited
    used_traffic: int
    total_users: int
    max_users: int | None  # from permission_overrides
    note: str | None
    telegram_id: int | None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> PanelAdmin:
        overrides = data.get("permission_overrides") or {}
        data_limit = data.get("data_limit")
        return cls(
            id=int(data["id"]),
            username=data["username"],
            status=str(data.get("status") or "active"),
            data_limit=data_limit if data_limit else None,
            used_traffic=int(data.get("used_traffic") or 0),
            total_users=int(data.get("total_users") or 0),
            max_users=overrides.get("max_users"),
            note=data.get("note"),
            telegram_id=data.get("telegram_id"),
        )


class PanelAPI(Protocol):
    async def create_admin(
        self,
        *,
        username: str,
        password: str,
        role_id: int,
        data_limit: int | None,
        max_users: int | None,
        telegram_id: int | None,
        note: str,
    ) -> PanelAdmin: ...

    async def modify_admin(
        self,
        admin_id: int,
        *,
        password: str | None = None,
        data_limit: int | None = None,
        max_users: int | None = None,
        status: str | None = None,
    ) -> PanelAdmin: ...

    async def get_admin(self, *, admin_id: int | None = None, username: str | None = None) -> PanelAdmin | None: ...

    async def delete_admin(self, admin_id: int) -> None: ...


_SPECIALS = "!@#$%*-_=+?"


def generate_password(length: int = 16) -> str:
    """A password that passes PasarGuard's rules: >=12 chars, 2 digits, 2 upper, 2 lower, 1 special, no quotes."""
    required = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(string.digits),
        secrets.choice(_SPECIALS),
    ]
    alphabet = string.ascii_letters + string.digits
    rest = [secrets.choice(alphabet) for _ in range(length - len(required))]
    chars = required + rest
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


class PasarGuardClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        verify: bool = True,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,  # tests
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            verify=verify,
            timeout=timeout,
            transport=transport,
            trust_env=transport is None,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise PanelUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 500:
            raise PanelUnavailable(f"HTTP {response.status_code}", response.status_code)
        if response.status_code >= 400:
            detail = _error_detail(response)
            if response.status_code == 409:
                raise PanelConflict(detail, 409)
            if response.status_code == 404:
                raise PanelNotFound(detail, 404)
            raise PanelError(f"HTTP {response.status_code}: {detail}", response.status_code)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def create_admin(
        self,
        *,
        username: str,
        password: str,
        role_id: int,
        data_limit: int | None,
        max_users: int | None,
        telegram_id: int | None,
        note: str,
    ) -> PanelAdmin:
        body: dict[str, Any] = {
            "username": username,
            "password": password,
            "role_id": role_id,
            "data_limit": data_limit or None,
            "telegram_id": telegram_id,
            "note": note,
            "permission_overrides": {"max_users": max_users} if max_users else None,
        }
        return PanelAdmin.from_api(await self._request("POST", "/api/admin", json=body))

    async def modify_admin(
        self,
        admin_id: int,
        *,
        password: str | None = None,
        data_limit: int | None = None,
        max_users: int | None = None,
        status: str | None = None,
    ) -> PanelAdmin:
        """Only the given fields change. data_limit=0 makes the volume unlimited."""
        body: dict[str, Any] = {}
        if password is not None:
            body["password"] = password
        if data_limit is not None:
            body["data_limit"] = data_limit
        if max_users is not None:
            body["permission_overrides"] = {"max_users": max_users}
        if status is not None:
            body["status"] = status
        return PanelAdmin.from_api(await self._request("PUT", f"/api/admin/by-id/{admin_id}", json=body))

    async def get_admin(self, *, admin_id: int | None = None, username: str | None = None) -> PanelAdmin | None:
        if (admin_id is None) == (username is None):
            raise ValueError("give exactly one of admin_id or username")
        params = {"ids": admin_id} if admin_id is not None else {"usernames": username}
        data = await self._request("GET", "/api/admins", params=params)
        for item in data.get("admins", []):
            if (admin_id is not None and item.get("id") == admin_id) or (
                username is not None and item.get("username") == username
            ):
                return PanelAdmin.from_api(item)
        return None

    async def delete_admin(self, admin_id: int) -> None:
        await self._request("DELETE", f"/api/admin/by-id/{admin_id}")


def _error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    detail = payload.get("detail") if isinstance(payload, dict) else payload
    if isinstance(detail, list):  # FastAPI validation errors
        return "; ".join(str(item.get("msg", item)) if isinstance(item, dict) else str(item) for item in detail)
    return str(detail)[:300]
