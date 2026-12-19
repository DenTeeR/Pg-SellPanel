"""Background loops: provisioning retries, expiry, and cleanup of stale drafts and top-ups."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Awaitable, Callable

from bot.config import Config
from bot.db import SessionMaker
from bot.services import orders, topups
from bot.services.provisioning import Provisioner

log = logging.getLogger(__name__)


async def _every(name: str, seconds: float, job: Callable[[], Awaitable[object]]) -> None:
    while True:
        try:
            await job()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one failed run must not stop the loop
            log.exception("job %s failed", name)
        await asyncio.sleep(seconds)


def start_jobs(cfg: Config, sm: SessionMaker, provisioner: Provisioner) -> list[asyncio.Task]:
    draft_ttl = timedelta(hours=cfg.draft_ttl_hours)
    topup_ttl = timedelta(hours=cfg.topup_ttl_hours)
    jobs = {
        "provisioning-retries": (60, provisioner.run_retries),
        "expiry": (300, provisioner.run_expiry),
        "expire-drafts": (600, lambda: orders.expire_old_drafts(sm, draft_ttl)),
        "expire-topups": (600, lambda: topups.expire_stale(sm, topup_ttl)),
    }
    return [asyncio.create_task(_every(name, every, job), name=name) for name, (every, job) in jobs.items()]
