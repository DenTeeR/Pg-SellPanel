from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.db.models import Panel, PanelStatus, Plan, PlanKind, Ticket, User
from bot.keyboards import btn
from bot.services.settings import SPECS
from bot.texts import KIND_LABEL, plan_button


class AdmNav(CallbackData, prefix="an"):
    to: str  # menu | plans | receipts | orders | user | tickets | settings | stats


class AdmPlan(CallbackData, prefix="ap"):
    act: str  # show | toggle | price | ppgb | add | kind | save
    id: int = 0
    kind: str = ""


class AdmTopup(CallbackData, prefix="at"):
    act: str  # ok | no | nor (reject without a reason)
    id: int


class AdmOrder(CallbackData, prefix="ao"):
    act: str  # show | retry | refund | refundok
    id: int


class AdmUser(CallbackData, prefix="au"):
    act: str  # show | credit | debit | ban | unban
    id: int


class AdmPanel(CallbackData, prefix="apn"):
    act: str  # block | unblock
    id: int


class AdmTicket(CallbackData, prefix="ak"):
    act: str  # show | reply | close
    id: int


class AdmSet(CallbackData, prefix="as"):
    key: str


BACK_MENU = btn("🔙 منوی مدیریت", AdmNav(to="menu"))


def back_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[BACK_MENU]])


def cancel_admin() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("❌ انصراف", AdmNav(to="menu"))]])


def menu(pending: int, failed: int, open_tickets: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("📦 تعرفه‌ها", AdmNav(to="plans")), btn(f"🧾 رسیدها ({pending})", AdmNav(to="receipts"))],
            [btn(f"⚠️ سفارش‌های ناموفق ({failed})", AdmNav(to="orders"))],
            [btn(f"🎫 تیکت‌ها ({open_tickets})", AdmNav(to="tickets")), btn("👤 کاربر", AdmNav(to="user"))],
            [btn("⚙️ تنظیمات", AdmNav(to="settings")), btn("📊 آمار", AdmNav(to="stats"))],
        ]
    )


def plans(items: list[Plan]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for plan in items:
        mark = "✅" if plan.is_active else "⛔"
        builder.row(btn(f"{mark} {KIND_LABEL[plan.plan_kind].split()[0]} {plan_button(plan)}", AdmPlan(act="show", id=plan.id)))
    builder.row(btn("➕ افزودن تعرفه", AdmPlan(act="add")))
    builder.row(BACK_MENU)
    return builder.as_markup()


def plan_actions(plan: Plan) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(btn("⛔ غیرفعال کن" if plan.is_active else "✅ فعال کن", AdmPlan(act="toggle", id=plan.id)))
    if plan.is_custom_volume:
        builder.row(
            btn("💰 قیمت هر گیگ", AdmPlan(act="ppgb", id=plan.id)), btn("💰 مبلغ ثابت", AdmPlan(act="price", id=plan.id))
        )
    else:
        builder.row(btn("💰 تغییر قیمت", AdmPlan(act="price", id=plan.id)))
    builder.row(btn("🔙 تعرفه‌ها", AdmNav(to="plans")))
    return builder.as_markup()


def plan_kinds() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for kind in PlanKind:
        builder.row(btn(KIND_LABEL[kind], AdmPlan(act="kind", kind=kind.value)))
    builder.row(btn("❌ انصراف", AdmNav(to="plans")))
    return builder.as_markup()


def plan_save() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn("💾 ذخیره", AdmPlan(act="save"))], [btn("❌ انصراف", AdmNav(to="plans"))]]
    )


def topup_review(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✅ تأیید و شارژ", AdmTopup(act="ok", id=topup_id)), btn("❌ رد", AdmTopup(act="no", id=topup_id))]
        ]
    )


def reject_without_reason(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("رد بدون توضیح", AdmTopup(act="nor", id=topup_id))],
            [btn("❌ انصراف", AdmNav(to="menu"))],
        ]
    )


def failed_orders(order_ids: list[int]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for order_id in order_ids:
        builder.add(btn(f"#{order_id}", AdmOrder(act="show", id=order_id)))
    builder.adjust(4)
    builder.row(BACK_MENU)
    return builder.as_markup()


def failed_order_actions(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("🔁 تلاش مجدد", AdmOrder(act="retry", id=order_id))],
            [btn("↩️ بازگشت وجه به کیف پول", AdmOrder(act="refund", id=order_id))],
            [btn("🔙 سفارش‌های ناموفق", AdmNav(to="orders"))],
        ]
    )


def confirm_refund(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✅ بله، وجه برگردد", AdmOrder(act="refundok", id=order_id))],
            [btn("❌ انصراف", AdmOrder(act="show", id=order_id))],
        ]
    )


def user_actions(user: User, panels: list[Panel]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(btn("➕ شارژ دستی", AdmUser(act="credit", id=user.id)), btn("➖ کسر دستی", AdmUser(act="debit", id=user.id)))
    builder.row(
        btn("✅ رفع مسدودی", AdmUser(act="unban", id=user.id))
        if user.is_banned
        else btn("🚫 مسدود کردن کاربر", AdmUser(act="ban", id=user.id))
    )
    for panel in panels:
        if panel.status == PanelStatus.blocked:
            builder.row(btn(f"✅ رفع مسدودی پنل {panel.panel_username}", AdmPanel(act="unblock", id=panel.id)))
        else:
            builder.row(btn(f"⛔ مسدود کردن پنل {panel.panel_username}", AdmPanel(act="block", id=panel.id)))
    builder.row(btn("🔎 کاربر دیگر", AdmNav(to="user")), BACK_MENU)
    return builder.as_markup()


def tickets(items: list[Ticket]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for ticket in items:
        builder.row(btn(f"#{ticket.id} · {ticket.subject[:35]}", AdmTicket(act="show", id=ticket.id)))
    builder.row(BACK_MENU)
    return builder.as_markup()


def ticket_actions(ticket_id: int, closed: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if not closed:
        builder.row(btn("✍️ پاسخ", AdmTicket(act="reply", id=ticket_id)), btn("🔒 بستن", AdmTicket(act="close", id=ticket_id)))
    builder.row(btn("🔙 تیکت‌ها", AdmNav(to="tickets")))
    return builder.as_markup()


def settings_list() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for key, spec in SPECS.items():
        builder.row(btn(spec.label, AdmSet(key=key)))
    builder.row(BACK_MENU)
    return builder.as_markup()

