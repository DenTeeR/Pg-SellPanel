"""A fake Telegram Bot API session and update builders, to drive the dispatcher end to end."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageCaption,
    EditMessageText,
    GetChat,
    GetChatMember,
    GetMe,
    SendDocument,
    SendMessage,
    SendPhoto,
    SetMyCommands,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    Update,
    User,
)

BOT_ID = 42
_ids = itertools.count(1000)


@dataclass
class Sent:
    chat_id: int
    text: str
    markup: InlineKeyboardMarkup | None
    kind: str  # message | edit | photo | document | caption
    message_id: int

    def buttons(self) -> list[tuple[str, str | None]]:
        if self.markup is None:
            return []
        return [(b.text, b.callback_data) for row in self.markup.inline_keyboard for b in row]

    def data_for(self, label_part: str) -> str:
        for text, data in self.buttons():
            if label_part in text and data:
                return data
        raise AssertionError(f"no button containing {label_part!r} in {self.buttons()}")


@dataclass
class FakeSession(BaseSession):
    sent: list[Sent] = field(default_factory=list)
    alerts: list[tuple[str | None, bool]] = field(default_factory=list)
    members: dict[int, bool] = field(default_factory=dict)  # user id -> is member of every channel
    member_error: bool = False

    def __post_init__(self) -> None:
        super().__init__()

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None) -> Any:
        if isinstance(method, GetMe):
            return User(id=BOT_ID, is_bot=True, first_name="Bot", username="test_bot")
        if isinstance(method, (SendMessage, SendPhoto, SendDocument)):
            kind = {SendMessage: "message", SendPhoto: "photo", SendDocument: "document"}[type(method)]
            text = method.text if isinstance(method, SendMessage) else (method.caption or "")
            return self._record(method.chat_id, text, method.reply_markup, kind)
        if isinstance(method, EditMessageText):
            return self._record(method.chat_id, method.text, method.reply_markup, "edit", method.message_id)
        if isinstance(method, EditMessageCaption):
            return self._record(method.chat_id, method.caption or "", method.reply_markup, "caption", method.message_id)
        if isinstance(method, AnswerCallbackQuery):
            self.alerts.append((method.text, bool(method.show_alert)))
            return True
        if isinstance(method, GetChatMember):
            if self.member_error:
                raise TelegramBadRequest(method=method, message="Bad Request: member list is inaccessible")
            user = User(id=method.user_id, is_bot=False, first_name="x")
            if self.members.get(method.user_id, False):
                return ChatMemberMember(user=user)
            return ChatMemberLeft(user=user)
        if isinstance(method, GetChat):
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        if isinstance(method, SetMyCommands):
            return True
        raise NotImplementedError(type(method).__name__)

    def _record(self, chat_id, text, markup, kind, message_id=None) -> Message:
        message_id = message_id or next(_ids)
        self.sent.append(Sent(int(chat_id), text, markup, kind, message_id))
        return Message(
            message_id=message_id,
            date=datetime.now(),
            chat=Chat(id=int(chat_id), type="private"),
            text=text if kind in ("message", "edit") else None,
            caption=text if kind not in ("message", "edit") else None,
            reply_markup=markup,
        )

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError

    async def close(self) -> None:
        pass

    # helpers for assertions
    def to(self, chat_id: int) -> list[Sent]:
        return [s for s in self.sent if s.chat_id == chat_id]

    def last(self, chat_id: int) -> Sent:
        items = self.to(chat_id)
        assert items, f"nothing was sent to {chat_id}"
        return items[-1]

    def last_with(self, chat_id: int, label_part: str) -> Sent:
        for sent in reversed(self.to(chat_id)):
            if any(label_part in text for text, _ in sent.buttons()):
                return sent
        raise AssertionError(f"no message to {chat_id} has a button containing {label_part!r}")

    def last_alert(self) -> str | None:
        return self.alerts[-1][0] if self.alerts else None


def make_bot(session: FakeSession) -> Bot:
    return Bot("42:TEST", session=session, default=DefaultBotProperties(parse_mode="HTML"))


def _user(user_id: int) -> User:
    return User(id=user_id, is_bot=False, first_name=f"User{user_id}", username=f"user{user_id}")


def text_update(user_id: int, text: str) -> Update:
    n = next(_ids)
    return Update(
        update_id=n,
        message=Message(
            message_id=n, date=datetime.now(), chat=Chat(id=user_id, type="private"), from_user=_user(user_id), text=text
        ),
    )


def photo_update(user_id: int, unique: str = "receipt-1") -> Update:
    n = next(_ids)
    photo = [PhotoSize(file_id=f"file-{unique}", file_unique_id=unique, width=800, height=600)]
    return Update(
        update_id=n,
        message=Message(
            message_id=n, date=datetime.now(), chat=Chat(id=user_id, type="private"), from_user=_user(user_id), photo=photo
        ),
    )


def callback_update(user_id: int, data: str, on: Sent | None = None) -> Update:
    """A button press on the message `on` (by default a fresh text message)."""
    n = next(_ids)
    message = Message(
        message_id=on.message_id if on else next(_ids),
        date=datetime.now(),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=BOT_ID, is_bot=True, first_name="Bot"),
        text=(on.text if on and on.kind in ("message", "edit") else None) or ("x" if not on or on.kind in ("message", "edit") else None),
        caption=on.text if on and on.kind in ("photo", "document", "caption") else None,
        photo=[PhotoSize(file_id="p", file_unique_id="p", width=1, height=1)] if on and on.kind == "photo" else None,
    )
    return Update(
        update_id=n,
        callback_query=CallbackQuery(id=str(n), from_user=_user(user_id), chat_instance="ci", data=data, message=message),
    )
