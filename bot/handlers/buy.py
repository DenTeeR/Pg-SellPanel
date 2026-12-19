"""Buying and renewing: kind -> plan -> (volume) -> invoice -> pay from wallet."""

from __future__ import annotations

from datetime import timedelta

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.db.models import Order, OrderStatus, PlanKind, User
from bot.handlers.common import BuyForm, alert, reply, show
from bot.handlers.wallet import start_topup
from bot.keyboards import BuyKind, BuyPlan, Nav, OrderCb
from bot.services import orders as orders_service
from bot.services import panels as panels_service
from bot.services import plans as plans_service
from bot.services import users as users_service
from bot.services.orders import PayOutcome
from bot.services.plans import PlanError
from bot.services.provisioning import Provisioner
from bot.services.settings import SettingsService
from bot.utils import InvalidNumber, parse_positive_int

router = Router(name="buy")


@router.callback_query(Nav.filter(F.to == "buy"))
async def choose_kind(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    kinds = await plans_service.active_kinds(sm)
    if not kinds:
        await show(query, T.NO_PLANS, K.home_only())
        return
    await show(query, T.CHOOSE_KIND, K.kinds(kinds))


@router.callback_query(BuyKind.filter())
async def choose_plan(query: CallbackQuery, callback_data: BuyKind, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    try:
        kind = PlanKind(callback_data.kind)
    except ValueError:
        await alert(query, T.STALE)
        return
    renewing = None
    if callback_data.panel_id:
        panel = await panels_service.get_panel(sm, callback_data.panel_id, user_id=user.id)
        if panel is None:
            await alert(query, T.STALE)
            return
        renewing = panel.panel_username
    plans = await plans_service.list_plans(sm, kind=kind)
    if not plans:
        await show(query, T.NO_PLANS, K.home_only())
        return
    await show(query, T.kind_header(kind, renewing), K.plan_list(plans, callback_data.panel_id))


@router.callback_query(BuyPlan.filter())
async def plan_chosen(
    query: CallbackQuery, callback_data: BuyPlan, state: FSMContext, sm: SessionMaker, user: User, cfg: Config
) -> None:
    await state.clear()
    plan = await plans_service.get_plan(sm, callback_data.plan_id)
    if plan is None or not plan.is_active:
        await alert(query, T.PLAN_INACTIVE)
        return
    if plan.is_custom_volume:
        await state.set_state(BuyForm.gb)
        await state.update_data(plan_id=plan.id, panel_id=callback_data.panel_id)
        await show(query, T.ask_gb(plan), K.cancel_only())
        return
    await _make_invoice(query, sm, user, cfg, plan.id, None, callback_data.panel_id)


@router.message(BuyForm.gb, F.text)
async def gb_entered(message: Message, state: FSMContext, sm: SessionMaker, user: User, cfg: Config) -> None:
    try:
        gb = parse_positive_int(message.text, max_value=1_000_000)
    except InvalidNumber:
        await message.answer(T.INVALID_NUMBER, reply_markup=K.cancel_only())
        return
    data = await state.get_data()
    if await _make_invoice(message, sm, user, cfg, data["plan_id"], gb, data.get("panel_id") or 0):
        await state.clear()


@router.message(BuyForm.gb)
async def gb_not_text(message: Message) -> None:
    await message.answer(T.INVALID_NUMBER, reply_markup=K.cancel_only())


async def _make_invoice(event, sm: SessionMaker, user: User, cfg: Config, plan_id: int, gb, panel_id: int) -> bool:
    try:
        order = await orders_service.create_draft(
            sm,
            user_id=user.id,
            plan_id=plan_id,
            gb=gb,
            panel_id=panel_id or None,
            username_prefix=cfg.panel_username_prefix,
        )
    except PlanError as exc:
        if isinstance(event, CallbackQuery):
            await alert(event, str(exc))
        else:
            await event.answer(str(exc), reply_markup=K.cancel_only())
        return False
    await _show_invoice(event, sm, order, user.id)
    return True


async def _show_invoice(event, sm: SessionMaker, order: Order, user_id: int) -> None:
    current = await users_service.get_user(sm, user_id)
    balance = current.balance if current else 0
    panel_username = None
    if order.panel_id:
        panel = await panels_service.get_panel(sm, order.panel_id)
        panel_username = panel.panel_username if panel else None
    text = T.invoice(order, balance, panel_username)
    markup = K.invoice(order.id, balance >= order.price)
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
    else:
        await show(event, text, markup)


@router.callback_query(OrderCb.filter(F.act == "show"))
async def invoice_again(query: CallbackQuery, callback_data: OrderCb, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    order = await orders_service.get_order(sm, callback_data.id, user_id=user.id)
    if order is None:
        await alert(query, T.STALE)
        return
    if order.status != OrderStatus.draft:
        await show(query, T.order_not_payable(order), K.home_only())
        return
    await _show_invoice(query, sm, order, user.id)


@router.callback_query(OrderCb.filter(F.act == "pay"))
async def pay(
    query: CallbackQuery,
    callback_data: OrderCb,
    state: FSMContext,
    sm: SessionMaker,
    user: User,
    cfg: Config,
    provisioner: Provisioner,
) -> None:
    await state.clear()
    result = await orders_service.pay_from_wallet(
        sm, order_id=callback_data.id, user_id=user.id, draft_ttl=timedelta(hours=cfg.draft_ttl_hours)
    )
    match result.outcome:
        case PayOutcome.paid:
            await show(query, T.paid(result.order, result.balance), K.home_only())
            provisioner.start(result.order.id)
        case PayOutcome.insufficient:
            await alert(query, "موجودی کافی نیست.")
            await _show_invoice(query, sm, result.order, user.id)
        case PayOutcome.not_draft:
            await show(query, T.order_not_payable(result.order), K.home_only())
        case PayOutcome.expired:
            await show(query, T.ORDER_EXPIRED, K.home_only())
        case PayOutcome.plan_inactive:
            await show(query, T.PLAN_INACTIVE, K.home_only())
        case _:
            await alert(query, T.STALE)


@router.callback_query(OrderCb.filter(F.act == "cancel"))
async def cancel_invoice(query: CallbackQuery, callback_data: OrderCb, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    await orders_service.cancel_draft(sm, order_id=callback_data.id, user_id=user.id)
    await show(query, T.DRAFT_CANCELLED, K.main_menu())


@router.callback_query(OrderCb.filter(F.act == "diff"))
async def pay_difference(
    query: CallbackQuery,
    callback_data: OrderCb,
    state: FSMContext,
    sm: SessionMaker,
    user: User,
    settings: SettingsService,
) -> None:
    await state.clear()
    order = await orders_service.get_order(sm, callback_data.id, user_id=user.id)
    if order is None or order.status != OrderStatus.draft:
        await alert(query, T.STALE)
        return
    current = await users_service.get_user(sm, user.id)
    shortfall = order.price - current.balance
    if shortfall <= 0:
        await _show_invoice(query, sm, order, user.id)
        return
    await start_topup(query, sm, user, settings, shortfall, order_id=order.id)

