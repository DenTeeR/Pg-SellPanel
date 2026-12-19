import asyncio
from datetime import timedelta

import pytest

from bot.db.models import TicketStatus, TopUp, TopUpStatus, User
from bot.services import tickets, topups
from bot.services.settings import SettingsService
from tests.conftest import make_user

TTL = timedelta(hours=24)


async def new_topup(sm, amount=500_000, **kwargs):
    return await topups.create(sm, user_id=1001, amount=amount, min_amount=250_000, max_amount=50_000_000, **kwargs)


async def test_topup_limits(sm):
    await make_user(sm)
    with pytest.raises(topups.TopUpError):
        await new_topup(sm, amount=100_000)
    with pytest.raises(topups.TopUpError):
        await new_topup(sm, amount=60_000_000)
    # "Pay the difference" is exempt from the minimum so no balance is left stranded.
    from bot.db.models import Order

    async with sm.begin() as session:
        order = Order(user_id=1001, type="new", kind="volume", title="t", price=10, status="draft")
        session.add(order)
    topup = await new_topup(sm, amount=30_000, order_id=order.id)
    assert topup.amount == 30_000


async def test_new_topup_replaces_one_waiting_for_receipt(sm):
    await make_user(sm)
    first = await new_topup(sm)
    second = await new_topup(sm)
    assert (await topups.get(sm, first.id)).status == TopUpStatus.cancelled
    assert (await topups.get(sm, second.id)).status == TopUpStatus.awaiting_receipt


async def test_receipt_approve_credits_once_even_with_two_admins(sm):
    await make_user(sm)
    topup = await new_topup(sm)
    await topups.attach_receipt(sm, topup_id=topup.id, user_id=1001, file_id="f", file_unique_id="u1", ttl=TTL)
    results = await asyncio.gather(
        topups.approve(sm, topup_id=topup.id, admin_id=1),
        topups.approve(sm, topup_id=topup.id, admin_id=2),
    )
    outcomes = sorted(r.outcome for r in results)
    assert outcomes == [topups.ReviewOutcome.already_reviewed, topups.ReviewOutcome.done]
    async with sm() as session:
        assert (await session.get(User, 1001)).balance == 500_000
    rejected = await topups.reject(sm, topup_id=topup.id, admin_id=1, reason="x")
    assert rejected.outcome == topups.ReviewOutcome.already_reviewed


async def test_duplicate_receipt_image_is_flagged(sm):
    await make_user(sm)
    first = await new_topup(sm)
    await topups.attach_receipt(sm, topup_id=first.id, user_id=1001, file_id="f", file_unique_id="same", ttl=TTL)
    second = await new_topup(sm)
    result = await topups.attach_receipt(
        sm, topup_id=second.id, user_id=1001, file_id="f", file_unique_id="same", ttl=TTL
    )
    assert result.duplicate_of == [first.id]


async def test_receipt_needs_open_request_and_owner(sm):
    await make_user(sm, 1001)
    await make_user(sm, 2002)
    topup = await new_topup(sm)
    with pytest.raises(topups.TopUpError):
        await topups.attach_receipt(sm, topup_id=topup.id, user_id=2002, file_id="f", file_unique_id="u", ttl=TTL)
    await topups.cancel(sm, topup_id=topup.id, user_id=1001)
    with pytest.raises(topups.TopUpError):
        await topups.attach_receipt(sm, topup_id=topup.id, user_id=1001, file_id="f", file_unique_id="u", ttl=TTL)


async def test_stale_topups_expire(sm):
    await make_user(sm)
    topup = await new_topup(sm)
    async with sm.begin() as session:
        (await session.get(TopUp, topup.id)).created_at = topup.created_at - timedelta(days=2)
    assert await topups.expire_stale(sm, TTL) == 1


async def test_ticket_flow(sm):
    await make_user(sm)
    ticket = await tickets.create(sm, user_id=1001, category="tech", subject="وصل نمی‌شود", text="جزئیات")
    await tickets.add_message(sm, ticket_id=ticket.id, text="پاسخ", admin_id=9)
    assert (await tickets.get_with_messages(sm, ticket.id)).status == TicketStatus.answered
    await tickets.add_message(sm, ticket_id=ticket.id, text="ممنون", user_id=1001)
    full = await tickets.get_with_messages(sm, ticket.id, user_id=1001)
    assert [m.from_admin for m in full.messages] == [False, True, False]
    assert full.status == TicketStatus.open
    assert await tickets.get_with_messages(sm, ticket.id, user_id=2002) is None
    await tickets.close(sm, ticket_id=ticket.id, user_id=1001)
    with pytest.raises(tickets.TicketError):
        await tickets.add_message(sm, ticket_id=ticket.id, text="x", user_id=1001)


async def test_settings_parse_and_store(sm):
    service = SettingsService(sm)
    assert await service.get("topup_min") == 250_000
    assert await service.set_raw("card_number", "۶۰۳۷-۹۹۷۷-۱۲۳۴-۵۶۷۸") == "6037997712345678"
    assert await service.set_raw("required_channels", "@one https://t.me/two") == ["@one", "@two"]
    assert await service.set_raw("required_channels", "-") == []
    assert await service.set_raw("topup_presets", "۲۵۰۰۰۰ 500,000") == [250_000, 500_000]
    with pytest.raises(ValueError):
        await service.set_raw("card_number", "1234")
    assert await SettingsService(sm).get("card_number") == "6037997712345678"
