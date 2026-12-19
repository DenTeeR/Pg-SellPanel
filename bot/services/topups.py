"""Card-to-card wallet top-ups with manual receipt review."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from sqlalchemy import func, select, update

from bot.db import SessionMaker
from bot.db.models import TopUp, TopUpStatus
from bot.services import ledger
from bot.utils import fa_int, utcnow

MAX_PENDING_PER_USER = 3


class TopUpError(ValueError):
    """Shown to the user in Persian."""


async def create(
    sm: SessionMaker, *, user_id: int, amount: int, min_amount: int, max_amount: int, order_id: int | None = None
) -> TopUp:
    """Start a top-up. A "pay the difference" top-up (with order_id) is exempt from the minimum."""
    if amount <= 0 or amount > max_amount or (order_id is None and amount < min_amount):
        raise TopUpError(f"مبلغ باید بین {fa_int(min_amount)} و {fa_int(max_amount)} تومان باشد.")
    async with sm.begin() as session:
        pending = await session.scalar(
            select(func.count(TopUp.id)).where(
                TopUp.user_id == user_id, TopUp.status == TopUpStatus.pending_review
            )
        )
        if (pending or 0) >= MAX_PENDING_PER_USER:
            raise TopUpError("چند رسید شما در انتظار بررسی است. لطفاً تا بررسی آن‌ها صبر کنید.")
        # Only one top-up waits for a receipt at a time; starting a new one replaces the old.
        await session.execute(
            update(TopUp)
            .where(TopUp.user_id == user_id, TopUp.status == TopUpStatus.awaiting_receipt)
            .values(status=TopUpStatus.cancelled)
        )
        topup = TopUp(user_id=user_id, amount=amount, order_id=order_id, status=TopUpStatus.awaiting_receipt)
        session.add(topup)
    return topup


@dataclass(slots=True)
class ReceiptResult:
    topup: TopUp
    duplicate_of: list[int]  # other top-ups that used the same image


async def attach_receipt(
    sm: SessionMaker, *, topup_id: int, user_id: int, file_id: str, file_unique_id: str, ttl: timedelta
) -> ReceiptResult:
    async with sm.begin() as session:
        topup = await session.scalar(
            select(TopUp).where(TopUp.id == topup_id, TopUp.user_id == user_id).with_for_update()
        )
        if topup is None or topup.status != TopUpStatus.awaiting_receipt:
            raise TopUpError("این درخواست شارژ دیگر باز نیست. از کیف پول یک درخواست جدید بسازید.")
        if topup.created_at < utcnow() - ttl:
            topup.status = TopUpStatus.expired
            raise TopUpError("مهلت ارسال رسید برای این درخواست تمام شده است. یک درخواست جدید بسازید.")
        duplicates = list(
            await session.scalars(
                select(TopUp.id).where(TopUp.receipt_file_unique_id == file_unique_id, TopUp.id != topup.id)
            )
        )
        topup.receipt_file_id = file_id
        topup.receipt_file_unique_id = file_unique_id
        topup.status = TopUpStatus.pending_review
        topup.submitted_at = utcnow()
        return ReceiptResult(topup, duplicates)


class ReviewOutcome(StrEnum):
    done = "done"
    already_reviewed = "already_reviewed"
    not_found = "not_found"


@dataclass(slots=True)
class ReviewResult:
    outcome: ReviewOutcome
    topup: TopUp | None = None
    balance: int | None = None


async def approve(sm: SessionMaker, *, topup_id: int, admin_id: int) -> ReviewResult:
    async with sm.begin() as session:
        topup = await session.scalar(select(TopUp).where(TopUp.id == topup_id).with_for_update())
        if topup is None:
            return ReviewResult(ReviewOutcome.not_found)
        if topup.status != TopUpStatus.pending_review:
            return ReviewResult(ReviewOutcome.already_reviewed, topup)
        result = await ledger.apply(
            session,
            user_id=topup.user_id,
            amount=topup.amount,
            kind="topup",
            key=f"topup:{topup.id}",
            topup_id=topup.id,
            created_by=admin_id,
        )
        topup.status = TopUpStatus.approved
        topup.reviewed_by = admin_id
        topup.reviewed_at = utcnow()
        return ReviewResult(ReviewOutcome.done, topup, result.balance)


async def reject(sm: SessionMaker, *, topup_id: int, admin_id: int, reason: str | None) -> ReviewResult:
    async with sm.begin() as session:
        topup = await session.scalar(select(TopUp).where(TopUp.id == topup_id).with_for_update())
        if topup is None:
            return ReviewResult(ReviewOutcome.not_found)
        if topup.status != TopUpStatus.pending_review:
            return ReviewResult(ReviewOutcome.already_reviewed, topup)
        topup.status = TopUpStatus.rejected
        topup.reviewed_by = admin_id
        topup.reviewed_at = utcnow()
        topup.reject_reason = (reason or "")[:500] or None
        return ReviewResult(ReviewOutcome.done, topup)


async def cancel(sm: SessionMaker, *, topup_id: int, user_id: int) -> bool:
    async with sm.begin() as session:
        result = await session.execute(
            update(TopUp)
            .where(TopUp.id == topup_id, TopUp.user_id == user_id, TopUp.status == TopUpStatus.awaiting_receipt)
            .values(status=TopUpStatus.cancelled)
        )
        return result.rowcount == 1


async def get(sm: SessionMaker, topup_id: int) -> TopUp | None:
    async with sm() as session:
        return await session.get(TopUp, topup_id)


async def pending(sm: SessionMaker, limit: int = 10) -> list[TopUp]:
    async with sm() as session:
        rows = await session.scalars(
            select(TopUp).where(TopUp.status == TopUpStatus.pending_review).order_by(TopUp.id).limit(limit)
        )
        return list(rows)


async def expire_stale(sm: SessionMaker, ttl: timedelta) -> int:
    async with sm.begin() as session:
        result = await session.execute(
            update(TopUp)
            .where(TopUp.status == TopUpStatus.awaiting_receipt, TopUp.created_at < utcnow() - ttl)
            .values(status=TopUpStatus.expired)
        )
        return result.rowcount or 0
