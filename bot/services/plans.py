"""Tariffs: the four plan kinds, their validation and pricing."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from bot.db import SessionMaker
from bot.db.models import Plan, PlanKind
from bot.utils import fa_int


class PlanError(ValueError):
    """Invalid plan or purchase input; the message is shown to the user in Persian."""


@dataclass(slots=True)
class PlanDraft:
    kind: PlanKind
    title: str
    data_gb: int | None = None
    duration_days: int | None = None
    max_users: int | None = None
    price: int = 0
    price_per_gb: int | None = None
    min_gb: int | None = None
    max_gb: int | None = None


def validate(draft: PlanDraft) -> None:
    kind = draft.kind
    if not draft.title.strip() or len(draft.title) > 64:
        raise PlanError("عنوان باید بین ۱ تا ۶۴ نویسه باشد.")
    if draft.price < 0:
        raise PlanError("قیمت نمی‌تواند منفی باشد.")
    custom = draft.price_per_gb is not None
    if kind.has_volume:
        if custom:
            if draft.data_gb is not None:
                raise PlanError("تعرفه با حجم دلخواه، حجم ثابت ندارد.")
            if draft.price_per_gb <= 0:
                raise PlanError("قیمت هر گیگ باید مثبت باشد.")
            if not draft.min_gb or not draft.max_gb or draft.min_gb <= 0 or draft.max_gb < draft.min_gb:
                raise PlanError("حداقل و حداکثر حجم باید مثبت باشند و حداکثر از حداقل کمتر نباشد.")
        else:
            if not draft.data_gb or draft.data_gb <= 0:
                raise PlanError("این نوع تعرفه حجم مثبت لازم دارد.")
            if draft.price <= 0:
                raise PlanError("قیمت باید مثبت باشد.")
    else:
        if draft.data_gb is not None or custom:
            raise PlanError("این نوع تعرفه حجم نامحدود است و حجم نمی‌گیرد.")
        if draft.price <= 0:
            raise PlanError("قیمت باید مثبت باشد.")
    if kind.has_time:
        if not draft.duration_days or draft.duration_days <= 0:
            raise PlanError("این نوع تعرفه تعداد روز مثبت لازم دارد.")
    elif draft.duration_days is not None:
        raise PlanError("این نوع تعرفه محدودیت زمانی ندارد.")
    if kind.has_users:
        if not draft.max_users or draft.max_users <= 0:
            raise PlanError("این نوع تعرفه سقف کاربر مثبت لازم دارد.")
    elif draft.max_users is not None:
        raise PlanError("این نوع تعرفه محدودیت کاربر ندارد.")


def quote(plan: Plan, gb: int | None) -> tuple[int | None, int]:
    """Return (volume in GB, price in Toman) for buying `plan`, with `gb` for custom-volume plans."""
    if plan.is_custom_volume:
        if gb is None:
            raise PlanError("حجم را وارد کنید.")
        if gb < (plan.min_gb or 1):
            raise PlanError(f"حداقل حجم {fa_int(plan.min_gb or 1)} گیگابایت است.")
        if plan.max_gb is not None and gb > plan.max_gb:
            raise PlanError(f"حداکثر حجم {fa_int(plan.max_gb)} گیگابایت است.")
        return gb, plan.price + gb * (plan.price_per_gb or 0)
    if gb is not None:
        raise PlanError("حجم این تعرفه ثابت است.")
    return plan.data_gb, plan.price


async def list_plans(sm: SessionMaker, *, kind: PlanKind | None = None, active_only: bool = True) -> list[Plan]:
    stmt = select(Plan).order_by(Plan.kind, Plan.sort_order, Plan.price, Plan.id)
    if kind is not None:
        stmt = stmt.where(Plan.kind == kind)
    if active_only:
        stmt = stmt.where(Plan.is_active.is_(True))
    async with sm() as session:
        return list(await session.scalars(stmt))


async def active_kinds(sm: SessionMaker) -> list[PlanKind]:
    async with sm() as session:
        kinds = await session.scalars(select(Plan.kind).where(Plan.is_active.is_(True)).distinct())
        present = set(kinds)
    return [kind for kind in PlanKind if kind.value in present]


async def get_plan(sm: SessionMaker, plan_id: int) -> Plan | None:
    async with sm() as session:
        return await session.get(Plan, plan_id)


async def create_plan(sm: SessionMaker, draft: PlanDraft) -> Plan:
    validate(draft)
    plan = Plan(
        kind=draft.kind.value,
        title=draft.title.strip(),
        data_gb=draft.data_gb,
        duration_days=draft.duration_days,
        max_users=draft.max_users,
        price=draft.price,
        price_per_gb=draft.price_per_gb,
        min_gb=draft.min_gb,
        max_gb=draft.max_gb,
    )
    async with sm.begin() as session:
        session.add(plan)
    return plan


async def set_active(sm: SessionMaker, plan_id: int, active: bool) -> Plan | None:
    async with sm.begin() as session:
        plan = await session.get(Plan, plan_id)
        if plan is not None:
            plan.is_active = active
        return plan


async def set_price(sm: SessionMaker, plan_id: int, *, price: int | None = None, price_per_gb: int | None = None):
    async with sm.begin() as session:
        plan = await session.get(Plan, plan_id)
        if plan is None:
            return None
        if price is not None:
            plan.price = price
        if price_per_gb is not None:
            if not plan.is_custom_volume:
                raise PlanError("این تعرفه حجم دلخواه ندارد.")
            plan.price_per_gb = price_per_gb
        validate(_draft_of(plan))
        return plan


def _draft_of(plan: Plan) -> PlanDraft:
    return PlanDraft(
        kind=plan.plan_kind,
        title=plan.title,
        data_gb=plan.data_gb,
        duration_days=plan.duration_days,
        max_users=plan.max_users,
        price=plan.price,
        price_per_gb=plan.price_per_gb,
        min_gb=plan.min_gb,
        max_gb=plan.max_gb,
    )
