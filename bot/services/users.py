from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from bot.db import SessionMaker
from bot.db.models import Order, OrderStatus, Panel, PanelStatus, TopUp, TopUpStatus, User
from bot.services import ledger
from bot.utils import utcnow


async def touch_user(sm: SessionMaker, user_id: int, username: str | None, full_name: str) -> User:
    """Create the user on first contact and keep their name current."""
    async with sm.begin() as session:
        stmt = (
            insert(User)
            .values(id=user_id, username=username, full_name=full_name[:256])
            .on_conflict_do_update(
                index_elements=[User.id],
                set_={"username": username, "full_name": full_name[:256], "last_seen_at": func.now()},
            )
            .returning(User)
        )
        return (await session.scalars(stmt)).one()


async def get_user(sm: SessionMaker, user_id: int) -> User | None:
    async with sm() as session:
        return await session.get(User, user_id)


async def set_banned(sm: SessionMaker, user_id: int, banned: bool) -> User | None:
    async with sm.begin() as session:
        user = await session.get(User, user_id, with_for_update=True)
        if user is not None:
            user.is_banned = banned
        return user


async def adjust_balance(
    sm: SessionMaker, *, user_id: int, amount: int, admin_id: int, note: str, request_key: str
) -> ledger.LedgerResult:
    """Manual credit/debit by an admin. `request_key` makes a double-submitted form apply once."""
    async with sm.begin() as session:
        return await ledger.apply(
            session,
            user_id=user_id,
            amount=amount,
            kind="adjust",
            key=f"adjust:{request_key}",
            note=note[:500],
            created_by=admin_id,
        )


@dataclass(slots=True)
class AccountSummary:
    user: User
    orders_delivered: int
    panels_active: int


async def account_summary(sm: SessionMaker, user_id: int) -> AccountSummary | None:
    async with sm() as session:
        user = await session.get(User, user_id)
        if user is None:
            return None
        orders = await session.scalar(
            select(func.count(Order.id)).where(Order.user_id == user_id, Order.status == OrderStatus.delivered)
        )
        panels = await session.scalar(
            select(func.count(Panel.id)).where(Panel.user_id == user_id, Panel.status == PanelStatus.active)
        )
        return AccountSummary(user, int(orders or 0), int(panels or 0))


async def recent_ledger(sm: SessionMaker, user_id: int, limit: int = 10):
    async with sm() as session:
        return await ledger.recent_entries(session, user_id, limit)


@dataclass(slots=True)
class Stats:
    users_total: int
    users_today: int
    sales_total: int
    sales_today: int
    orders_today: int
    panels_active: int
    topups_pending: int
    orders_failed: int


async def stats(sm: SessionMaker) -> Stats:
    # "Today" is the last 24 hours, which avoids timezone edge cases in a quick dashboard.
    since = utcnow() - timedelta(days=1)
    async with sm() as session:
        users_total = await session.scalar(select(func.count(User.id)))
        users_today = await session.scalar(select(func.count(User.id)).where(User.created_at >= since))
        delivered = select(Order).where(Order.status == OrderStatus.delivered).subquery()
        sales_total = await session.scalar(select(func.coalesce(func.sum(delivered.c.price), 0)))
        sales_today = await session.scalar(
            select(func.coalesce(func.sum(delivered.c.price), 0)).where(delivered.c.paid_at >= since)
        )
        orders_today = await session.scalar(
            select(func.count()).select_from(delivered).where(delivered.c.paid_at >= since)
        )
        panels_active = await session.scalar(select(func.count(Panel.id)).where(Panel.status == PanelStatus.active))
        topups_pending = await session.scalar(
            select(func.count(TopUp.id)).where(TopUp.status == TopUpStatus.pending_review)
        )
        orders_failed = await session.scalar(select(func.count(Order.id)).where(Order.status == OrderStatus.failed))
    return Stats(
        int(users_total or 0),
        int(users_today or 0),
        int(sales_total or 0),
        int(sales_today or 0),
        int(orders_today or 0),
        int(panels_active or 0),
        int(topups_pending or 0),
        int(orders_failed or 0),
    )

