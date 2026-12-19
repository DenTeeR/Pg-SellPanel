"""Support tickets for users."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import keyboards as K
from bot import texts as T
from bot.db import SessionMaker
from bot.db.models import User
from bot.handlers.admin.keyboards import ticket_actions
from bot.handlers.common import TicketForm, alert, show
from bot.keyboards import Nav, TicketCb
from bot.notifier import TelegramNotifier
from bot.services import tickets as tickets_service
from bot.services.tickets import CATEGORIES, SUBJECT_MAX, TEXT_MAX, TicketError
from bot.utils import esc, fa_digits

router = Router(name="support")


@router.callback_query(Nav.filter(F.to == "support"))
async def support(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(query, T.SUPPORT_MENU, K.support_menu())


@router.callback_query(TicketCb.filter(F.act == "new"))
async def new_ticket(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(query, T.CHOOSE_CATEGORY, K.categories())


@router.callback_query(TicketCb.filter(F.act == "cat"))
async def category(query: CallbackQuery, callback_data: TicketCb, state: FSMContext) -> None:
    if callback_data.cat not in CATEGORIES:
        await alert(query, T.STALE)
        return
    await state.set_state(TicketForm.subject)
    await state.set_data({"cat": callback_data.cat})
    await show(query, T.ASK_SUBJECT, K.cancel_only())


@router.message(TicketForm.subject, F.text)
async def subject(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    if not text or len(text) > SUBJECT_MAX:
        await message.answer(T.ASK_SUBJECT, reply_markup=K.cancel_only())
        return
    await state.update_data(subject=text)
    await state.set_state(TicketForm.text)
    await message.answer(T.ASK_TICKET_TEXT, reply_markup=K.cancel_only())


@router.message(TicketForm.text, F.text)
async def body(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    if not text or len(text) > TEXT_MAX:
        await message.answer(T.ASK_TICKET_TEXT, reply_markup=K.cancel_only())
        return
    data = await state.update_data(text=text)
    await state.set_state(TicketForm.confirm)
    await message.answer(T.ticket_preview(data["cat"], data["subject"], text), reply_markup=K.ticket_send())


@router.callback_query(TicketCb.filter(F.act == "send"), TicketForm.confirm)
async def send(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User, notifier: TelegramNotifier):
    data = await state.get_data()
    await state.clear()  # cleared first: a second tap finds no form and creates nothing
    try:
        ticket = await tickets_service.create(
            sm, user_id=user.id, category=data["cat"], subject=data["subject"], text=data["text"]
        )
    except TicketError as exc:
        await show(query, esc(str(exc)), K.support_menu())
        return
    await show(query, T.TICKET_SENT, K.view_ticket(ticket.id))
    await notifier.to_admins(
        f"🎫 <b>تیکت جدید #{fa_digits(ticket.id)}</b> · {CATEGORIES[ticket.category]}\n"
        f"کاربر: <code>{user.id}</code> · {esc(user.full_name)}\n"
        f"عنوان: {esc(data['subject'])}\n\n{esc(data['text'])}"[:4000],
        ticket_actions(ticket.id),
    )


@router.callback_query(TicketCb.filter(F.act == "send"))
async def send_without_form(query: CallbackQuery) -> None:
    await alert(query, T.STALE)


@router.message(TicketForm.subject)
@router.message(TicketForm.text)
@router.message(TicketForm.reply)
async def not_text(message: Message) -> None:
    await message.answer(T.SEND_TEXT_ONLY, reply_markup=K.cancel_only())


@router.message(TicketForm.confirm)
async def waiting_confirm(message: Message) -> None:
    await message.answer("برای ارسال، دکمهٔ «ارسال» را بزنید یا انصراف دهید.", reply_markup=K.ticket_send())


@router.callback_query(TicketCb.filter(F.act == "list"))
async def ticket_list(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    tickets = await tickets_service.user_tickets(sm, user.id)
    await show(query, T.NO_TICKETS if not tickets else "📂 <b>تیکت‌های من</b>", K.ticket_list(tickets))


@router.callback_query(TicketCb.filter(F.act == "show"))
async def ticket_detail(query: CallbackQuery, callback_data: TicketCb, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    ticket = await tickets_service.get_with_messages(sm, callback_data.id, user_id=user.id)
    if ticket is None:
        await alert(query, T.STALE)
        return
    await show(query, T.ticket_detail(ticket), K.ticket_detail(ticket))


@router.callback_query(TicketCb.filter(F.act == "reply"))
async def reply_start(query: CallbackQuery, callback_data: TicketCb, state: FSMContext, sm: SessionMaker, user: User):
    ticket = await tickets_service.get_with_messages(sm, callback_data.id, user_id=user.id)
    if ticket is None:
        await alert(query, T.STALE)
        return
    await state.set_state(TicketForm.reply)
    await state.set_data({"ticket_id": ticket.id})
    await show(query, T.ASK_REPLY, K.cancel_only())


@router.message(TicketForm.reply, F.text)
async def reply_text(message: Message, state: FSMContext, sm: SessionMaker, user: User, notifier: TelegramNotifier):
    text = message.text.strip()
    if not text or len(text) > TEXT_MAX:
        await message.answer(T.ASK_REPLY, reply_markup=K.cancel_only())
        return
    data = await state.get_data()
    await state.clear()
    try:
        ticket = await tickets_service.add_message(sm, ticket_id=data["ticket_id"], text=text, user_id=user.id)
    except TicketError as exc:
        await message.answer(esc(str(exc)), reply_markup=K.support_menu())
        return
    await message.answer(T.REPLY_SENT, reply_markup=K.view_ticket(ticket.id))
    await notifier.to_admins(
        f"💬 <b>پیام جدید در تیکت #{fa_digits(ticket.id)}</b>\nکاربر: <code>{user.id}</code>\n\n{esc(text)}"[:4000],
        ticket_actions(ticket.id),
    )


@router.callback_query(TicketCb.filter(F.act == "close"))
async def close(query: CallbackQuery, callback_data: TicketCb, state: FSMContext, sm: SessionMaker, user: User):
    await state.clear()
    ticket = await tickets_service.close(sm, ticket_id=callback_data.id, user_id=user.id)
    if ticket is None:
        await alert(query, T.STALE)
        return
    await alert(query, T.TICKET_CLOSED)
    tickets = await tickets_service.user_tickets(sm, user.id)
    await show(query, "📂 <b>تیکت‌های من</b>", K.ticket_list(tickets))
