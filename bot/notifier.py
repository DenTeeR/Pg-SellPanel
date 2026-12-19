"""Telegram messages sent outside a user's own request: deliveries, reviews, reminders, admin alerts."""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db.models import Order, OrderType, Panel
from bot.utils import esc, fa_digits, toman

log = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, bot: Bot, cfg: Config):
        self.bot = bot
        self.cfg = cfg

    async def to_user(self, user_id: int, text: str, markup: InlineKeyboardMarkup | None = None) -> bool:
        try:
            await self.bot.send_message(user_id, text, reply_markup=markup)
            return True
        except TelegramForbiddenError:
            log.info("user %s blocked the bot", user_id)
        except TelegramAPIError:
            log.exception("could not message user %s", user_id)
        return False

    async def to_admins(self, text: str, markup: InlineKeyboardMarkup | None = None, *, photo: str | None = None):
        for admin_id in self.cfg.admin_ids:
            try:
                if photo:
                    await self.bot.send_photo(admin_id, photo, caption=text[:1024], reply_markup=markup)
                else:
                    await self.bot.send_message(admin_id, text, reply_markup=markup)
            except TelegramAPIError:
                log.exception("could not message admin %s", admin_id)

    # ---- Notifier protocol (bot/services/notify.py) ------------------------------------------------

    async def panel_delivered(self, *, order: Order, panel: Panel, password: str | None) -> None:
        if order.type == OrderType.new:
            text = T.delivered_new(panel, self.cfg.login_url, password)
        else:
            text = T.delivered_renew(panel)
        await self.to_user(order.user_id, text, K.to_panels())

    async def provisioning_stalled(self, *, order: Order) -> None:
        from bot.handlers.admin.keyboards import failed_order_actions

        await self.to_user(order.user_id, T.stalled_user(order), K.home_only())
        await self.to_admins(
            f"⚠️ <b>سفارش #{fa_digits(order.id)} پس از {fa_digits(order.attempts)} تلاش ساخته نشد</b>\n"
            f"کاربر: <code>{order.user_id}</code> · مبلغ: {toman(order.price)}\n"
            f"خطا: <code>{esc((order.last_error or '')[:500])}</code>",
            failed_order_actions(order.id),
        )

    async def panel_expired(self, *, panel: Panel) -> None:
        await self.to_user(panel.user_id, T.panel_expired(panel), K.panel_renew(panel.id))

    async def expiry_reminder(self, *, panel: Panel) -> None:
        await self.to_user(panel.user_id, T.expiry_reminder(panel), K.panel_renew(panel.id))
