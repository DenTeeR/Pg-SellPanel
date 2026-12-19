import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from bot.db.models import LedgerEntry, Order, OrderStatus, PlanKind, User
from bot.services import ledger, orders, plans
from bot.services.plans import PlanDraft, PlanError
from tests.conftest import make_user

TTL = timedelta(hours=24)


async def balance_of(sm, user_id: int) -> int:
    async with sm() as session:
        return (await session.get(User, user_id)).balance


async def ledger_count(sm, **filters) -> int:
    async with sm() as session:
        stmt = select(func.count(LedgerEntry.id))
        for key, value in filters.items():
            stmt = stmt.where(getattr(LedgerEntry, key) == value)
        return await session.scalar(stmt)


async def test_ledger_key_applies_once(sm):
    await make_user(sm)
    async with sm.begin() as session:
        first = await ledger.apply(session, user_id=1001, amount=5000, kind="topup", key="topup:1")
    async with sm.begin() as session:
        second = await ledger.apply(session, user_id=1001, amount=5000, kind="topup", key="topup:1")
    assert first.created and not second.created
    assert await balance_of(sm, 1001) == 5000
    assert await ledger_count(sm) == 1


async def test_ledger_never_goes_negative(sm):
    await make_user(sm, balance=100)
    with pytest.raises(ledger.InsufficientBalance) as info:
        async with sm.begin() as session:
            await ledger.apply(session, user_id=1001, amount=-150, kind="purchase", key="order:1")
    assert info.value.shortfall == 50
    assert await balance_of(sm, 1001) == 100


async def test_ledger_rejects_reused_key_with_other_amount(sm):
    await make_user(sm)
    async with sm.begin() as session:
        await ledger.apply(session, user_id=1001, amount=10, kind="topup", key="k")
    with pytest.raises(ValueError):
        async with sm.begin() as session:
            await ledger.apply(session, user_id=1001, amount=20, kind="topup", key="k")


@pytest.mark.parametrize(
    "draft",
    [
        PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000),
        PlanDraft(PlanKind.volume_time, "B", data_gb=100, duration_days=30, price=300_000),
        PlanDraft(PlanKind.volume_users, "C", data_gb=100, max_users=50, price=350_000),
        PlanDraft(PlanKind.users_time, "D", duration_days=30, max_users=50, price=400_000),
        PlanDraft(PlanKind.volume, "custom", price=0, price_per_gb=2500, min_gb=100, max_gb=5000),
    ],
)
def test_valid_plans(draft):
    plans.validate(draft)


@pytest.mark.parametrize(
    "draft",
    [
        PlanDraft(PlanKind.volume, "no volume", price=1000),
        PlanDraft(PlanKind.volume, "has days", data_gb=10, duration_days=30, price=1000),
        PlanDraft(PlanKind.volume_time, "no days", data_gb=10, price=1000),
        PlanDraft(PlanKind.volume_users, "no users", data_gb=10, price=1000),
        PlanDraft(PlanKind.users_time, "has volume", data_gb=10, duration_days=30, max_users=5, price=1000),
        PlanDraft(PlanKind.users_time, "custom", duration_days=30, max_users=5, price_per_gb=10, min_gb=1, max_gb=2),
        PlanDraft(PlanKind.volume, "free", data_gb=10, price=0),
        PlanDraft(PlanKind.volume, "bad range", price_per_gb=2500, min_gb=100, max_gb=50),
    ],
)
def test_invalid_plans(draft):
    with pytest.raises(PlanError):
        plans.validate(draft)


async def custom_plan(sm):
    return await plans.create_plan(
        sm, PlanDraft(PlanKind.volume, "حجمی دلخواه", price=0, price_per_gb=2500, min_gb=100, max_gb=5000)
    )


async def test_custom_volume_bounds_and_price(sm):
    """Acceptance test 3: 99 GB is rejected; 100 GB makes a 250,000 Toman invoice."""
    await make_user(sm)
    plan = await custom_plan(sm)
    with pytest.raises(PlanError):
        await orders.create_draft(sm, user_id=1001, plan_id=plan.id, gb=99)
    order = await orders.create_draft(sm, user_id=1001, plan_id=plan.id, gb=100)
    assert (order.data_gb, order.price, order.status) == (100, 250_000, OrderStatus.draft)
    assert order.panel_username.startswith("rs") and len(order.panel_username) <= 34


async def test_price_is_fixed_at_invoice_time(sm):
    await make_user(sm, balance=300_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    order = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    await plans.set_price(sm, plan.id, price=280_000)
    result = await orders.pay_from_wallet(sm, order_id=order.id, user_id=1001, draft_ttl=TTL)
    assert result.outcome == orders.PayOutcome.paid
    assert await balance_of(sm, 1001) == 50_000


async def test_pay_twice_charges_once(sm):
    """Acceptance test 4: a second confirm only reports the current state."""
    await make_user(sm, balance=600_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    order = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    first = await orders.pay_from_wallet(sm, order_id=order.id, user_id=1001, draft_ttl=TTL)
    second = await orders.pay_from_wallet(sm, order_id=order.id, user_id=1001, draft_ttl=TTL)
    assert first.outcome == orders.PayOutcome.paid
    assert second.outcome == orders.PayOutcome.not_draft
    assert await balance_of(sm, 1001) == 350_000
    assert await ledger_count(sm, kind="purchase") == 1


async def test_insufficient_balance_reports_shortfall(sm):
    await make_user(sm, balance=100_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    order = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    result = await orders.pay_from_wallet(sm, order_id=order.id, user_id=1001, draft_ttl=TTL)
    assert result.outcome == orders.PayOutcome.insufficient
    assert result.shortfall == 150_000
    assert (await orders.get_order(sm, order.id)).status == OrderStatus.draft


async def test_concurrent_purchases_cannot_overdraw(sm):
    """Acceptance test 5: balance for one purchase, two confirms at once."""
    await make_user(sm, balance=250_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    first = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    second = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    results = await asyncio.gather(
        orders.pay_from_wallet(sm, order_id=first.id, user_id=1001, draft_ttl=TTL),
        orders.pay_from_wallet(sm, order_id=second.id, user_id=1001, draft_ttl=TTL),
    )
    outcomes = sorted(result.outcome for result in results)
    assert outcomes == [orders.PayOutcome.insufficient, orders.PayOutcome.paid]
    assert await balance_of(sm, 1001) == 0


async def test_other_users_order_is_not_payable(sm):
    await make_user(sm, 1001, balance=500_000)
    await make_user(sm, 2002, balance=500_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    order = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    result = await orders.pay_from_wallet(sm, order_id=order.id, user_id=2002, draft_ttl=TTL)
    assert result.outcome == orders.PayOutcome.not_found


async def test_expired_draft_and_inactive_plan(sm):
    await make_user(sm, balance=500_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    old = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    async with sm.begin() as session:
        (await session.get(Order, old.id)).created_at = old.created_at - timedelta(days=2)
    result = await orders.pay_from_wallet(sm, order_id=old.id, user_id=1001, draft_ttl=TTL)
    assert result.outcome == orders.PayOutcome.expired

    fresh = await orders.create_draft(sm, user_id=1001, plan_id=plan.id)
    await plans.set_active(sm, plan.id, False)
    result = await orders.pay_from_wallet(sm, order_id=fresh.id, user_id=1001, draft_ttl=TTL)
    assert result.outcome == orders.PayOutcome.plan_inactive
    assert await balance_of(sm, 1001) == 500_000

