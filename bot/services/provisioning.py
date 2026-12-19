"""Creating and renewing reseller panels (PasarGuard admins) for paid orders, and expiring time plans.

Every call to PasarGuard is safe to repeat:
- a new panel's username is fixed when the order is made, and the admin carries the note `bot-order:<id>`;
  if PasarGuard says the username exists with our note, the earlier attempt worked and we adopt it;
- a renewal's absolute target values are computed and saved once, before the first call, so a retry
  after a lost response sends the same values again instead of adding the volume twice.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, exists, or_, select

from bot.db import SessionMaker
from bot.db.models import Order, OrderStatus, OrderType, Panel, PanelStatus, PlanKind
from bot.pasarguard import PanelAdmin, PanelAPI, PanelConflict, PanelError, PanelNotFound, generate_password
from bot.services.notify import Notifier
from bot.services.orders import new_panel_username
from bot.utils import GIB, utcnow

log = logging.getLogger(__name__)

STALE_PROVISIONING = timedelta(minutes=10)


class UsernameCollision(PanelError):
    """The order's username belongs to an admin this bot did not create for this order."""


@dataclass(slots=True)
class ProvisionResult:
    status: str  # delivered | failed | skipped
    order: Order | None = None
    panel: Panel | None = None
    error: str | None = None
    password: str | None = None  # new panels only; shown once, never stored


def order_note(order_id: int) -> str:
    return f"bot-order:{order_id}"


def backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2 ** max(attempts - 1, 0), 30))


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Provisioner:
    def __init__(
        self,
        sm: SessionMaker,
        api: PanelAPI,
        notifier: Notifier,
        *,
        role_id: int,
        username_prefix: str = "rs",
        max_attempts: int = 5,
    ):
        self._sm = sm
        self._api = api
        self._notifier = notifier
        self._role_id = role_id
        self._prefix = username_prefix
        self._max_attempts = max_attempts
        self._running: set[int] = set()
        self._tasks: set[asyncio.Task] = set()  # keeps background tasks referenced until they finish

    # ---- orders -------------------------------------------------------------------------------------

    def start(self, order_id: int) -> asyncio.Task:
        """Provision in the background right after payment; the retry job covers anything this misses."""
        task = asyncio.create_task(self.process(order_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_log_task_error)
        return task

    async def process(self, order_id: int, *, force: bool = False) -> ProvisionResult:
        if order_id in self._running:
            return ProvisionResult("skipped")
        self._running.add(order_id)
        try:
            return await self._process(order_id, force=force)
        finally:
            self._running.discard(order_id)

    async def _process(self, order_id: int, *, force: bool) -> ProvisionResult:
        order = await self._claim(order_id, force=force)
        if order is None:
            return ProvisionResult("skipped")
        try:
            if order.type == OrderType.new:
                result = await self._deliver_new(order)
            else:
                result = await self._deliver_renew(order)
        except UsernameCollision as exc:
            return await self._fail(order, f"username collision: {exc}", new_username=True)
        except PanelError as exc:
            return await self._fail(order, str(exc))
        except Exception as exc:  # noqa: BLE001 - any bug must leave the order retryable, not stuck
            log.exception("provisioning order %s crashed", order_id)
            return await self._fail(order, f"{type(exc).__name__}: {exc}")
        if result.status == "delivered":
            try:
                await self._notifier.panel_delivered(order=result.order, panel=result.panel, password=result.password)
            except Exception:  # noqa: BLE001
                log.exception("could not notify delivery of order %s", order_id)
        return result

    async def _claim(self, order_id: int, *, force: bool) -> Order | None:
        now = utcnow()
        async with self._sm.begin() as session:
            order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update(skip_locked=True))
            if order is None:
                return None
            if order.status == OrderStatus.paid:
                pass
            elif order.status == OrderStatus.failed:
                due = order.next_attempt_at is None or order.next_attempt_at <= now
                if not force and (order.attempts >= self._max_attempts or not due):
                    return None
            elif order.status == OrderStatus.provisioning:
                if order.updated_at > now - STALE_PROVISIONING:
                    return None  # another worker is on it
            else:
                return None
            order.status = OrderStatus.provisioning
            order.attempts += 1
            order.updated_at = now
            return order

    async def _fail(self, order: Order, error: str, *, new_username: bool = False) -> ProvisionResult:
        log.warning("order %s attempt %s failed: %s", order.id, order.attempts, error)
        alert = False
        async with self._sm.begin() as session:
            current = await session.scalar(select(Order).where(Order.id == order.id).with_for_update())
            if current is None or current.status != OrderStatus.provisioning:
                return ProvisionResult("skipped", current)
            current.status = OrderStatus.failed
            current.last_error = error[:2000]
            current.next_attempt_at = utcnow() + backoff(current.attempts)
            if new_username and current.type == OrderType.new:
                current.panel_username = new_panel_username(self._prefix)
            if current.attempts >= self._max_attempts and not current.admins_alerted:
                current.admins_alerted = True
                alert = True
        if alert:
            try:
                await self._notifier.provisioning_stalled(order=current)
            except Exception:  # noqa: BLE001
                log.exception("could not report stalled order %s", order.id)
        return ProvisionResult("failed", current, error=error)

    async def _save_targets(self, order_id: int, targets: dict) -> None:
        async with self._sm.begin() as session:
            current = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
            if current is not None and current.targets is None:
                current.targets = targets

    async def _deliver_new(self, order: Order) -> ProvisionResult:
        if order.targets is None:
            expires = utcnow() + timedelta(days=order.duration_days) if order.duration_days else None
            order.targets = {
                "data_limit": order.data_gb * GIB if order.data_gb else None,
                "max_users": order.max_users,
                "expires_at": expires.isoformat() if expires else None,
            }
            await self._save_targets(order.id, order.targets)
        targets = order.targets

        async with self._sm() as session:
            already_linked = await session.scalar(
                select(exists().where(Panel.user_id == order.user_id, Panel.telegram_linked.is_(True)))
            )
        password = generate_password()
        admin = await self._create_or_adopt(order, targets, None if already_linked else order.user_id, password)

        async with self._sm.begin() as session:
            current = await session.scalar(select(Order).where(Order.id == order.id).with_for_update())
            if current is None or current.status != OrderStatus.provisioning:
                return ProvisionResult("skipped", current)
            panel = Panel(
                user_id=order.user_id,
                kind=order.kind,
                panel_username=admin.username,
                panel_admin_id=admin.id,
                data_limit_bytes=targets["data_limit"],
                max_users=targets["max_users"],
                expires_at=_dt(targets["expires_at"]),
                status=PanelStatus.active,
                telegram_linked=admin.telegram_id == order.user_id,
            )
            session.add(panel)
            await session.flush()
            current.panel_id = panel.id
            current.status = OrderStatus.delivered
            current.delivered_at = utcnow()
            current.last_error = None
        return ProvisionResult("delivered", current, panel, password=password)

    async def _create_or_adopt(
        self, order: Order, targets: dict, telegram_id: int | None, password: str
    ) -> PanelAdmin:
        note = order_note(order.id)
        try:
            return await self._api.create_admin(
                username=order.panel_username,
                password=password,
                role_id=self._role_id,
                data_limit=targets["data_limit"],
                max_users=targets["max_users"],
                telegram_id=telegram_id,
                note=note,
            )
        except PanelConflict as exc:
            if exc.is_telegram_taken and telegram_id is not None:
                # PasarGuard allows one admin per Telegram id; later panels are made without it.
                return await self._create_or_adopt(order, targets, None, password)
            if not exc.is_username_taken:
                raise
        existing = await self._api.get_admin(username=order.panel_username)
        if existing is None or existing.note != note:
            raise UsernameCollision(order.panel_username or "")
        # An earlier attempt created it and its response was lost: make it match and set a new password.
        return await self._api.modify_admin(
            existing.id,
            password=password,
            data_limit=targets["data_limit"] or 0,
            max_users=targets["max_users"],
            status="active",
        )

    async def _deliver_renew(self, order: Order) -> ProvisionResult:
        if order.panel_id is None:
            raise PanelError("renewal without a panel")
        if order.targets is None:
            async with self._sm.begin() as session:
                panel = await session.scalar(select(Panel).where(Panel.id == order.panel_id).with_for_update())
                current = await session.scalar(select(Order).where(Order.id == order.id).with_for_update())
                if panel is None or current is None:
                    raise PanelError("panel or order missing")
                if panel.status == PanelStatus.blocked:
                    raise PanelError("panel is blocked by an admin")
                if current.targets is None:
                    live = await self._api.get_admin(admin_id=panel.panel_admin_id)
                    if live is None:
                        raise PanelNotFound(f"admin {panel.panel_admin_id} not found on the panel")
                    current.targets = renewal_targets(order, panel, live, utcnow())
                order.targets = current.targets
        targets = order.targets

        async with self._sm.begin() as session:
            current = await session.scalar(select(Order).where(Order.id == order.id).with_for_update())
            if current is None or current.status != OrderStatus.provisioning:
                return ProvisionResult("skipped", current)
            panel = await session.scalar(select(Panel).where(Panel.id == order.panel_id).with_for_update())
            if panel is None:
                raise PanelError("panel missing")
            await self._api.modify_admin(
                panel.panel_admin_id,
                data_limit=targets["data_limit"] or 0,
                max_users=targets["max_users"],
                status="active",
            )
            panel.data_limit_bytes = targets["data_limit"]
            panel.max_users = targets["max_users"]
            panel.expires_at = _dt(targets["expires_at"])
            panel.status = PanelStatus.active
            panel.expiry_notice_level = 0
            current.status = OrderStatus.delivered
            current.delivered_at = utcnow()
            current.last_error = None
        return ProvisionResult("delivered", current, panel)

    async def run_retries(self) -> int:
        now = utcnow()
        async with self._sm() as session:
            ids = list(
                await session.scalars(
                    select(Order.id)
                    .where(
                        or_(
                            Order.status == OrderStatus.paid,
                            and_(
                                Order.status == OrderStatus.failed,
                                Order.attempts < self._max_attempts,
                                Order.next_attempt_at <= now,
                            ),
                            and_(
                                Order.status == OrderStatus.provisioning,
                                Order.updated_at < now - STALE_PROVISIONING,
                            ),
                        )
                    )
                    .order_by(Order.id)
                    .limit(50)
                )
            )
        for order_id in ids:
            await self.process(order_id)
        return len(ids)

    async def cleanup_refunded(self, order: Order) -> bool | None:
        """After refunding a failed new order, remove an admin an earlier attempt may have left behind.

        Returns True if one was removed, False if there was none, None if the panel could not be checked.
        """
        if order.type != OrderType.new or not order.panel_username:
            return False
        try:
            existing = await self._api.get_admin(username=order.panel_username)
            if existing is not None and existing.note == order_note(order.id):
                await self._api.delete_admin(existing.id)
                return True
        except PanelError:
            log.warning("cleanup of refunded order %s failed", order.id, exc_info=True)
            return None
        return False

    # ---- panels -------------------------------------------------------------------------------------

    async def live_info(self, panel: Panel) -> PanelAdmin | None:
        try:
            return await self._api.get_admin(admin_id=panel.panel_admin_id)
        except PanelError:
            log.warning("could not read panel %s from PasarGuard", panel.id, exc_info=True)
            return None

    async def reset_password(self, panel: Panel) -> str:
        if panel.status == PanelStatus.blocked:
            raise PanelError("panel is blocked")
        password = generate_password()
        await self._api.modify_admin(panel.panel_admin_id, password=password)
        return password

    async def set_blocked(self, panel_id: int, blocked: bool) -> Panel | None:
        async with self._sm.begin() as session:
            panel = await session.scalar(select(Panel).where(Panel.id == panel_id).with_for_update())
            if panel is None:
                return None
            if blocked:
                await self._api.modify_admin(panel.panel_admin_id, status="disabled")
                panel.status = PanelStatus.blocked
            else:
                expired = panel.expires_at is not None and panel.expires_at <= utcnow()
                if not expired:
                    live = await self._api.get_admin(admin_id=panel.panel_admin_id)
                    if live is None:
                        raise PanelNotFound(f"admin {panel.panel_admin_id} not found on the panel")
                    # Sending the limit again makes PasarGuard recompute active/limited.
                    await self._api.modify_admin(panel.panel_admin_id, status="active", data_limit=live.data_limit or 0)
                panel.status = PanelStatus.expired if expired else PanelStatus.active
            return panel

    async def run_expiry(self) -> tuple[int, int]:
        """Disable time plans that ran out and send reminders. Returns (expired, reminded)."""
        now = utcnow()
        expired = reminded = 0
        async with self._sm() as session:
            due = list(
                await session.scalars(
                    select(Panel.id).where(
                        Panel.status == PanelStatus.active, Panel.expires_at.is_not(None), Panel.expires_at <= now
                    )
                )
            )
        for panel_id in due:
            async with self._sm.begin() as session:
                panel = await session.scalar(
                    select(Panel).where(Panel.id == panel_id).with_for_update(skip_locked=True)
                )
                if panel is None or panel.status != PanelStatus.active or not panel.expires_at:
                    continue
                if panel.expires_at > utcnow():
                    continue  # renewed meanwhile
                try:
                    await self._api.modify_admin(panel.panel_admin_id, status="disabled")
                except PanelNotFound:
                    log.warning("expired panel %s no longer exists on PasarGuard", panel.id)
                except PanelError:
                    log.warning("could not disable expired panel %s; will retry", panel.id, exc_info=True)
                    continue
                panel.status = PanelStatus.expired
            expired += 1
            await self._safe(self._notifier.panel_expired(panel=panel))

        async with self._sm.begin() as session:
            soon = list(
                await session.scalars(
                    select(Panel)
                    .where(
                        Panel.status == PanelStatus.active,
                        Panel.expires_at.is_not(None),
                        Panel.expires_at > now,
                        Panel.expires_at <= now + timedelta(days=3),
                        Panel.expiry_notice_level < 2,
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            to_notify = []
            for panel in soon:
                level = 2 if panel.expires_at <= now + timedelta(days=1) else 1
                if panel.expiry_notice_level < level:
                    panel.expiry_notice_level = level
                    to_notify.append(panel)
        for panel in to_notify:
            reminded += 1
            await self._safe(self._notifier.expiry_reminder(panel=panel))
        return expired, reminded

    @staticmethod
    async def _safe(coro) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001
            log.exception("notification failed")


def renewal_targets(order: Order, panel: Panel, live: PanelAdmin, now: datetime) -> dict:
    """Absolute values after renewing `panel` with `order` (rules in docs/DESIGN.md, section 3)."""
    kind = PlanKind(order.kind)
    if kind.has_volume and order.data_gb:
        # A panel the owner made unlimited by hand stays unlimited.
        data_limit = None if live.data_limit is None else live.data_limit + order.data_gb * GIB
    else:
        data_limit = live.data_limit
    if order.duration_days:
        base = max(now, panel.expires_at) if panel.expires_at else now
        expires_at = (base + timedelta(days=order.duration_days)).isoformat()
    else:
        expires_at = panel.expires_at.isoformat() if panel.expires_at else None
    if order.max_users:
        max_users = max(order.max_users, panel.max_users or 0, live.max_users or 0)
    else:
        max_users = live.max_users if live.max_users is not None else panel.max_users
    return {"data_limit": data_limit, "max_users": max_users, "expires_at": expires_at}


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("background provisioning failed", exc_info=task.exception())
