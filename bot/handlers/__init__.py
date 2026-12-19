import logging

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ErrorEvent

from bot import keyboards as K
from bot.handlers import buy, panels, start, support, wallet
from bot.handlers.admin.handlers import router as admin_router

log = logging.getLogger(__name__)

TEMPORARY_ERROR = "خطای موقتی رخ داد. لطفاً دوباره امتحان کنید."


async def on_error(event: ErrorEvent) -> bool:
    """Log any handler crash and tell the user something went wrong instead of staying silent."""
    log.error("handler failed for update %s", event.update.update_id, exc_info=event.exception)
    update = event.update
    try:
        if update.callback_query is not None:
            await update.callback_query.answer(TEMPORARY_ERROR, show_alert=True)
        elif update.message is not None:
            await update.message.answer(TEMPORARY_ERROR, reply_markup=K.main_menu())
    except TelegramAPIError:
        pass
    return True


def build_router() -> Router:
    root = Router(name="root")
    root.errors.register(on_error)
    # Admin first (its filter passes everyone else on), the catch-all fallback last.
    root.include_routers(
        admin_router, start.router, buy.router, wallet.router, panels.router, support.router, start.fallback
    )
    return root
