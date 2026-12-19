"""Admin section (/admin): plans, receipts, failed orders, users, tickets, settings, stats."""

from __future__ import annotations

import uuid
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot import keyboards as K
from bot import texts as T
from bot.config import Config
from bot.db import SessionMaker
from bot.db.models import Order, OrderStatus, OrderType, PlanKind, TopUp
from bot.handlers.admin import keyboards as AK
from bot.handlers.admin.keyboards import AdmNav, AdmOrder, AdmPanel, AdmPlan, AdmSet, AdmTicket, AdmTopup, AdmUser
from bot.handlers.common import alert, reply, show
from bot.notifier import TelegramNotifier
from bot.pasarguard import PanelError
from bot.services import orders as orders_service
from bot.services import panels as panels_service
from bot.services import plans as plans_service
from bot.services import tickets as tickets_service
from bot.services import topups as topups_service
from bot.services import users as users_service
from bot.services.plans import PlanDraft, PlanError
from bot.services.ledger import InsufficientBalance
from bot.services.provisioning import Provisioner
from bot.services.settings import SPECS, SettingsService
from bot.utils import InvalidNumber, esc, fa_digits, fa_int, jalali_date, parse_positive_int, toman


class IsAdmin(Filter):
    async def __call__(self, event: TelegramObject, cfg: Config, **_: Any) -> bool:
        user = getattr(event, "from_user", None)
        return user is not None and cfg.is_admin(user.id)


class AdminForm(StatesGroup):
    plan_value = State()  # data: kind, step values...
    plan_confirm = State()
    plan_price = State()  # data: plan_id, field
    reject_reason = State()  # data: topup_id, chat_id, message_id
    user_lookup = State()
    balance_amount = State()  # data: user_id, sign, key
    balance_note = State()  # data: user_id, sign, key, amount
    ticket_reply = State()  # data: ticket_id
    setting_value = State()  # data: key


router = Router(name="admin")
router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())


# ---- menu ----------------------------------------------------------------------------------------------


async def _menu(event, sm: SessionMaker) -> None:
    stats = await users_service.stats(sm)
    open_tickets = len(await tickets_service.open_tickets(sm, limit=100))
    await show(event, "🛠 <b>بخش مدیریت</b>", AK.menu(stats.topups_pending, stats.orders_failed, open_tickets))


@router.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    await _menu(message, sm)


@router.callback_query(AdmNav.filter(F.to == "menu"))
async def admin_menu(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    await _menu(query, sm)


@router.callback_query(AdmNav.filter(F.to == "stats"))
async def stats(query: CallbackQuery, sm: SessionMaker) -> None:
    s = await users_service.stats(sm)
    text = (
        "📊 <b>آمار</b>\n"
        f"کاربران: {fa_int(s.users_total)} (۲۴ ساعت اخیر: {fa_int(s.users_today)})\n"
        f"فروش کل: {toman(s.sales_total)}\n"
        f"فروش ۲۴ ساعت اخیر: {toman(s.sales_today)} در {fa_int(s.orders_today)} سفارش\n"
        f"پنل‌های فعال: {fa_int(s.panels_active)}\n"
        f"رسیدهای در انتظار: {fa_int(s.topups_pending)}\n"
        f"سفارش‌های ناموفق: {fa_int(s.orders_failed)}"
    )
    await show(query, text, AK.back_menu())


# ---- plans ---------------------------------------------------------------------------------------------


def _plan_text(plan) -> str:
    kind = plan.plan_kind
    lines = [f"<b>{esc(plan.title)}</b> · {T.KIND_LABEL[kind]}", f"وضعیت: {'✅ فعال' if plan.is_active else '⛔ غیرفعال'}"]
    if plan.is_custom_volume:
        lines.append(f"حجم دلخواه: {fa_int(plan.min_gb)} تا {fa_int(plan.max_gb)} گیگ، هر گیگ {toman(plan.price_per_gb)}")
        lines.append(f"مبلغ ثابت: {toman(plan.price)}")
    else:
        if kind.has_volume:
            lines.append(f"حجم: {fa_int(plan.data_gb)} گیگابایت")
        lines.append(f"قیمت: {toman(plan.price)}")
    if kind.has_time:
        lines.append(f"مدت: {fa_int(plan.duration_days)} روز")
    if kind.has_users:
        lines.append(f"سقف کاربر: {fa_int(plan.max_users)}")
    return "\n".join(lines)


@router.callback_query(AdmNav.filter(F.to == "plans"))
async def plan_list(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    items = await plans_service.list_plans(sm, active_only=False)
    await show(query, "📦 <b>تعرفه‌ها</b>" + ("" if items else "\nهنوز تعرفه‌ای ساخته نشده است."), AK.plans(items))


@router.callback_query(AdmPlan.filter(F.act == "show"))
async def plan_show(query: CallbackQuery, callback_data: AdmPlan, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    plan = await plans_service.get_plan(sm, callback_data.id)
    if plan is None:
        await alert(query, T.STALE)
        return
    await show(query, _plan_text(plan), AK.plan_actions(plan))


@router.callback_query(AdmPlan.filter(F.act == "toggle"))
async def plan_toggle(query: CallbackQuery, callback_data: AdmPlan, sm: SessionMaker) -> None:
    plan = await plans_service.get_plan(sm, callback_data.id)
    if plan is None:
        await alert(query, T.STALE)
        return
    plan = await plans_service.set_active(sm, plan.id, not plan.is_active)
    await show(query, _plan_text(plan), AK.plan_actions(plan))


@router.callback_query(AdmPlan.filter(F.act.in_({"price", "ppgb"})))
async def plan_price_start(query: CallbackQuery, callback_data: AdmPlan, state: FSMContext) -> None:
    await state.set_state(AdminForm.plan_price)
    await state.set_data({"plan_id": callback_data.id, "field": callback_data.act})
    label = "قیمت هر گیگ" if callback_data.act == "ppgb" else "قیمت (برای حجم دلخواه: مبلغ ثابت؛ ۰ یعنی ندارد)"
    await show(query, f"{label} جدید را به تومان بفرستید:", AK.cancel_admin())


@router.message(AdminForm.plan_price, F.text)
async def plan_price_set(message: Message, state: FSMContext, sm: SessionMaker) -> None:
    data = await state.get_data()
    value = _non_negative(message.text)
    if value is None:
        await message.answer(T.INVALID_NUMBER, reply_markup=AK.cancel_admin())
        return
    try:
        if data["field"] == "ppgb":
            plan = await plans_service.set_price(sm, data["plan_id"], price_per_gb=value)
        else:
            plan = await plans_service.set_price(sm, data["plan_id"], price=value)
    except PlanError as exc:
        await message.answer(esc(str(exc)), reply_markup=AK.cancel_admin())
        return
    await state.clear()
    await message.answer("✅ قیمت به‌روز شد.\n\n" + _plan_text(plan), reply_markup=AK.plan_actions(plan))


@router.callback_query(AdmPlan.filter(F.act == "add"))
async def plan_add(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await show(query, "نوع تعرفهٔ جدید را انتخاب کنید:", AK.plan_kinds())


PLAN_PROMPTS = {
    "title": "عنوان تعرفه را بفرستید (مثلاً «۱۰۰ گیگ»):",
    "gb": "حجم را به گیگابایت بفرستید.\nبرای اینکه خریدار خودش حجم را وارد کند، <b>0</b> بفرستید.",
    "ppgb": "قیمت هر گیگابایت را به تومان بفرستید:",
    "min_gb": "حداقل حجمی که خریدار می‌تواند وارد کند (گیگابایت):",
    "max_gb": "حداکثر حجمی که خریدار می‌تواند وارد کند (گیگابایت):",
    "days": "مدت اعتبار را به روز بفرستید:",
    "users": "سقف تعداد کاربر را بفرستید:",
    "price": "قیمت را به تومان بفرستید:",
    "price_custom": "مبلغ ثابتی که علاوه بر هزینهٔ هر گیگ گرفته می‌شود (اگر ندارد، 0):",
}


def _plan_steps(kind: PlanKind, data: dict) -> list[str]:
    steps = ["title"]
    if kind.has_volume:
        steps.append("gb")
        if data.get("gb") == 0:
            steps += ["ppgb", "min_gb", "max_gb"]
    if kind.has_time:
        steps.append("days")
    if kind.has_users:
        steps.append("users")
    steps.append("price")
    return steps


def _next_step(data: dict) -> str | None:
    kind = PlanKind(data["kind"])
    return next((step for step in _plan_steps(kind, data) if step not in data), None)


def _prompt(step: str, data: dict) -> str:
    if step == "price" and data.get("gb") == 0:
        return PLAN_PROMPTS["price_custom"]
    return PLAN_PROMPTS[step]


def _plan_draft(data: dict) -> PlanDraft:
    custom = data.get("gb") == 0
    return PlanDraft(
        kind=PlanKind(data["kind"]),
        title=data["title"],
        data_gb=None if custom else data.get("gb"),
        duration_days=data.get("days"),
        max_users=data.get("users"),
        price=data["price"],
        price_per_gb=data.get("ppgb") if custom else None,
        min_gb=data.get("min_gb") if custom else None,
        max_gb=data.get("max_gb") if custom else None,
    )


@router.callback_query(AdmPlan.filter(F.act == "kind"))
async def plan_kind(query: CallbackQuery, callback_data: AdmPlan, state: FSMContext) -> None:
    try:
        kind = PlanKind(callback_data.kind)
    except ValueError:
        await alert(query, T.STALE)
        return
    await state.set_state(AdminForm.plan_value)
    await state.set_data({"kind": kind.value})
    await show(query, f"{T.KIND_LABEL[kind]}\n{T.KIND_HELP[kind]}\n\n{PLAN_PROMPTS['title']}", AK.cancel_admin())


@router.message(AdminForm.plan_value, F.text)
async def plan_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    step = _next_step(data)
    raw = message.text.strip()
    if step == "title":
        if not raw or len(raw) > 64:
            await message.answer("عنوان باید بین ۱ تا ۶۴ نویسه باشد.", reply_markup=AK.cancel_admin())
            return
        value: Any = raw
    else:
        value = _non_negative(raw)
        zero_ok = step == "gb" or (step == "price" and data.get("gb") == 0)
        if value is None or (value == 0 and not zero_ok):
            await message.answer(T.INVALID_NUMBER, reply_markup=AK.cancel_admin())
            return
    data[step] = value
    await state.set_data(data)
    following = _next_step(data)
    if following is not None:
        await message.answer(_prompt(following, data), reply_markup=AK.cancel_admin())
        return
    draft = _plan_draft(data)
    try:
        plans_service.validate(draft)
    except PlanError as exc:
        await state.clear()
        await message.answer(f"❌ {esc(str(exc))}\nدوباره از «افزودن تعرفه» شروع کنید.", reply_markup=AK.back_menu())
        return
    await state.set_state(AdminForm.plan_confirm)
    preview = _plan_text(_PreviewPlan(draft))
    await message.answer("پیش‌نمایش تعرفه:\n\n" + preview, reply_markup=AK.plan_save())


class _PreviewPlan:
    """Lets _plan_text render a PlanDraft before it is saved."""

    def __init__(self, draft: PlanDraft):
        self.title = draft.title
        self.plan_kind = draft.kind
        self.is_active = True
        self.is_custom_volume = draft.price_per_gb is not None
        self.data_gb = draft.data_gb
        self.duration_days = draft.duration_days
        self.max_users = draft.max_users
        self.price = draft.price
        self.price_per_gb = draft.price_per_gb
        self.min_gb = draft.min_gb
        self.max_gb = draft.max_gb


@router.callback_query(AdmPlan.filter(F.act == "save"), AdminForm.plan_confirm)
async def plan_save(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    data = await state.get_data()
    await state.clear()
    try:
        plan = await plans_service.create_plan(sm, _plan_draft(data))
    except PlanError as exc:
        await show(query, f"❌ {esc(str(exc))}", AK.back_menu())
        return
    await show(query, "✅ تعرفه ذخیره شد.\n\n" + _plan_text(plan), AK.plan_actions(plan))


@router.callback_query(AdmPlan.filter(F.act == "save"))
async def plan_save_stale(query: CallbackQuery) -> None:
    await alert(query, T.STALE)


def _non_negative(raw: str | None) -> int | None:
    if raw is not None and raw.strip() in ("0", "۰", "٠"):
        return 0
    try:
        return parse_positive_int(raw)
    except InvalidNumber:
        return None


# ---- receipts ------------------------------------------------------------------------------------------


def _receipt_caption(topup: TopUp) -> str:
    caption = f"🧾 <b>رسید شارژ #{fa_digits(topup.id)}</b>\nکاربر: <code>{topup.user_id}</code>\nمبلغ: <b>{toman(topup.amount)}</b>"
    if topup.order_id:
        caption += f"\nبرای پرداخت کسری سفارش #{fa_digits(topup.order_id)}"
    return caption


@router.callback_query(AdmNav.filter(F.to == "receipts"))
async def receipts(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    items = await topups_service.pending(sm)
    if not items:
        await show(query, "رسید در انتظار بررسی وجود ندارد.", AK.back_menu())
        return
    await show(query, f"{fa_int(len(items))} رسید در انتظار بررسی:", AK.back_menu())
    for topup in items:
        caption, markup = _receipt_caption(topup), AK.topup_review(topup.id)
        try:
            await query.bot.send_photo(query.from_user.id, topup.receipt_file_id, caption=caption, reply_markup=markup)
        except TelegramBadRequest:  # the receipt was sent as a file
            await query.bot.send_document(query.from_user.id, topup.receipt_file_id, caption=caption, reply_markup=markup)


async def _mark_reviewed(bot, chat_id: int, message_id: int, caption: str | None, note: str) -> None:
    try:
        await bot.edit_message_caption(
            chat_id=chat_id, message_id=message_id, caption=f"{caption or ''}\n\n{note}"[:1024], reply_markup=None
        )
    except TelegramBadRequest:
        pass


@router.callback_query(AdmTopup.filter(F.act == "ok"))
async def topup_approve(query: CallbackQuery, callback_data: AdmTopup, sm: SessionMaker, notifier: TelegramNotifier):
    result = await topups_service.approve(sm, topup_id=callback_data.id, admin_id=query.from_user.id)
    if result.outcome != topups_service.ReviewOutcome.done:
        await alert(query, "این رسید قبلاً بررسی شده است." if result.topup else T.STALE)
        return
    topup = result.topup
    await _mark_reviewed(
        query.bot, query.message.chat.id, query.message.message_id, query.message.html_text,
        f"✅ تأیید شد توسط {esc(query.from_user.full_name)}",
    )
    await query.answer("شارژ شد.")
    markup = K.wallet_home()
    if topup.order_id:
        order = await orders_service.get_order(sm, topup.order_id)
        if order is not None and order.status == OrderStatus.draft:
            markup = K.continue_order(order.id)
    await notifier.to_user(topup.user_id, T.topup_approved(topup.amount, result.balance), markup)


@router.callback_query(AdmTopup.filter(F.act == "no"))
async def topup_reject_start(query: CallbackQuery, callback_data: AdmTopup, state: FSMContext) -> None:
    await state.set_state(AdminForm.reject_reason)
    await state.set_data(
        {
            "topup_id": callback_data.id,
            "chat_id": query.message.chat.id,
            "message_id": query.message.message_id,
            "caption": query.message.html_text,
        }
    )
    await reply(query, "دلیل رد را بنویسید (برای کاربر ارسال می‌شود):", AK.reject_without_reason(callback_data.id))


@router.callback_query(AdmTopup.filter(F.act == "nor"))
async def topup_reject_silent(query: CallbackQuery, callback_data: AdmTopup, state: FSMContext, sm, notifier):
    data = await state.get_data()
    await state.clear()
    await _reject(query, sm, notifier, callback_data.id, None, data)


@router.message(AdminForm.reject_reason, F.text)
async def topup_reject_reason(message: Message, state: FSMContext, sm: SessionMaker, notifier: TelegramNotifier):
    data = await state.get_data()
    await state.clear()
    await _reject(message, sm, notifier, data["topup_id"], message.text.strip()[:500], data)


async def _reject(event, sm, notifier: TelegramNotifier, topup_id: int, reason: str | None, data: dict) -> None:
    admin = event.from_user
    result = await topups_service.reject(sm, topup_id=topup_id, admin_id=admin.id, reason=reason)
    if result.outcome != topups_service.ReviewOutcome.done:
        await reply(event, "این رسید قبلاً بررسی شده است.", AK.back_menu())
        return
    if data.get("topup_id") == topup_id and data.get("message_id"):
        await _mark_reviewed(
            event.bot, data["chat_id"], data["message_id"], data.get("caption"), f"❌ رد شد توسط {esc(admin.full_name)}"
        )
    await notifier.to_user(result.topup.user_id, T.topup_rejected(topup_id, reason), K.home_only())
    await reply(event, f"رسید #{fa_digits(topup_id)} رد شد.", AK.back_menu())


# ---- failed orders -------------------------------------------------------------------------------------


def _order_text(order: Order) -> str:
    kind = "تمدید" if order.type == OrderType.renew else "پنل جدید"
    return (
        f"🧾 <b>سفارش #{fa_digits(order.id)}</b> · {kind}\n"
        f"کاربر: <code>{order.user_id}</code>\n"
        f"تعرفه: {esc(order.title)} · {toman(order.price)}\n"
        f"وضعیت: {T.ORDER_STATUS[OrderStatus(order.status)]}\n"
        f"تلاش‌ها: {fa_int(order.attempts)}\n"
        f"نام کاربری پنل: <code>{esc(order.panel_username or '-')}</code>\n"
        f"ثبت: {jalali_date(order.created_at, with_time=True)}\n"
        f"آخرین خطا: <code>{esc((order.last_error or '-')[:800])}</code>"
    )


@router.callback_query(AdmNav.filter(F.to == "orders"))
async def failed_list(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    items = await orders_service.failed_orders(sm)
    if not items:
        await show(query, "سفارش ناموفقی وجود ندارد. ✅", AK.back_menu())
        return
    lines = ["⚠️ <b>سفارش‌های ناموفق</b>"] + [
        f"#{fa_digits(o.id)} · کاربر {o.user_id} · {toman(o.price)} · {fa_int(o.attempts)} تلاش" for o in items
    ]
    await show(query, "\n".join(lines), AK.failed_orders([o.id for o in items]))


@router.callback_query(AdmOrder.filter(F.act == "show"))
async def order_show(query: CallbackQuery, callback_data: AdmOrder, sm: SessionMaker) -> None:
    order = await orders_service.get_order(sm, callback_data.id)
    if order is None:
        await alert(query, T.STALE)
        return
    markup = AK.failed_order_actions(order.id) if order.status == OrderStatus.failed else AK.back_menu()
    await show(query, _order_text(order), markup)


@router.callback_query(AdmOrder.filter(F.act == "retry"))
async def order_retry(query: CallbackQuery, callback_data: AdmOrder, sm: SessionMaker, provisioner: Provisioner):
    await query.answer("در حال تلاش…")
    result = await provisioner.process(callback_data.id, force=True)
    order = await orders_service.get_order(sm, callback_data.id)
    head = {"delivered": "✅ تحویل شد.", "failed": "❌ باز هم ناموفق بود.", "skipped": "این سفارش قابل تلاش مجدد نیست."}
    markup = AK.failed_order_actions(order.id) if order.status == OrderStatus.failed else AK.back_menu()
    await show(query, head[result.status] + "\n\n" + _order_text(order), markup)


@router.callback_query(AdmOrder.filter(F.act == "refund"))
async def order_refund_confirm(query: CallbackQuery, callback_data: AdmOrder, sm: SessionMaker) -> None:
    order = await orders_service.get_order(sm, callback_data.id)
    if order is None or order.status != OrderStatus.failed:
        await alert(query, T.STALE)
        return
    await show(
        query,
        f"مبلغ {toman(order.price)} به کیف پول کاربر <code>{order.user_id}</code> برگردد و سفارش #{fa_digits(order.id)} بسته شود؟",
        AK.confirm_refund(order.id),
    )


@router.callback_query(AdmOrder.filter(F.act == "refundok"))
async def order_refund(
    query: CallbackQuery, callback_data: AdmOrder, sm: SessionMaker, provisioner: Provisioner, notifier: TelegramNotifier
) -> None:
    outcome, order = await orders_service.refund_failed(sm, order_id=callback_data.id, admin_id=query.from_user.id)
    if outcome != orders_service.RefundOutcome.refunded:
        await alert(query, "این سفارش قابل بازگشت وجه نیست.")
        return
    cleaned = await provisioner.cleanup_refunded(order)
    note = ""
    if cleaned:
        note = "\nادمین ناقصی که روی پنل مانده بود حذف شد."
    elif cleaned is None and order.panel_username:
        note = (
            f"\n⚠️ پنل در دسترس نبود و بررسی نشد. اگر ادمین <code>{esc(order.panel_username)}</code> "
            "روی PasarGuard ساخته شده، آن را دستی حذف کنید."
        )
    await show(query, f"↩️ وجه سفارش #{fa_digits(order.id)} برگشت داده شد.{note}", AK.back_menu())
    await notifier.to_user(
        order.user_id,
        f"↩️ مبلغ {toman(order.price)} بابت سفارش #{fa_digits(order.id)} به کیف پول شما برگشت داده شد.",
        K.wallet_home(),
    )


# ---- users ---------------------------------------------------------------------------------------------


async def _user_card(event, sm: SessionMaker, user_id: int) -> None:
    summary = await users_service.account_summary(sm, user_id)
    if summary is None:
        await reply(event, "کاربری با این شناسه پیدا نشد.", AK.back_menu())
        return
    user = summary.user
    panels = await panels_service.user_panels(sm, user_id)
    lines = [
        f"👤 <b>{esc(user.full_name)}</b>" + (f" · @{esc(user.username)}" if user.username else ""),
        f"شناسه: <code>{user.id}</code>",
        f"موجودی: {toman(user.balance)}",
        f"وضعیت: {'🚫 مسدود' if user.is_banned else '✅ فعال'}",
        f"سفارش‌های تحویل‌شده: {fa_int(summary.orders_delivered)}",
        f"عضویت: {jalali_date(user.created_at)}",
    ]
    if panels:
        lines.append("\n<b>پنل‌ها</b>")
        lines += [f"{T.PANEL_STATUS[p.status]} <code>{esc(p.panel_username)}</code> · {T.KIND_LABEL[p.plan_kind]}" for p in panels]
    await show(event, "\n".join(lines), AK.user_actions(user, panels))


@router.callback_query(AdmNav.filter(F.to == "user"))
async def user_lookup_start(query: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminForm.user_lookup)
    await show(query, "شناسهٔ عددی کاربر را بفرستید، یا پیامی از او را فوروارد کنید:", AK.cancel_admin())


@router.message(AdminForm.user_lookup)
async def user_lookup(message: Message, state: FSMContext, sm: SessionMaker) -> None:
    user_id = None
    origin = message.forward_origin
    if origin is not None and getattr(origin, "sender_user", None) is not None:
        user_id = origin.sender_user.id
    elif message.text:
        try:
            user_id = parse_positive_int(message.text, max_value=10**15)
        except InvalidNumber:
            user_id = None
    if user_id is None:
        await message.answer("شناسهٔ عددی معتبر نیست.", reply_markup=AK.cancel_admin())
        return
    await state.clear()
    await _user_card(message, sm, user_id)


@router.callback_query(AdmUser.filter(F.act == "show"))
async def user_show(query: CallbackQuery, callback_data: AdmUser, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    await _user_card(query, sm, callback_data.id)


@router.callback_query(AdmUser.filter(F.act.in_({"ban", "unban"})))
async def user_ban(query: CallbackQuery, callback_data: AdmUser, sm: SessionMaker, cfg: Config) -> None:
    if cfg.is_admin(callback_data.id):
        await alert(query, "مدیرها را نمی‌توان مسدود کرد.")
        return
    await users_service.set_banned(sm, callback_data.id, callback_data.act == "ban")
    await _user_card(query, sm, callback_data.id)


@router.callback_query(AdmUser.filter(F.act.in_({"credit", "debit"})))
async def balance_start(query: CallbackQuery, callback_data: AdmUser, state: FSMContext) -> None:
    await state.set_state(AdminForm.balance_amount)
    # The key is fixed when the form opens, so a resent message cannot apply the change twice.
    await state.set_data({"user_id": callback_data.id, "sign": 1 if callback_data.act == "credit" else -1, "key": uuid.uuid4().hex})
    verb = "افزوده" if callback_data.act == "credit" else "کسر"
    await show(query, f"مبلغی که باید {verb} شود را به تومان بفرستید:", AK.cancel_admin())


@router.message(AdminForm.balance_amount, F.text)
async def balance_amount(message: Message, state: FSMContext) -> None:
    try:
        amount = parse_positive_int(message.text)
    except InvalidNumber:
        await message.answer(T.INVALID_NUMBER, reply_markup=AK.cancel_admin())
        return
    await state.update_data(amount=amount)
    await state.set_state(AdminForm.balance_note)
    await message.answer("توضیح این تغییر را بنویسید (در سوابق ثبت می‌شود):", reply_markup=AK.cancel_admin())


@router.message(AdminForm.balance_note, F.text)
async def balance_note(message: Message, state: FSMContext, sm: SessionMaker, notifier: TelegramNotifier) -> None:
    data = await state.get_data()
    await state.clear()
    amount = data["sign"] * data["amount"]
    try:
        result = await users_service.adjust_balance(
            sm, user_id=data["user_id"], amount=amount, admin_id=message.from_user.id,
            note=message.text.strip(), request_key=data["key"],
        )
    except InsufficientBalance as exc:
        await message.answer(f"❌ موجودی کاربر ({toman(exc.balance)}) برای این کسر کافی نیست.", reply_markup=AK.back_menu())
        return
    except LookupError:
        await message.answer("کاربر پیدا نشد.", reply_markup=AK.back_menu())
        return
    verb = "افزوده شد به" if amount > 0 else "کسر شد از"
    await message.answer(f"✅ {toman(abs(amount))} {verb} کیف پول. موجودی جدید: {toman(result.balance)}")
    await notifier.to_user(
        data["user_id"],
        f"💳 {toman(abs(amount))} توسط پشتیبانی {verb} کیف پول شما.\nموجودی فعلی: {toman(result.balance)}",
        K.wallet_home(),
    )
    await _user_card(message, sm, data["user_id"])


@router.callback_query(AdmPanel.filter())
async def panel_block(query: CallbackQuery, callback_data: AdmPanel, sm: SessionMaker, provisioner: Provisioner):
    panel = await panels_service.get_panel(sm, callback_data.id)
    if panel is None:
        await alert(query, T.STALE)
        return
    try:
        await provisioner.set_blocked(panel.id, callback_data.act == "block")
    except PanelError:
        await alert(query, T.PANEL_DOWN)
        return
    await _user_card(query, sm, panel.user_id)


# ---- tickets -------------------------------------------------------------------------------------------


@router.callback_query(AdmNav.filter(F.to == "tickets"))
async def ticket_list(query: CallbackQuery, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    items = await tickets_service.open_tickets(sm)
    await show(query, "🎫 <b>تیکت‌های در انتظار پاسخ</b>" if items else "تیکت بازی وجود ندارد. ✅", AK.tickets(items))


@router.callback_query(AdmTicket.filter(F.act == "show"))
async def ticket_show(query: CallbackQuery, callback_data: AdmTicket, state: FSMContext, sm: SessionMaker) -> None:
    await state.clear()
    ticket = await tickets_service.get_with_messages(sm, callback_data.id)
    if ticket is None:
        await alert(query, T.STALE)
        return
    await show(query, T.ticket_detail(ticket, for_admin=True), AK.ticket_actions(ticket.id, ticket.status == "closed"))


@router.callback_query(AdmTicket.filter(F.act == "reply"))
async def ticket_reply_start(query: CallbackQuery, callback_data: AdmTicket, state: FSMContext) -> None:
    await state.set_state(AdminForm.ticket_reply)
    await state.set_data({"ticket_id": callback_data.id})
    await reply(query, f"پاسخ تیکت #{fa_digits(callback_data.id)} را بنویسید:", AK.cancel_admin())


@router.message(AdminForm.ticket_reply, F.text)
async def ticket_reply(message: Message, state: FSMContext, sm: SessionMaker, notifier: TelegramNotifier) -> None:
    data = await state.get_data()
    await state.clear()
    try:
        ticket = await tickets_service.add_message(
            sm, ticket_id=data["ticket_id"], text=message.text.strip(), admin_id=message.from_user.id
        )
    except tickets_service.TicketError as exc:
        await message.answer(esc(str(exc)), reply_markup=AK.back_menu())
        return
    sent = await notifier.to_user(
        ticket.user_id, T.ticket_reply_notice(ticket.id, message.text.strip()), K.view_ticket(ticket.id)
    )
    note = "" if sent else "\n⚠️ پیام به کاربر نرسید (احتمالاً ربات را مسدود کرده است)."
    await message.answer(f"✅ پاسخ ثبت شد.{note}", reply_markup=AK.ticket_actions(ticket.id))


@router.callback_query(AdmTicket.filter(F.act == "close"))
async def ticket_close(query: CallbackQuery, callback_data: AdmTicket, sm: SessionMaker) -> None:
    ticket = await tickets_service.close(sm, ticket_id=callback_data.id)
    if ticket is None:
        await alert(query, T.STALE)
        return
    await query.answer("تیکت بسته شد.")
    items = await tickets_service.open_tickets(sm)
    await show(query, "🎫 <b>تیکت‌های در انتظار پاسخ</b>" if items else "تیکت بازی وجود ندارد. ✅", AK.tickets(items))


# ---- settings ------------------------------------------------------------------------------------------


def _setting_value(value: Any) -> str:
    if isinstance(value, list):
        return "، ".join(fa_int(v) if isinstance(v, int) else str(v) for v in value) or "—"
    if isinstance(value, int):
        return fa_int(value)
    return str(value) or "—"


async def _settings_text(settings: SettingsService) -> str:
    lines = ["⚙️ <b>تنظیمات</b>"]
    for key, spec in SPECS.items():
        value = _setting_value(await settings.get(key))
        if key == "guide_text":
            value = value[:60] + ("…" if len(value) > 60 else "")
        lines.append(f"• {spec.label}: <code>{esc(value)}</code>")
    return "\n".join(lines)


@router.callback_query(AdmNav.filter(F.to == "settings"))
async def settings_menu(query: CallbackQuery, state: FSMContext, settings: SettingsService) -> None:
    await state.clear()
    await show(query, await _settings_text(settings), AK.settings_list())


@router.callback_query(AdmSet.filter())
async def setting_start(query: CallbackQuery, callback_data: AdmSet, state: FSMContext, settings: SettingsService):
    spec = SPECS.get(callback_data.key)
    if spec is None:
        await alert(query, T.STALE)
        return
    await state.set_state(AdminForm.setting_value)
    await state.set_data({"key": spec.key})
    current = esc(_setting_value(await settings.get(spec.key)))
    await show(query, f"<b>{spec.label}</b>\n{spec.help}\n\nمقدار فعلی: <code>{current[:500]}</code>\n\nمقدار جدید را بفرستید:", AK.cancel_admin())


@router.message(AdminForm.setting_value, F.text)
async def setting_value(message: Message, state: FSMContext, settings: SettingsService) -> None:
    data = await state.get_data()
    try:
        await settings.set_raw(data["key"], message.text)
    except ValueError as exc:
        await message.answer(f"❌ {esc(str(exc))}", reply_markup=AK.cancel_admin())
        return
    await state.clear()
    await message.answer("✅ ذخیره شد.\n\n" + await _settings_text(settings), reply_markup=AK.settings_list())


@router.message(AdminForm.plan_value)
@router.message(AdminForm.plan_price)
@router.message(AdminForm.reject_reason)
@router.message(AdminForm.balance_amount)
@router.message(AdminForm.balance_note)
@router.message(AdminForm.ticket_reply)
@router.message(AdminForm.setting_value)
async def admin_form_not_text(message: Message) -> None:
    await message.answer(T.SEND_TEXT_ONLY, reply_markup=AK.cancel_admin())


@router.message(AdminForm.plan_confirm)
async def plan_confirm_waiting(message: Message) -> None:
    await message.answer("برای ذخیره، دکمهٔ «ذخیره» را بزنید یا انصراف دهید.", reply_markup=AK.plan_save())
