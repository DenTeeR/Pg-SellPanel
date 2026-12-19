"""My panels: live usage, renewal entry point and new password."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.db.models import PanelStatus, PlanKind, User
from bot.handlers.common import alert, reply, show
from bot.keyboards import Nav, PanelCb
from bot.pasarguard import PanelError
from bot.services import panels as panels_service
from bot.services import plans as plans_service
from bot.services.provisioning import Provisioner

router = Router(name="panels")


@router.callback_query(Nav.filter(F.to == "panels"))
async def panel_list(query: CallbackQuery, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    panels = await panels_service.user_panels(sm, user.id)
    if not panels:
        await show(query, T.NO_PANELS, K.no_panels())
        return
    await show(query, T.MY_PANELS, K.panel_list(panels))


@router.callback_query(PanelCb.filter(F.act == "show"))
async def panel_detail(
    query: CallbackQuery, callback_data: PanelCb, state: FSMContext, sm: SessionMaker, user: User, cfg: Config,
    provisioner: Provisioner,
) -> None:
    await state.clear()
    panel = await panels_service.get_panel(sm, callback_data.id, user_id=user.id)
    if panel is None:
        await alert(query, T.STALE)
        return
    live = await provisioner.live_info(panel)
    await show(query, T.panel_detail(panel, live, cfg.login_url), K.panel_detail(panel))


@router.callback_query(PanelCb.filter(F.act == "renew"))
async def renew(query: CallbackQuery, callback_data: PanelCb, state: FSMContext, sm: SessionMaker, user: User) -> None:
    await state.clear()
    panel = await panels_service.get_panel(sm, callback_data.id, user_id=user.id)
    if panel is None:
        await alert(query, T.STALE)
        return
    if panel.status == PanelStatus.blocked:
        await alert(query, T.PANEL_BLOCKED)
        return
    kind = PlanKind(panel.kind)
    plans = await plans_service.list_plans(sm, kind=kind)
    if not plans:
        await show(query, T.NO_PLANS, K.panel_detail(panel))
        return
    await show(query, T.kind_header(kind, panel.panel_username), K.plan_list(plans, panel.id))


@router.callback_query(PanelCb.filter(F.act == "pw"))
async def password_confirm(query: CallbackQuery, callback_data: PanelCb, sm: SessionMaker, user: User) -> None:
    panel = await panels_service.get_panel(sm, callback_data.id, user_id=user.id)
    if panel is None or panel.status == PanelStatus.blocked:
        await alert(query, T.PANEL_BLOCKED if panel else T.STALE)
        return
    await show(query, T.NEW_PASSWORD_CONFIRM, K.confirm_password(panel.id))


@router.callback_query(PanelCb.filter(F.act == "pwok"))
async def password_reset(
    query: CallbackQuery, callback_data: PanelCb, sm: SessionMaker, user: User, cfg: Config, provisioner: Provisioner
) -> None:
    panel = await panels_service.get_panel(sm, callback_data.id, user_id=user.id)
    if panel is None or panel.status == PanelStatus.blocked:
        await alert(query, T.PANEL_BLOCKED if panel else T.STALE)
        return
    try:
        password = await provisioner.reset_password(panel)
    except PanelError:
        await alert(query, T.PANEL_DOWN)
        return
    # Replace the confirmation so the button cannot be pressed again, then send the password separately.
    live = await provisioner.live_info(panel)
    await show(query, T.panel_detail(panel, live, cfg.login_url), K.panel_detail(panel))
    await reply(query, T.new_password(panel, password))
