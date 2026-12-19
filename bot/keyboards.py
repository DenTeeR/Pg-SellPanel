"""Callback data and inline keyboards."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot import texts as T
from bot.db.models import Panel, PanelStatus, Plan, PlanKind, Ticket, TicketStatus
from bot.services.tickets import CATEGORIES
from bot.utils import fa_int


class Nav(CallbackData, prefix="n"):
    to: str  # home | buy | panels | wallet | orders | account | support | guide


class JoinCheck(CallbackData, prefix="j"):
    pass


class BuyKind(CallbackData, prefix="bk"):
    kind: str
    panel_id: int = 0  # 0 = new panel, otherwise renewal of this panel


class BuyPlan(CallbackData, prefix="bp"):
    plan_id: int
    panel_id: int = 0


class OrderCb(CallbackData, prefix="o"):
    id: int
    act: str  # show | pay | cancel | diff


class TopupCb(CallbackData, prefix="t"):
    act: str  # preset | custom | cancel | history
    amount: int = 0
    id: int = 0


class PanelCb(CallbackData, prefix="p"):
    id: int
    act: str  # show | renew | pw | pwok


class TicketCb(CallbackData, prefix="tk"):
    act: str  # new | cat | list | show | reply | close | send
    id: int = 0
    cat: str = ""


def btn(text: str, data: CallbackData) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data.pack())


HOME = btn(T.BTN_HOME, Nav(to="home"))


def home_only() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[HOME]])


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(T.BTN_BUY, Nav(to="buy"))],
            [btn(T.BTN_PANELS, Nav(to="panels")), btn(T.BTN_WALLET, Nav(to="wallet"))],
            [btn(T.BTN_ORDERS, Nav(to="orders")), btn(T.BTN_ACCOUNT, Nav(to="account"))],
            [btn(T.BTN_SUPPORT, Nav(to="support")), btn(T.BTN_GUIDE, Nav(to="guide"))],
        ]
    )


def cancel_only() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn(T.BTN_CANCEL, Nav(to="home"))]])


def join(channels: list[tuple[str, str | None]]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"📢 {title}", url=link)] for title, link in channels if link]
    rows.append([btn("✅ عضو شدم", JoinCheck())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kinds(available: list[PlanKind], panel_id: int = 0) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for kind in available:
        builder.row(btn(T.KIND_LABEL[kind], BuyKind(kind=kind.value, panel_id=panel_id)))
    builder.row(HOME)
    return builder.as_markup()


def plan_list(plans: list[Plan], panel_id: int = 0) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for plan in plans:
        builder.row(btn(T.plan_button(plan), BuyPlan(plan_id=plan.id, panel_id=panel_id)))
    back = PanelCb(id=panel_id, act="show") if panel_id else Nav(to="buy")
    builder.row(btn(T.BTN_BACK, back), HOME)
    return builder.as_markup()


def invoice(order_id: int, enough: bool) -> InlineKeyboardMarkup:
    first = (
        btn("✅ تأیید و پرداخت از کیف پول", OrderCb(id=order_id, act="pay"))
        if enough
        else btn("💳 شارژ مابه‌التفاوت", OrderCb(id=order_id, act="diff"))
    )
    return InlineKeyboardMarkup(inline_keyboard=[[first], [btn(T.BTN_CANCEL, OrderCb(id=order_id, act="cancel"))]])


def continue_order(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("🧾 ادامهٔ خرید", OrderCb(id=order_id, act="show"))], [HOME]])


def wallet(presets: list[int]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for amount in presets:
        builder.add(btn(f"{fa_int(amount)} تومان", TopupCb(act="preset", amount=amount)))
    builder.adjust(2)
    builder.row(btn("✏️ مبلغ دلخواه", TopupCb(act="custom")))
    builder.row(btn("📜 سوابق تراکنش", TopupCb(act="history")))
    builder.row(HOME)
    return builder.as_markup()


def topup_waiting(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn("❌ لغو درخواست شارژ", TopupCb(act="cancel", id=topup_id))], [HOME]]
    )


def wallet_home() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn(T.BTN_WALLET, Nav(to="wallet")), HOME]])


def back_wallet() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn(T.BTN_BACK, Nav(to="wallet")), HOME]])


def panel_list(panels: list[Panel]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for panel in panels:
        builder.row(btn(T.panel_button(panel), PanelCb(id=panel.id, act="show")))
    builder.row(HOME)
    return builder.as_markup()


def no_panels() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn(T.BTN_BUY, Nav(to="buy"))], [HOME]])


def panel_detail(panel: Panel) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if panel.status != PanelStatus.blocked:
        builder.row(
            btn("🔄 تمدید", PanelCb(id=panel.id, act="renew")),
            btn("🔑 رمز جدید", PanelCb(id=panel.id, act="pw")),
        )
    builder.row(btn("🔃 به‌روزرسانی", PanelCb(id=panel.id, act="show")))
    builder.row(btn(T.BTN_BACK, Nav(to="panels")), HOME)
    return builder.as_markup()


def confirm_password(panel_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✅ بله، رمز جدید بساز", PanelCb(id=panel_id, act="pwok"))],
            [btn(T.BTN_CANCEL, PanelCb(id=panel_id, act="show"))],
        ]
    )


def panel_renew(panel_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("🔄 تمدید", PanelCb(id=panel_id, act="renew"))], [HOME]])


def to_panels() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn(T.BTN_PANELS, Nav(to="panels"))], [HOME]])


def orders_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("📜 سوابق تراکنش", TopupCb(act="history"))], [HOME]])


def account_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn(T.BTN_WALLET, Nav(to="wallet")), btn(T.BTN_PANELS, Nav(to="panels"))], [HOME]]
    )


def support_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✉️ ثبت درخواست جدید", TicketCb(act="new"))],
            [btn("📂 تیکت‌های من", TicketCb(act="list"))],
            [HOME],
        ]
    )


def categories() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for key, label in CATEGORIES.items():
        builder.add(btn(label, TicketCb(act="cat", cat=key)))
    builder.adjust(2)
    builder.row(btn(T.BTN_CANCEL, Nav(to="support")))
    return builder.as_markup()


def ticket_send() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn("📨 ارسال", TicketCb(act="send"))], [btn(T.BTN_CANCEL, Nav(to="support"))]]
    )


def ticket_list(tickets: list[Ticket]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for ticket in tickets:
        builder.row(btn(T.ticket_button(ticket), TicketCb(act="show", id=ticket.id)))
    builder.row(btn("✉️ ثبت درخواست جدید", TicketCb(act="new")))
    builder.row(btn(T.BTN_BACK, Nav(to="support")), HOME)
    return builder.as_markup()


def ticket_detail(ticket: Ticket) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if ticket.status != TicketStatus.closed:
        builder.row(
            btn("✍️ پاسخ", TicketCb(act="reply", id=ticket.id)),
            btn("🔒 بستن تیکت", TicketCb(act="close", id=ticket.id)),
        )
    builder.row(btn(T.BTN_BACK, TicketCb(act="list")), HOME)
    return builder.as_markup()


def view_ticket(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("🎫 مشاهده تیکت", TicketCb(act="show", id=ticket_id))]])
