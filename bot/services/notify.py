from __future__ import annotations

from typing import Protocol

from bot.db.models import Order, Panel


class Notifier(Protocol):
    """What the services tell people about. The Telegram implementation lives in bot/notifier.py."""

    async def panel_delivered(self, *, order: Order, panel: Panel, password: str | None) -> None: ...

    async def provisioning_stalled(self, *, order: Order) -> None: ...

    async def panel_expired(self, *, panel: Panel) -> None: ...

    async def expiry_reminder(self, *, panel: Panel) -> None: ...
