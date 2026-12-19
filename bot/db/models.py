from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class PlanKind(StrEnum):
    volume = "volume"  # volume limit; no time or user limit
    volume_time = "volume_time"  # volume + time limit; no user limit
    volume_users = "volume_users"  # volume + user limit; no time limit
    users_time = "users_time"  # user + time limit; unlimited volume

    @property
    def has_volume(self) -> bool:
        return self in (PlanKind.volume, PlanKind.volume_time, PlanKind.volume_users)

    @property
    def has_time(self) -> bool:
        return self in (PlanKind.volume_time, PlanKind.users_time)

    @property
    def has_users(self) -> bool:
        return self in (PlanKind.volume_users, PlanKind.users_time)


class OrderType(StrEnum):
    new = "new"
    renew = "renew"


class OrderStatus(StrEnum):
    draft = "draft"
    paid = "paid"
    provisioning = "provisioning"
    delivered = "delivered"
    failed = "failed"
    refunded = "refunded"
    cancelled = "cancelled"
    expired = "expired"


class PanelStatus(StrEnum):
    active = "active"
    expired = "expired"  # time plan ran out; disabled on PasarGuard by the bot
    blocked = "blocked"  # blocked by a bot admin; cannot be renewed


class TopUpStatus(StrEnum):
    awaiting_receipt = "awaiting_receipt"
    pending_review = "pending_review"
    approved = "approved"
    rejected = "rejected"
    cancelled = "cancelled"
    expired = "expired"


class TicketStatus(StrEnum):
    open = "open"
    answered = "answered"
    closed = "closed"


def _enum(enum_cls) -> String:
    # Stored as plain strings: adding a value later needs no DB enum migration.
    return String(24)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_users_balance_non_negative"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)  # Telegram user id
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str] = mapped_column(String(256), default="")
    balance: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (CheckConstraint("amount <> 0", name="ck_ledger_amount_non_zero"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[int] = mapped_column(BigInteger)  # signed, Toman
    balance_after: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(24))  # topup | purchase | refund | adjust
    idempotency_key: Mapped[str] = mapped_column(String(96), unique=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    topup_id: Mapped[int | None] = mapped_column(ForeignKey("topups.id"))
    note: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[int | None] = mapped_column(BigInteger)  # admin who made a manual entry
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(_enum(PlanKind))
    title: Mapped[str] = mapped_column(String(64))
    data_gb: Mapped[int | None] = mapped_column(Integer)  # fixed volume; None for custom volume or unlimited
    duration_days: Mapped[int | None] = mapped_column(Integer)
    max_users: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[int] = mapped_column(BigInteger)  # fixed price, or base fee for custom volume
    price_per_gb: Mapped[int | None] = mapped_column(BigInteger)  # set -> the buyer enters the volume
    min_gb: Mapped[int | None] = mapped_column(Integer)
    max_gb: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    @property
    def plan_kind(self) -> PlanKind:
        return PlanKind(self.kind)

    @property
    def is_custom_volume(self) -> bool:
        return self.price_per_gb is not None


class Panel(Base):
    __tablename__ = "panels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(_enum(PlanKind))
    panel_username: Mapped[str] = mapped_column(String(34), unique=True)
    panel_admin_id: Mapped[int] = mapped_column(Integer, unique=True)
    data_limit_bytes: Mapped[int | None] = mapped_column(BigInteger)  # None = unlimited
    max_users: Mapped[int | None] = mapped_column(Integer)
    expires_at: Mapped[datetime | None] = mapped_column()
    status: Mapped[str] = mapped_column(_enum(PanelStatus), default=PanelStatus.active)
    telegram_linked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 0: no reminder sent, 1: "3 days left" sent, 2: "1 day left" sent. Reset on renewal.
    expiry_notice_level: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    user: Mapped[User] = relationship(lazy="raise")

    @property
    def plan_kind(self) -> PlanKind:
        return PlanKind(self.kind)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (Index("ix_orders_status_next_attempt", "status", "next_attempt_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(_enum(OrderType))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", ondelete="SET NULL"))
    panel_id: Mapped[int | None] = mapped_column(ForeignKey("panels.id"))
    # Snapshot of the plan at invoice time.
    kind: Mapped[str] = mapped_column(_enum(PlanKind))
    title: Mapped[str] = mapped_column(String(64))
    data_gb: Mapped[int | None] = mapped_column(Integer)
    duration_days: Mapped[int | None] = mapped_column(Integer)
    max_users: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(_enum(OrderStatus), default=OrderStatus.draft, index=True)
    panel_username: Mapped[str | None] = mapped_column(String(34), unique=True)  # new orders only
    # Absolute values sent to PasarGuard, fixed before the first call: {"data_limit", "max_users", "expires_at"}.
    targets: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column()
    admins_alerted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    refunded_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column()
    delivered_at: Mapped[datetime | None] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    @property
    def plan_kind(self) -> PlanKind:
        return PlanKind(self.kind)


class TopUp(Base):
    __tablename__ = "topups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(_enum(TopUpStatus), default=TopUpStatus.awaiting_receipt, index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))  # "pay the difference" top-ups
    receipt_file_id: Mapped[str | None] = mapped_column(String(256))
    receipt_file_unique_id: Mapped[str | None] = mapped_column(String(64), index=True)
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger)
    reviewed_at: Mapped[datetime | None] = mapped_column()
    reject_reason: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    submitted_at: Mapped[datetime | None] = mapped_column()


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    category: Mapped[str] = mapped_column(String(24))
    subject: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(_enum(TicketStatus), default=TicketStatus.open, index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    messages: Mapped[list[TicketMessage]] = relationship(
        lazy="raise", order_by="TicketMessage.id", cascade="all, delete-orphan"
    )


class TicketMessage(Base):
    __tablename__ = "ticket_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    from_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    admin_id: Mapped[int | None] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
