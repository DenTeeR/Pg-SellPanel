"""Wallet: balance, card-to-card top-up requests, receipts and history."""

from __future__ import annotations

from datetime import timedelta

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.db.models import TopUp, TopUpStatus, User
from bot.handlers.admin.keyboards import topup_review
from bot.handlers.common import TopupForm, alert, reply, show
from bot.keyboards import Nav, TopupCb
from bot.notifier import TelegramNotifier
from bot.services import topups as topups_service
from bot.services import users as users_service
from bot.services.settings import SettingsService
from bot.utils import InvalidNumber, esc, fa_digits, parse_positive_int, toman

router = Router(name="wallet")


@router.callback_query(Nav.filter(F.to == "wallet"))
async def wallet(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User, settings: SettingsService):
    await state.clear()
    current = await users_service.get_user(sm, user.id)
    await show(query, T.wallet(current.balance), K.wallet(await settings.get("topup_presets")))


async def start_topup(
    event: Message | CallbackQuery,
    sm: SessionMaker,
    user: User,
    settings: SettingsService,
    amount: int,
    *,
    order_id: int | None = None,
) -> None:
    if not await settings.card_ready():
        await reply(event, T.TOPUP_UNAVAILABLE, K.home_only())
        return
    try:
        topup = await topups_service.create(
            sm,
            user_id=user.id,
            amount=amount,
            min_amount=await settings.get("topup_min"),
            max_amount=await settings.get("topup_max"),
            order_id=order_id,
        )
    except topups_service.TopUpError as exc:
        if isinstance(event, CallbackQuery):
            await alert(event, str(exc))
        else:
            await event.answer(str(exc), reply_markup=K.cancel_only())
        return
    text = T.card_instructions(
        topup.id,
        topup.amount,
        await settings.get("card_number"),
        await settings.get("card_holder"),
        await settings.get("card_bank"),
    )
    await reply(event, text, K.topup_waiting(topup.id))


@router.callback_query(TopupCb.filter(F.act == "preset"))
async def preset(
    query: CallbackQuery, callback_data: TopupCb, state: FSMContext, sm: SessionMaker, user: User, settings
) -> None:
    await state.clear()
    if callback_data.amount not in await settings.get("topup_presets"):
        await alert(query, T.STALE)  # an old button for an amount the admin removed
        return
    await start_topup(query, sm, user, settings, callback_data.amount)


@router.callback_query(TopupCb.filter(F.act == "custom"))
async def custom(query: CallbackQuery, state: FSMContext, settings: SettingsService) -> None:
    await state.set_state(TopupForm.amount)
    text = T.ask_amount(await settings.get("topup_min"), await settings.get("topup_max"))
    await show(query, text, K.cancel_only())


@router.message(TopupForm.amount, F.text)
async def custom_amount(message: Message, state: FSMContext, sm: SessionMaker, user: User, settings) -> None:
    try:
        amount = parse_positive_int(message.text)
    except InvalidNumber:
        await message.answer(T.INVALID_NUMBER, reply_markup=K.cancel_only())
        return
    low, high = await settings.get("topup_min"), await settings.get("topup_max")
    if not low <= amount <= high:
        await message.answer(T.ask_amount(low, high), reply_markup=K.cancel_only())
        return
    await state.clear()
    await start_topup(message, sm, user, settings, amount)


@router.message(TopupForm.amount)
async def custom_amount_not_text(message: Message) -> None:
    await message.answer(T.INVALID_NUMBER, reply_markup=K.cancel_only())


@router.callback_query(TopupCb.filter(F.act == "cancel"))
async def cancel_topup(query: CallbackQuery, callback_data: TopupCb, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    await topups_service.cancel(sm, topup_id=callback_data.id, user_id=user.id)
    await show(query, T.CANCELLED, K.main_menu())


@router.callback_query(TopupCb.filter(F.act == "history"))
async def history(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    await show(query, T.ledger_history(await users_service.recent_ledger(sm, user.id)), K.back_wallet())


def _image(message: Message) -> tuple[str, str] | None:
    if message.photo:
        largest = message.photo[-1]
        return largest.file_id, largest.file_unique_id
    if message.document and (message.document.mime_type or "").startswith("image/"):
        return message.document.file_id, message.document.file_unique_id
    return None


async def _open_topup(sm: SessionMaker, user_id: int) -> TopUp | None:
    from sqlalchemy import select

    async with sm() as session:
        return await session.scalar(
            select(TopUp)
            .where(TopUp.user_id == user_id, TopUp.status == TopUpStatus.awaiting_receipt)
            .order_by(TopUp.id.desc())
            .limit(1)
        )


@router.message(StateFilter(None), F.photo | F.document)
async def receipt(
    message: Message, sm: SessionMaker, user: User, cfg: Config, notifier: TelegramNotifier
) -> None:
    """A receipt image goes to the user's open top-up request. The request lives in the DB, not in
    the conversation state, so a receipt sent after a bot restart still finds it."""
    image = _image(message)
    if image is None:
        await message.answer(T.SEND_RECEIPT_IMAGE)
        return
    topup = await _open_topup(sm, user.id)
    if topup is None:
        await message.answer(T.NO_OPEN_TOPUP, reply_markup=K.main_menu())
        return
    try:
        result = await topups_service.attach_receipt(
            sm,
            topup_id=topup.id,
            user_id=user.id,
            file_id=image[0],
            file_unique_id=image[1],
            ttl=timedelta(hours=cfg.topup_ttl_hours),
        )
    except topups_service.TopUpError as exc:
        await message.answer(str(exc), reply_markup=K.main_menu())
        return
    await message.answer(T.RECEIPT_SAVED, reply_markup=K.main_menu())
    caption = (
        f"🧾 <b>رسید شارژ #{fa_digits(topup.id)}</b>\n"
        f"کاربر: <code>{user.id}</code> · {esc(user.full_name)}"
        f"{' · @' + esc(user.username) if user.username else ''}\n"
        f"مبلغ: <b>{toman(topup.amount)}</b>"
    )
    if topup.order_id:
        caption += f"\nبرای پرداخت کسری سفارش #{fa_digits(topup.order_id)}"
    if result.duplicate_of:
        ids = "، ".join(f"#{fa_digits(i)}" for i in result.duplicate_of)
        caption += f"\n\n⚠️ <b>همین تصویر قبلاً برای درخواست {ids} فرستاده شده است.</b>"
    if message.photo:
        await notifier.to_admins(caption, topup_review(topup.id), photo=image[0])
    else:
        for admin_id in cfg.admin_ids:
            await message.bot.send_document(admin_id, image[0], caption=caption, reply_markup=topup_review(topup.id))
