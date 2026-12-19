from datetime import timedelta

import pytest
from sqlalchemy import func, select

from bot.db.models import LedgerEntry, Order, OrderStatus, Panel, PanelStatus, PlanKind, User
from bot.services import orders, plans
from bot.services.plans import PlanDraft, PlanError
from bot.services.provisioning import Provisioner, order_note
from bot.utils import GIB, utcnow
from tests.conftest import make_user
from tests.fakes import FakeAdmin, lost_response

TTL = timedelta(hours=24)


async def buy(sm, provisioner, plan_or_draft, *, user_id=1001, gb=None, panel_id=None, process=True):
    plan = plan_or_draft
    if isinstance(plan_or_draft, PlanDraft):
        plan = await plans.create_plan(sm, plan_or_draft)
    order = await orders.create_draft(sm, user_id=user_id, plan_id=plan.id, gb=gb, panel_id=panel_id)
    paid = await orders.pay_from_wallet(sm, order_id=order.id, user_id=user_id, draft_ttl=TTL)
    assert paid.outcome == orders.PayOutcome.paid, paid
    if not process:
        return order, None
    return order, await provisioner.process(order.id)


async def reload(sm, model, pk):
    async with sm() as session:
        return await session.get(model, pk)


async def make_due(sm, order_id):
    async with sm.begin() as session:
        (await session.get(Order, order_id)).next_attempt_at = utcnow() - timedelta(seconds=1)


@pytest.mark.parametrize(
    ("draft", "data_limit", "max_users", "days"),
    [
        (PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000), 100 * GIB, None, None),
        (PlanDraft(PlanKind.volume_time, "B", data_gb=50, duration_days=30, price=200_000), 50 * GIB, None, 30),
        (PlanDraft(PlanKind.volume_users, "C", data_gb=200, max_users=40, price=600_000), 200 * GIB, 40, None),
        (PlanDraft(PlanKind.users_time, "D", duration_days=60, max_users=25, price=900_000), None, 25, 60),
    ],
)
async def test_each_kind_sets_exact_limits(sm, provisioner, panel_api, notifier, draft, data_limit, max_users, days):
    """Acceptance test 6."""
    await make_user(sm, balance=10_000_000)
    order, result = await buy(sm, provisioner, draft)
    assert result.status == "delivered"
    admin = panel_api.by_username(order.panel_username)
    assert (admin.data_limit, admin.max_users, admin.role_id, admin.note) == (
        data_limit,
        max_users,
        7,
        order_note(order.id),
    )
    panel = result.panel
    assert panel.panel_admin_id == admin.id and panel.data_limit_bytes == data_limit
    if days:
        assert abs(panel.expires_at - (utcnow() + timedelta(days=days))) < timedelta(minutes=1)
    else:
        assert panel.expires_at is None
    assert notifier.delivered == [(order.id, panel.id, admin.password)]
    assert (await reload(sm, Order, order.id)).status == OrderStatus.delivered


async def test_telegram_id_only_on_first_panel(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    first, r1 = await buy(sm, provisioner, plan)
    second, r2 = await buy(sm, provisioner, plan)
    assert panel_api.by_username(first.panel_username).telegram_id == 1001
    assert panel_api.by_username(second.panel_username).telegram_id is None
    assert r1.panel.telegram_linked and not r2.panel.telegram_linked


async def test_telegram_conflict_from_elsewhere_falls_back(sm, provisioner, panel_api):
    panel_api.admins[1] = FakeAdmin(1, "manual", "x", 7, None, None, 1001, None)
    await make_user(sm, balance=10_000_000)
    order, result = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    assert result.status == "delivered"
    assert panel_api.by_username(order.panel_username).telegram_id is None
    assert panel_api.calls.count("create") == 2


async def test_lost_create_response_is_adopted_not_duplicated(sm, provisioner, panel_api, notifier):
    await make_user(sm, balance=10_000_000)
    panel_api.fail_after.append(lost_response())
    order, result = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    assert result.status == "failed"
    assert len(panel_api.admins) == 1  # it was created, but we did not hear back

    await make_due(sm, order.id)
    result = await provisioner.process(order.id)
    assert result.status == "delivered"
    assert len(panel_api.admins) == 1
    admin = panel_api.by_username(order.panel_username)
    assert notifier.delivered[-1][2] == admin.password  # the password we show is the one that works


async def test_foreign_username_gets_a_new_username(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    order, _ = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000), process=False)
    panel_api.admins[1] = FakeAdmin(1, order.panel_username, "x", 7, None, None, None, "someone else")
    result = await provisioner.process(order.id)
    assert result.status == "failed"
    renamed = await reload(sm, Order, order.id)
    assert renamed.panel_username != order.panel_username

    await make_due(sm, order.id)
    result = await provisioner.process(order.id)
    assert result.status == "delivered"
    assert panel_api.admins[1].note == "someone else"  # untouched


async def test_renewal_rules(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    _, first = await buy(sm, provisioner, PlanDraft(PlanKind.volume_time, "B", data_gb=50, duration_days=30, price=1))
    panel = first.panel
    admin = panel_api.admins[panel.panel_admin_id]
    admin.used_traffic = 40 * GIB
    renew_plan = await plans.create_plan(
        sm, PlanDraft(PlanKind.volume_time, "B+", data_gb=20, duration_days=10, price=1)
    )
    _, renewed = await buy(sm, provisioner, renew_plan, panel_id=panel.id)
    assert renewed.status == "delivered"
    assert admin.data_limit == 70 * GIB  # 50 + 20, usage kept
    expected = panel.expires_at + timedelta(days=10)  # not yet expired: extend from the end date
    assert abs(renewed.panel.expires_at - expected) < timedelta(seconds=5)


async def test_renewal_max_users_never_drops(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    _, first = await buy(sm, provisioner, PlanDraft(PlanKind.users_time, "D", duration_days=30, max_users=50, price=1))
    small = await plans.create_plan(sm, PlanDraft(PlanKind.users_time, "D-", duration_days=30, max_users=10, price=1))
    _, renewed = await buy(sm, provisioner, small, panel_id=first.panel.id)
    assert panel_api.admins[first.panel.panel_admin_id].max_users == 50
    assert panel_api.admins[first.panel.panel_admin_id].data_limit is None


async def test_lost_renew_response_does_not_add_twice(sm, provisioner, panel_api):
    """Acceptance test 7."""
    await make_user(sm, balance=10_000_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=1))
    _, first = await buy(sm, provisioner, plan)
    admin = panel_api.admins[first.panel.panel_admin_id]
    panel_api.fail_after.append(lost_response())  # the renewal PUT is applied, its response lost
    order, result = await buy(sm, provisioner, plan, panel_id=first.panel.id)
    assert result.status == "failed"
    assert admin.data_limit == 200 * GIB

    await make_due(sm, order.id)
    result = await provisioner.process(order.id)
    assert result.status == "delivered"
    assert admin.data_limit == 200 * GIB  # not 300


async def test_retries_backoff_alert_and_refund(sm, provisioner, panel_api, notifier):
    """Acceptance test 9 plus the retry path."""
    await make_user(sm, balance=250_000)
    panel_api.fail_before.extend([lost_response()] * 3)
    order, result = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    assert result.status == "failed"
    assert await provisioner.run_retries() == 0  # not due yet

    for _ in range(2):
        await make_due(sm, order.id)
        await provisioner.run_retries()
    failed = await reload(sm, Order, order.id)
    assert (failed.status, failed.attempts) == (OrderStatus.failed, 3)
    assert notifier.stalled == [order.id]

    await make_due(sm, order.id)
    assert await provisioner.run_retries() == 0  # gave up after max attempts

    outcome, refunded = await orders.refund_failed(sm, order_id=order.id, admin_id=9)
    assert outcome == orders.RefundOutcome.refunded
    again, _ = await orders.refund_failed(sm, order_id=order.id, admin_id=9)
    assert again == orders.RefundOutcome.not_refundable
    assert (await reload(sm, User, 1001)).balance == 250_000
    result = await provisioner.process(order.id, force=True)
    assert result.status == "skipped"  # a refunded order is never provisioned
    async with sm() as session:
        assert await session.scalar(select(func.count(LedgerEntry.id)).where(LedgerEntry.kind == "refund")) == 1


async def test_cleanup_after_refund_removes_leftover_admin(sm, provisioner, panel_api):
    await make_user(sm, balance=250_000)
    panel_api.fail_after.append(lost_response())
    order, result = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    assert result.status == "failed" and len(panel_api.admins) == 1
    _, refunded = await orders.refund_failed(sm, order_id=order.id, admin_id=9)
    assert await provisioner.cleanup_refunded(refunded)
    assert panel_api.admins == {}


async def test_manual_retry_ignores_attempt_limit(sm, provisioner, panel_api):
    await make_user(sm, balance=250_000)
    panel_api.fail_before.extend([lost_response()] * 3)
    order, _ = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=250_000))
    for _ in range(2):
        await make_due(sm, order.id)
        await provisioner.process(order.id)
    result = await provisioner.process(order.id, force=True)
    assert result.status == "delivered"


async def test_expiry_disables_and_renewal_reactivates(sm, provisioner, panel_api, notifier):
    """Acceptance test 8."""
    await make_user(sm, balance=10_000_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume_time, "B", data_gb=50, duration_days=30, price=1))
    _, first = await buy(sm, provisioner, plan)
    panel_id = first.panel.id
    async with sm.begin() as session:
        (await session.get(Panel, panel_id)).expires_at = utcnow() - timedelta(minutes=1)

    expired, _ = await provisioner.run_expiry()
    assert expired == 1
    admin = panel_api.admins[first.panel.panel_admin_id]
    assert admin.status == "disabled"
    assert (await reload(sm, Panel, panel_id)).status == PanelStatus.expired
    assert notifier.expired == [panel_id]
    assert (await provisioner.run_expiry())[0] == 0  # not disabled twice

    _, renewed = await buy(sm, provisioner, plan, panel_id=panel_id)
    assert renewed.status == "delivered"
    assert admin.status == "active"
    panel = await reload(sm, Panel, panel_id)
    assert panel.status == PanelStatus.active
    # Expired panels renew from now, not from the old end date.
    assert abs(panel.expires_at - (utcnow() + timedelta(days=30))) < timedelta(minutes=1)


async def test_expiry_retries_when_panel_unreachable(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    _, first = await buy(sm, provisioner, PlanDraft(PlanKind.users_time, "D", duration_days=1, max_users=5, price=1))
    async with sm.begin() as session:
        (await session.get(Panel, first.panel.id)).expires_at = utcnow() - timedelta(minutes=1)
    panel_api.fail_before.append(lost_response())
    assert (await provisioner.run_expiry())[0] == 0
    assert (await reload(sm, Panel, first.panel.id)).status == PanelStatus.active
    assert (await provisioner.run_expiry())[0] == 1


async def test_expiry_reminders_once_per_level(sm, provisioner, notifier):
    await make_user(sm, balance=10_000_000)
    _, first = await buy(sm, provisioner, PlanDraft(PlanKind.volume_time, "B", data_gb=50, duration_days=30, price=1))
    panel_id = first.panel.id
    async with sm.begin() as session:
        (await session.get(Panel, panel_id)).expires_at = utcnow() + timedelta(days=2)
    await provisioner.run_expiry()
    await provisioner.run_expiry()
    assert notifier.reminders == [(panel_id, 1)]
    async with sm.begin() as session:
        (await session.get(Panel, panel_id)).expires_at = utcnow() + timedelta(hours=10)
    await provisioner.run_expiry()
    assert notifier.reminders == [(panel_id, 1), (panel_id, 2)]


async def test_blocked_panel_cannot_be_renewed(sm, provisioner, panel_api):
    await make_user(sm, balance=10_000_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=1))
    _, first = await buy(sm, provisioner, plan)
    await provisioner.set_blocked(first.panel.id, True)
    assert panel_api.admins[first.panel.panel_admin_id].status == "disabled"
    with pytest.raises(PlanError):
        await orders.create_draft(sm, user_id=1001, plan_id=plan.id, panel_id=first.panel.id)
    await provisioner.set_blocked(first.panel.id, False)
    assert panel_api.admins[first.panel.panel_admin_id].status == "active"


async def test_renewal_needs_same_kind(sm, provisioner):
    await make_user(sm, balance=10_000_000)
    _, first = await buy(sm, provisioner, PlanDraft(PlanKind.volume, "A", data_gb=100, price=1))
    other = await plans.create_plan(sm, PlanDraft(PlanKind.users_time, "D", duration_days=30, max_users=5, price=1))
    with pytest.raises(PlanError):
        await orders.create_draft(sm, user_id=1001, plan_id=other.id, panel_id=first.panel.id)


async def test_other_users_panel_cannot_be_renewed(sm, provisioner):
    await make_user(sm, 1001, balance=10_000_000)
    await make_user(sm, 2002, balance=10_000_000)
    plan = await plans.create_plan(sm, PlanDraft(PlanKind.volume, "A", data_gb=100, price=1))
    _, first = await buy(sm, provisioner, plan)
    with pytest.raises(PlanError):
        await orders.create_draft(sm, user_id=2002, plan_id=plan.id, panel_id=first.panel.id)


async def test_concurrent_process_calls_deliver_once(sm, panel_api, notifier):
    import asyncio

    await make_user(sm, balance=10_000_000)
    one = Provisioner(sm, panel_api, notifier, role_id=7)
    two = Provisioner(sm, panel_api, notifier, role_id=7)
    order, _ = await buy(sm, one, PlanDraft(PlanKind.volume, "A", data_gb=100, price=1), process=False)
    results = await asyncio.gather(one.process(order.id), two.process(order.id))
    assert sorted(r.status for r in results) == ["delivered", "skipped"]
    assert len(panel_api.admins) == 1
    assert len(notifier.delivered) == 1
