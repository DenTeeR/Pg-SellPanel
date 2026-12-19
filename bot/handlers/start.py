"""Start, main menu, cancel, guide, account and order history."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.db.models import User
from bot.handlers.common import show
from bot.keyboards import JoinCheck, Nav
from bot.services import orders as orders_service
from bot.services import users as users_service
from bot.services.settings import SettingsService
from bot.utils import esc

router = Router(name="start")


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, cfg: Config) -> None:
    await state.clear()
    await message.answer(T.main_menu(cfg.brand_name, message.from_user.first_name), reply_markup=K.main_menu())


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext, cfg: Config) -> None:
    await state.clear()
    await message.answer(T.CANCELLED)
    await message.answer(T.main_menu(cfg.brand_name, message.from_user.first_name), reply_markup=K.main_menu())


@router.callback_query(Nav.filter(F.to == "home"))
async def home(query: CallbackQuery, state: FSMContext, cfg: Config) -> None:
    await state.clear()
    await show(query, T.main_menu(cfg.brand_name, query.from_user.first_name), K.main_menu())


@router.callback_query(JoinCheck.filter())
async def joined(query: CallbackQuery, state: FSMContext, cfg: Config) -> None:
    # The membership middleware only lets this through once the user is a member.
    await state.clear()
    await show(query, T.main_menu(cfg.brand_name, query.from_user.first_name), K.main_menu())


@router.callback_query(Nav.filter(F.to == "guide"))
async def guide(query: CallbackQuery, state: FSMContext, settings: SettingsService) -> None:
    await state.clear()
    await show(query, esc(await settings.get("guide_text")), K.home_only())


@router.callback_query(Nav.filter(F.to == "account"))
async def account(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    summary = await users_service.account_summary(sm, user.id)
    text = T.account(
        user.id, user.full_name, summary.user.balance, summary.orders_delivered, summary.panels_active, user.created_at
    )
    await show(query, text, K.account_menu())


@router.callback_query(Nav.filter(F.to == "orders"))
async def order_history(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    await show(query, T.orders_list(await orders_service.user_orders(sm, user.id)), K.orders_menu())


fallback = Router(name="fallback")


@fallback.message(StateFilter(None))
async def unknown(message: Message, cfg: Config) -> None:
    await message.answer(T.UNKNOWN, reply_markup=K.main_menu())


@fallback.callback_query()
async def stale_button(query: CallbackQuery) -> None:
    await query.answer(T.STALE, show_alert=True)
