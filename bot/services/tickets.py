"""Support tickets."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from bot.db import SessionMaker
from bot.db.models import Ticket, TicketMessage, TicketStatus
from bot.utils import utcnow

CATEGORIES = {
    "tech": "مشکل فنی",
    "finance": "مالی و پرداخت",
    "sales": "خرید و تمدید",
    "account": "حساب کاربری",
    "other": "سایر موارد",
}
SUBJECT_MAX = 80
TEXT_MAX = 2000
MAX_OPEN_PER_USER = 5


class TicketError(ValueError):
    """Shown to the user in Persian."""


async def create(sm: SessionMaker, *, user_id: int, category: str, subject: str, text: str) -> Ticket:
    if category not in CATEGORIES:
        raise TicketError("دسته نامعتبر است.")
    async with sm.begin() as session:
        open_count = await session.scalar(
            select(func.count(Ticket.id)).where(Ticket.user_id == user_id, Ticket.status != TicketStatus.closed)
        )
        if (open_count or 0) >= MAX_OPEN_PER_USER:
            raise TicketError("چند تیکت باز دارید. لطفاً پیش از ثبت تیکت جدید، یکی از آن‌ها را ببندید.")
        ticket = Ticket(user_id=user_id, category=category, subject=subject[:SUBJECT_MAX], status=TicketStatus.open)
        session.add(ticket)
        await session.flush()
        session.add(TicketMessage(ticket_id=ticket.id, from_admin=False, text=text[:TEXT_MAX]))
    return ticket


async def add_message(
    sm: SessionMaker, *, ticket_id: int, text: str, user_id: int | None = None, admin_id: int | None = None
) -> Ticket:
    """A user (user_id) or an admin (admin_id) writes on a ticket that is not closed."""
    async with sm.begin() as session:
        ticket = await session.scalar(select(Ticket).where(Ticket.id == ticket_id).with_for_update())
        if ticket is None or (user_id is not None and ticket.user_id != user_id):
            raise TicketError("تیکت پیدا نشد.")
        if ticket.status == TicketStatus.closed:
            raise TicketError("این تیکت بسته شده است.")
        session.add(
            TicketMessage(ticket_id=ticket.id, from_admin=admin_id is not None, admin_id=admin_id, text=text[:TEXT_MAX])
        )
        ticket.status = TicketStatus.answered if admin_id is not None else TicketStatus.open
        ticket.updated_at = utcnow()
    return ticket


async def close(sm: SessionMaker, *, ticket_id: int, user_id: int | None = None) -> Ticket | None:
    async with sm.begin() as session:
        ticket = await session.scalar(select(Ticket).where(Ticket.id == ticket_id).with_for_update())
        if ticket is None or (user_id is not None and ticket.user_id != user_id):
            return None
        ticket.status = TicketStatus.closed
        return ticket


async def get_with_messages(sm: SessionMaker, ticket_id: int, *, user_id: int | None = None) -> Ticket | None:
    async with sm() as session:
        ticket = await session.scalar(
            select(Ticket).where(Ticket.id == ticket_id).options(selectinload(Ticket.messages))
        )
        if ticket is None or (user_id is not None and ticket.user_id != user_id):
            return None
        return ticket


async def user_tickets(sm: SessionMaker, user_id: int, limit: int = 10) -> list[Ticket]:
    async with sm() as session:
        rows = await session.scalars(
            select(Ticket).where(Ticket.user_id == user_id).order_by(Ticket.id.desc()).limit(limit)
        )
        return list(rows)


async def open_tickets(sm: SessionMaker, limit: int = 20) -> list[Ticket]:
    async with sm() as session:
        rows = await session.scalars(
            select(Ticket).where(Ticket.status == TicketStatus.open).order_by(Ticket.updated_at).limit(limit)
        )
        return list(rows)
