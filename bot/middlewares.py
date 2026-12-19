from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.types import User as TgUser

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.keyboards import JoinCheck
from bot.services.settings import SettingsService
from bot.services.users import touch_user
from bot.utils import esc

log = logging.getLogger(__name__)

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


class UserMiddleware(BaseMiddleware):
    """Records the user, stops banned users, and puts `user` (the DB row) into handler data."""

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        tg_user: TgUser | None = data.get("event_from_user")
        chat = data.get("event_chat")
        if tg_user is None or tg_user.is_bot or (chat is not None and chat.type != "private"):
            return None  # the bot only talks in private chats
        sm: SessionMaker = data["sm"]
        cfg: Config = data["cfg"]
        user = await touch_user(sm, tg_user.id, tg_user.username, tg_user.full_name)
        if user.is_banned and not cfg.is_admin(tg_user.id):
            if isinstance(event, CallbackQuery):
                await event.answer(T.BANNED, show_alert=True)
            elif isinstance(event, Message):
                await event.answer(T.BANNED)
            return None
        data["user"] = user
        return await handler(event, data)


class MembershipMiddleware(BaseMiddleware):
    """Requires membership in the channels set by the admin. Telegram errors let the user through
    (and alert admins at most every 30 minutes) so a misconfigured channel does not lock everyone out."""

    OK_TTL = 120.0
    ALERT_EVERY = 1800.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._ok_until: dict[int, float] = {}
        self._links: dict[str, tuple[str, str | None]] = {}
        self._last_alert = 0.0

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        tg_user: TgUser | None = data.get("event_from_user")
        cfg: Config = data["cfg"]
        if tg_user is None or cfg.is_admin(tg_user.id):
            return await handler(event, data)
        settings: SettingsService = data["settings"]
        channels: list[str] = await settings.get("required_channels")
        if not channels or self._ok_until.get(tg_user.id, 0) > time.monotonic():
            return await handler(event, data)

        bot: Bot = data["bot"]
        missing = await self._missing(bot, data, tg_user.id, channels)
        if not missing:
            self._ok_until[tg_user.id] = time.monotonic() + self.OK_TTL
            return await handler(event, data)

        is_check = isinstance(event, CallbackQuery) and event.data == JoinCheck().pack()
        if is_check:
            await event.answer(T.NOT_JOINED_YET, show_alert=True)
            return None
        links = [await self._link(bot, channel) for channel in missing]
        if isinstance(event, CallbackQuery):
            await event.answer()
            await bot.send_message(tg_user.id, T.join_required(links), reply_markup=K.join(links))
        elif isinstance(event, Message):
            await event.answer(T.join_required(links), reply_markup=K.join(links))
        return None

    async def _missing(self, bot: Bot, data: dict[str, Any], user_id: int, channels: list[str]) -> list[str]:
        missing = []
        for channel in channels:
            try:
                member = await bot.get_chat_member(channel, user_id)
            except TelegramAPIError as exc:
                await self._alert(data, channel, exc)
                continue  # cannot tell: let the user through
            status = getattr(member, "status", None)
            if status in ("creator", "administrator", "member"):
                continue
            if status == "restricted" and getattr(member, "is_member", False):
                continue
            missing.append(channel)
        return missing

    async def _link(self, bot: Bot, channel: str) -> tuple[str, str | None]:
        if channel in self._links:
            return self._links[channel]
        title, link = channel, None
        if channel.startswith("@"):
            link = f"https://t.me/{channel[1:]}"
        try:
            chat = await bot.get_chat(channel)
            title = chat.title or channel
            if chat.username:
                link = f"https://t.me/{chat.username}"
            elif chat.invite_link:
                link = chat.invite_link
        except TelegramAPIError:
            pass
        self._links[channel] = (title, link)
        return title, link

    async def _alert(self, data: dict[str, Any], channel: str, exc: Exception) -> None:
        log.warning("membership check for %s failed: %s", channel, exc)
        now = time.monotonic()
        if now - self._last_alert < self.ALERT_EVERY:
            return
        self._last_alert = now
        notifier = data.get("notifier")
        if notifier is not None:
            await notifier.to_admins(
                f"⚠️ بررسی عضویت کانال {esc(channel)} ناموفق بود و کاربران فعلاً بدون بررسی وارد می‌شوند.\n"
                f"مطمئن شوید ربات در کانال ادمین است.\nخطا: <code>{esc(str(exc)[:300])}</code>"
            )
