from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from bot.config import Config, get_config
from bot.db import SessionMaker, make_engine, make_sessionmaker
from bot.handlers import build_router
from bot.jobs import start_jobs
from bot.middlewares import MembershipMiddleware, UserMiddleware
from bot.notifier import TelegramNotifier
from bot.pasarguard import PasarGuardClient
from bot.services.provisioning import Provisioner
from bot.services.settings import SettingsService

log = logging.getLogger(__name__)


def build_dispatcher(
    *,
    cfg: Config,
    sm: SessionMaker,
    storage: BaseStorage,
    settings: SettingsService,
    provisioner: Provisioner,
    notifier: TelegramNotifier,
) -> Dispatcher:
    dp = Dispatcher(
        storage=storage, cfg=cfg, sm=sm, settings=settings, provisioner=provisioner, notifier=notifier
    )
    membership = MembershipMiddleware()
    dp["membership"] = membership
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(UserMiddleware())
        observer.outer_middleware(membership)
    # Routers are module-level and can belong to one dispatcher only: build this once per process.
    dp.include_router(build_router())
    return dp


def make_storage(cfg: Config) -> BaseStorage:
    if cfg.redis_url:
        from aiogram.fsm.storage.redis import RedisStorage

        return RedisStorage.from_url(cfg.redis_url)
    return MemoryStorage()


async def set_commands(bot: Bot, cfg: Config) -> None:
    user_commands = [BotCommand(command="start", description="منوی اصلی"), BotCommand(command="cancel", description="لغو")]
    await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
    for admin_id in cfg.admin_ids:
        try:
            await bot.set_my_commands(
                user_commands + [BotCommand(command="admin", description="بخش مدیریت")],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception:  # noqa: BLE001 - an admin who never started the bot
            log.warning("could not set commands for admin %s (has the admin started the bot?)", admin_id)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = get_config()
    if not cfg.admin_ids:
        log.warning("ADMIN_IDS is empty: nobody can approve receipts or manage plans")
    engine = make_engine(cfg.database_url)
    sm = make_sessionmaker(engine)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    api = PasarGuardClient(
        cfg.pasarguard_url, cfg.pasarguard_api_key, verify=cfg.pasarguard_verify_tls, timeout=cfg.pasarguard_timeout
    )
    notifier = TelegramNotifier(bot, cfg)
    provisioner = Provisioner(
        sm,
        api,
        notifier,
        role_id=cfg.pasarguard_role_id,
        username_prefix=cfg.panel_username_prefix,
        max_attempts=cfg.provision_max_attempts,
    )
    dp = build_dispatcher(
        cfg=cfg, sm=sm, storage=make_storage(cfg), settings=SettingsService(sm), provisioner=provisioner, notifier=notifier
    )
    await set_commands(bot, cfg)
    jobs = start_jobs(cfg, sm, provisioner)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await api.close()
        await bot.session.close()
        await engine.dispose()


def run() -> None:
    asyncio.run(main())
