"""Orders: invoice (draft), payment from the wallet, cancellation and refunds."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from sqlalchemy import select, update

from bot.db import SessionMaker
from bot.db.models import Order, OrderStatus, OrderType, Panel, PanelStatus, Plan, PlanKind
from bot.services import ledger
from bot.services.plans import PlanError, quote
from bot.utils import utcnow


def new_panel_username(prefix: str) -> str:
    # PasarGuard usernames are up to 34 characters; 10 random hex characters make collisions negligible.
    return f"{prefix}{secrets.token_hex(5)}"


async def create_draft(
    sm: SessionMaker,
    *,
    user_id: int,
    plan_id: int,
    gb: int | None = None,
    panel_id: int | None = None,
    username_prefix: str = "rs",
) -> Order:
    """Make an invoice for a new panel, or for renewing `panel_id`. The price is fixed in the order."""
    async with sm.begin() as session:
        plan = await session.get(Plan, plan_id)
        if plan is None or not plan.is_active:
            raise PlanError("این تعرفه دیگر فعال نیست.")
        data_gb, price = quote(plan, gb)
        order = Order(
            user_id=user_id,
            plan_id=plan.id,
            kind=plan.kind,
            title=plan.title,
            data_gb=data_gb,
            duration_days=plan.duration_days,
            max_users=plan.max_users,
            price=price,
            status=OrderStatus.draft,
        )
        if panel_id is None:
            order.type = OrderType.new
            order.panel_username = new_panel_username(username_prefix)
        else:
            panel = await session.get(Panel, panel_id)
            if panel is None or panel.user_id != user_id:
                raise PlanError("پنل پیدا نشد.")
            if panel.status == PanelStatus.blocked:
                raise PlanError("این پنل مسدود است و تمدید نمی‌شود. با پشتیبانی تماس بگیرید.")
            if panel.kind != plan.kind:
                raise PlanError("تمدید فقط با تعرفه‌ای از همان نوع پنل ممکن است.")
            order.type = OrderType.renew
            order.panel_id = panel.id
        session.add(order)
    return order


class PayOutcome(StrEnum):
    paid = "paid"
    insufficient = "insufficient"
    not_draft = "not_draft"  # already paid, cancelled, ... (double tap or stale button)
    expired = "expired"
    plan_inactive = "plan_inactive"
    not_found = "not_found"


@dataclass(slots=True)
class PayResult:
    outcome: PayOutcome
    order: Order | None = None
    balance: int | None = None
    shortfall: int | None = None


async def pay_from_wallet(sm: SessionMaker, *, order_id: int, user_id: int, draft_ttl: timedelta) -> PayResult:
    """Take the price from the wallet and mark the order paid, in one transaction."""
    async with sm.begin() as session:
        order = await session.scalar(
            select(Order).where(Order.id == order_id, Order.user_id == user_id).with_for_update()
        )
        if order is None:
            return PayResult(PayOutcome.not_found)
        if order.status != OrderStatus.draft:
            return PayResult(PayOutcome.not_draft, order)
        if order.created_at < utcnow() - draft_ttl:
            order.status = OrderStatus.expired
            return PayResult(PayOutcome.expired, order)
        if order.plan_id is not None:
            plan = await session.get(Plan, order.plan_id)
            if plan is None or not plan.is_active:
                order.status = OrderStatus.cancelled
                return PayResult(PayOutcome.plan_inactive, order)
        try:
            result = await ledger.apply(
                session,
                user_id=user_id,
                amount=-order.price,
                kind="purchase",
                key=f"order:{order.id}",
                order_id=order.id,
            )
        except ledger.InsufficientBalance as exc:
            return PayResult(PayOutcome.insufficient, order, balance=exc.balance, shortfall=exc.shortfall)
        now = utcnow()
        order.status = OrderStatus.paid
        order.paid_at = now
        order.next_attempt_at = now
        return PayResult(PayOutcome.paid, order, balance=result.balance)


async def cancel_draft(sm: SessionMaker, *, order_id: int, user_id: int) -> bool:
    async with sm.begin() as session:
        result = await session.execute(
            update(Order)
            .where(Order.id == order_id, Order.user_id == user_id, Order.status == OrderStatus.draft)
            .values(status=OrderStatus.cancelled)
        )
        return result.rowcount == 1


async def get_order(sm: SessionMaker, order_id: int, *, user_id: int | None = None) -> Order | None:
    async with sm() as session:
        order = await session.get(Order, order_id)
        if order is None or (user_id is not None and order.user_id != user_id):
            return None
        return order


async def user_orders(sm: SessionMaker, user_id: int, limit: int = 10) -> list[Order]:
    async with sm() as session:
        rows = await session.scalars(
            select(Order)
            .where(Order.user_id == user_id, Order.status.notin_([OrderStatus.draft, OrderStatus.cancelled]))
            .order_by(Order.id.desc())
            .limit(limit)
        )
        return list(rows)


async def failed_orders(sm: SessionMaker, limit: int = 20) -> list[Order]:
    async with sm() as session:
        rows = await session.scalars(
            select(Order).where(Order.status == OrderStatus.failed).order_by(Order.id).limit(limit)
        )
        return list(rows)


class RefundOutcome(StrEnum):
    refunded = "refunded"
    not_refundable = "not_refundable"
    not_found = "not_found"


async def refund_failed(sm: SessionMaker, *, order_id: int, admin_id: int) -> tuple[RefundOutcome, Order | None]:
    """Return a failed order's price to the wallet. Only failed orders can be refunded, once."""
    async with sm.begin() as session:
        order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if order is None:
            return RefundOutcome.not_found, None
        if order.status != OrderStatus.failed:
            return RefundOutcome.not_refundable, order
        await ledger.apply(
            session,
            user_id=order.user_id,
            amount=order.price,
            kind="refund",
            key=f"refund:{order.id}",
            order_id=order.id,
            created_by=admin_id,
        )
        order.status = OrderStatus.refunded
        order.refunded_by = admin_id
        return RefundOutcome.refunded, order


async def expire_old_drafts(sm: SessionMaker, draft_ttl: timedelta) -> int:
    async with sm.begin() as session:
        result = await session.execute(
            update(Order)
            .where(Order.status == OrderStatus.draft, Order.created_at < utcnow() - draft_ttl)
            .values(status=OrderStatus.expired)
        )
        return result.rowcount or 0


def kind_of(order: Order) -> PlanKind:
    return PlanKind(order.kind)
