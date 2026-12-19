from __future__ import annotations

from sqlalchemy import select

from bot.db import SessionMaker
from bot.db.models import Panel


async def user_panels(sm: SessionMaker, user_id: int) -> list[Panel]:
    async with sm() as session:
        rows = await session.scalars(select(Panel).where(Panel.user_id == user_id).order_by(Panel.id.desc()))
        return list(rows)


async def get_panel(sm: SessionMaker, panel_id: int, *, user_id: int | None = None) -> Panel | None:
    async with sm() as session:
        panel = await session.get(Panel, panel_id)
        if panel is None or (user_id is not None and panel.user_id != user_id):
            return None
        return panel
