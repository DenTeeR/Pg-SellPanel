from __future__ import annotations

import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

log = logging.getLogger(__name__)


class BuyForm(StatesGroup):
    gb = State()  # data: plan_id, panel_id


class TopupForm(StatesGroup):
    amount = State()


class TicketForm(StatesGroup):
    subject = State()  # data: cat
    text = State()  # data: cat, subject
    confirm = State()  # data: cat, subject, text
    reply = State()  # data: ticket_id


async def show(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Navigation: edit the message a button sits on; answer a typed message with a new one."""
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
        return
    message = event.message
    try:
        if isinstance(message, Message) and message.text is not None:
            await message.edit_text(text, reply_markup=markup)
        else:
            # Photos and messages too old to edit get a fresh message instead.
            await event.bot.send_message(event.from_user.id, text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            log.info("edit failed (%s); sending a new message", exc)
            await event.bot.send_message(event.from_user.id, text, reply_markup=markup)
    await _ack(event)


async def reply(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Always a new message (forms, results the user should keep)."""
    if isinstance(event, CallbackQuery):
        await event.bot.send_message(event.from_user.id, text, reply_markup=markup)
        await _ack(event)
    else:
        await event.answer(text, reply_markup=markup)


async def alert(event: CallbackQuery, text: str) -> None:
    await event.answer(text, show_alert=True)


async def _ack(event: CallbackQuery) -> None:
    try:
        await event.answer()
    except TelegramBadRequest:
        pass  # already answered, or the query is too old
