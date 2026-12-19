"""Wallet ledger. Every balance change is one ledger row with a unique idempotency key.

The functions here run inside the caller's transaction and lock the user's row, so concurrent changes
to one wallet are applied one after another and a key that was already applied is never applied twice.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.models import LedgerEntry, User


class InsufficientBalance(Exception):
    def __init__(self, balance: int, required: int):
        super().__init__(f"balance {balance} < {required}")
        self.balance = balance
        self.required = required

    @property
    def shortfall(self) -> int:
        return self.required - self.balance


@dataclass(slots=True)
class LedgerResult:
    entry: LedgerEntry
    created: bool  # False: this key had already been applied; nothing changed

    @property
    def balance(self) -> int:
        return self.entry.balance_after


async def lock_user(session: AsyncSession, user_id: int) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise LookupError(f"user {user_id} not found")
    return user


async def apply(
    session: AsyncSession,
    *,
    user_id: int,
    amount: int,
    kind: str,
    key: str,
    order_id: int | None = None,
    topup_id: int | None = None,
    note: str | None = None,
    created_by: int | None = None,
) -> LedgerResult:
    """Add `amount` (negative to take) to the user's balance, once per `key`.

    Raises InsufficientBalance (before writing anything) if the balance would go below zero.
    """
    if amount == 0:
        raise ValueError("amount must not be zero")
    user = await lock_user(session, user_id)
    # Checked after taking the lock: a concurrent call with the same key has committed by now.
    existing = await session.scalar(select(LedgerEntry).where(LedgerEntry.idempotency_key == key))
    if existing is not None:
        if existing.user_id != user_id or existing.amount != amount:
            raise ValueError(f"ledger key {key!r} was already used for a different entry")
        return LedgerResult(existing, created=False)
    new_balance = user.balance + amount
    if new_balance < 0:
        raise InsufficientBalance(user.balance, -amount)
    user.balance = new_balance
    entry = LedgerEntry(
        user_id=user_id,
        amount=amount,
        balance_after=new_balance,
        kind=kind,
        idempotency_key=key,
        order_id=order_id,
        topup_id=topup_id,
        note=note,
        created_by=created_by,
    )
    session.add(entry)
    await session.flush()
    return LedgerResult(entry, created=True)


async def recent_entries(session: AsyncSession, user_id: int, limit: int = 10) -> list[LedgerEntry]:
    rows = await session.scalars(
        select(LedgerEntry).where(LedgerEntry.user_id == user_id).order_by(LedgerEntry.id.desc()).limit(limit)
    )
    return list(rows)
