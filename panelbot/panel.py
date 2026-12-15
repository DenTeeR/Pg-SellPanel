import json
import secrets
import sqlite3
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class RemoteError(Exception):
    def __init__(self, service: str, status: int | None = None):
        self.status = status
        message = f"{service} HTTP {status}" if status else f"{service} unavailable"
        super().__init__(message)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(service, url, method="GET", payload=None, headers=None, timeout=5):
    request_headers = {"Accept": "application/json", **(headers or {})}
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
    request = Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        headers=request_headers,
        method=method,
    )
    try:
        with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        error.close()
        raise RemoteError(service, error.code) from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise RemoteError(service) from None


def temporary_password():
    return secrets.token_urlsafe(20) + "AaBb12!"


class PasarGuard:
    def __init__(self, url, api_key, role_id, dashboard_path="/dashboard/"):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path.rstrip("/")
        ):
            raise ValueError("PASARGUARD_URL must be the HTTPS origin of the test panel")
        if not api_key or role_id <= 1:
            raise ValueError("A PasarGuard API key and a reseller role ID are required")
        dashboard = urlsplit(dashboard_path)
        if (
            dashboard.scheme or dashboard.netloc or dashboard.query or dashboard.fragment
            or not dashboard.path.startswith("/") or "\\" in dashboard.path
        ):
            raise ValueError("PASARGUARD_DASHBOARD_PATH must be a path on the panel host")
        self.url = url.rstrip("/")
        self.login_url = self.url + dashboard.path
        self.api_key = api_key
        self.role_id = role_id

    def call(self, method, path, payload=None):
        return request_json(
            "PasarGuard", self.url + path, method, payload, {"X-Api-Key": self.api_key}
        )

    def check_role(self):
        role = self.call("GET", f"/api/admin-role/{self.role_id}")
        permissions = role.get("permissions") or {}
        users = permissions.get("users") or {}
        if (
            role.get("is_owner")
            or not role.get("disconnect_users_when_disabled")
            or not role.get("disconnect_users_when_limited")
            or users.get("set_owner")
            or any(
                actions and any(actions.values())
                for resource, actions in permissions.items()
                if resource not in {"users", "templates", "groups", "client_templates"}
            )
            or any(
                users.get(action) not in (None, False, {"scope": 1})
                for action in ("read", "update", "delete", "reset_usage", "revoke_sub", "activate_next_plan")
            )
            or any(
                (permissions.get(resource) or {}).get(action)
                for resource in ("templates", "groups", "client_templates")
                for action in ("create", "update", "delete")
            )
        ):
            raise ValueError(
                "Use a reseller role scoped to its own users, with no administrative grants "
                "and with both user disconnection options enabled"
            )

    def get(self, panel):
        query = urlencode({"usernames": panel["username"], "limit": 1})
        accounts = self.call("GET", f"/api/admins?{query}")["admins"]
        if not accounts:
            return None
        account = accounts[0]
        if (
            account["username"] != panel["username"]
            or account.get("note") != f"panelbot:{panel['id']}"
            or (account.get("role") or {}).get("id") != self.role_id
            or (panel["remote_id"] is not None and account["id"] != panel["remote_id"])
        ):
            raise ValueError("PasarGuard account does not match the stored panel")
        return account

    def apply(self, panel, suspend):
        account = self.get(panel)
        if account is None:
            if panel["remote_id"] is not None:
                raise ValueError("The previously provisioned PasarGuard account is missing")
            payload = {
                "username": panel["username"],
                "password": temporary_password(),
                "note": f"panelbot:{panel['id']}",
                "role_id": self.role_id,
            }
        else:
            payload = {}
        if panel["kind"] == "timed":
            desired = "disabled" if suspend else "active"
            if account is None or account["status"] != desired:
                payload["status"] = desired
            limits = (account or {}).get("permission_overrides") or {}
            if limits.get("max_users") != panel["seats"]:
                payload["permission_overrides"] = {**limits, "max_users": panel["seats"]}
        else:
            releasing = account is not None and account["status"] == "disabled" and (
                "hold_pending" in panel.keys() and panel["hold_pending"] and not suspend
            )
            if suspend and (account is None or account["status"] != "disabled"):
                payload["status"] = "disabled"
            elif releasing:
                payload["status"] = "active"
            if account is None or account.get("data_limit") != panel["quota"] or releasing:
                # Sending the quota on release lets PasarGuard restore its limited status if necessary.
                payload["data_limit"] = panel["quota"]
        if account is None:
            return self.call("POST", "/api/admin", payload)
        if payload:
            return self.call("PUT", f"/api/admin/by-id/{account['id']}", payload)
        return account

    def issue_password(self, panel):
        account = self.get(panel)
        if account is None or account["status"] != "active":
            raise ValueError("Panel is not active")
        password = temporary_password()
        self.call("PUT", f"/api/admin/by-id/{account['id']}", {"password": password})
        return password


class DemoPanel:
    login_url = None

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    seats INTEGER, data_limit INTEGER, timed_disabled INTEGER NOT NULL,
                    used_traffic INTEGER NOT NULL DEFAULT 0
                )
            """)

    def get(self, panel):
        row = self.db.execute(
            "SELECT * FROM accounts WHERE username = ?", (panel["username"],)
        ).fetchone()
        if row is None:
            return None
        account = dict(row)
        if account["timed_disabled"]:
            account["status"] = "disabled"
        elif account["data_limit"] and account["used_traffic"] >= account["data_limit"]:
            account["status"] = "limited"
        else:
            account["status"] = "active"
        account["users_connected"] = account["status"] == "active"
        return account

    def apply(self, panel, suspend):
        with self.db:
            self.db.execute("""
                INSERT INTO accounts (username, seats, data_limit, timed_disabled)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    seats = excluded.seats, data_limit = excluded.data_limit,
                    timed_disabled = excluded.timed_disabled
            """, (panel["username"], panel["seats"], panel["quota"], suspend))
        return self.get(panel)

    def issue_password(self, panel):
        raise ValueError("The simulator has no dashboard login")

    def consume(self, panel, amount):
        with self.db:
            self.db.execute(
                "UPDATE accounts SET used_traffic = used_traffic + ? WHERE username = ?",
                (amount, panel["username"]),
            )
