from __future__ import annotations

from dataclasses import dataclass, field

from bot.db.models import Order, Panel
from bot.pasarguard import PanelAdmin, PanelConflict, PanelNotFound, PanelUnavailable


@dataclass
class FakeAdmin:
    id: int
    username: str
    password: str
    role_id: int
    data_limit: int | None
    max_users: int | None
    telegram_id: int | None
    note: str | None
    status: str = "active"
    used_traffic: int = 0
    total_users: int = 0

    def view(self) -> PanelAdmin:
        return PanelAdmin(
            id=self.id,
            username=self.username,
            status=self.status,
            data_limit=self.data_limit or None,
            used_traffic=self.used_traffic,
            total_users=self.total_users,
            max_users=self.max_users,
            note=self.note,
            telegram_id=self.telegram_id,
        )


@dataclass
class FakePanel:
    """In-memory stand-in for PasarGuard with the same rules the bot relies on."""

    admins: dict[int, FakeAdmin] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    # Exceptions raised before a call is applied (request never reached the panel).
    fail_before: list[Exception] = field(default_factory=list)
    # Exceptions raised after a call is applied (the response was lost).
    fail_after: list[Exception] = field(default_factory=list)
    _next_id: int = 100

    def _pre(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_before:
            raise self.fail_before.pop(0)

    def _post(self) -> None:
        if self.fail_after:
            raise self.fail_after.pop(0)

    def by_username(self, username: str) -> FakeAdmin | None:
        return next((a for a in self.admins.values() if a.username == username), None)

    async def create_admin(self, *, username, password, role_id, data_limit, max_users, telegram_id, note):
        self._pre("create")
        if telegram_id is not None and any(a.telegram_id == telegram_id for a in self.admins.values()):
            raise PanelConflict("Telegram ID is already assigned to another admin.", 409)
        if self.by_username(username):
            raise PanelConflict("Admin already exists", 409)
        self._next_id += 1
        admin = FakeAdmin(self._next_id, username, password, role_id, data_limit, max_users, telegram_id, note)
        self.admins[admin.id] = admin
        self._post()
        return admin.view()

    async def modify_admin(self, admin_id, *, password=None, data_limit=None, max_users=None, status=None):
        self._pre("modify")
        admin = self.admins.get(admin_id)
        if admin is None:
            raise PanelNotFound("Admin not found", 404)
        if status is not None:
            admin.status = status
        if data_limit is not None:
            admin.data_limit = data_limit if data_limit > 0 else None
            if admin.status != "disabled":
                limited = admin.data_limit is not None and admin.used_traffic >= admin.data_limit
                admin.status = "limited" if limited else "active"
        if max_users is not None:
            admin.max_users = max_users
        if password is not None:
            admin.password = password
        self._post()
        return admin.view()

    async def get_admin(self, *, admin_id=None, username=None):
        self._pre("get")
        admin = self.admins.get(admin_id) if admin_id is not None else self.by_username(username)
        return admin.view() if admin else None

    async def delete_admin(self, admin_id):
        self._pre("delete")
        if self.admins.pop(admin_id, None) is None:
            raise PanelNotFound("Admin not found", 404)


def lost_response() -> PanelUnavailable:
    return PanelUnavailable("ReadTimeout: response lost")


@dataclass
class RecordingNotifier:
    delivered: list[tuple[int, int, str | None]] = field(default_factory=list)
    stalled: list[int] = field(default_factory=list)
    expired: list[int] = field(default_factory=list)
    reminders: list[tuple[int, int]] = field(default_factory=list)

    async def panel_delivered(self, *, order: Order, panel: Panel, password: str | None) -> None:
        self.delivered.append((order.id, panel.id, password))

    async def provisioning_stalled(self, *, order: Order) -> None:
        self.stalled.append(order.id)

    async def panel_expired(self, *, panel: Panel) -> None:
        self.expired.append(panel.id)

    async def expiry_reminder(self, *, panel: Panel) -> None:
        self.reminders.append((panel.id, panel.expiry_notice_level))
