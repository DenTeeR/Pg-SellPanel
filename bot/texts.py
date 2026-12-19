"""Every Persian text the bot shows, in one place, so wording and branding change here only."""

from __future__ import annotations

from datetime import datetime

from bot.db.models import (
    LedgerEntry,
    Order,
    OrderStatus,
    OrderType,
    Panel,
    PanelStatus,
    Plan,
    PlanKind,
    Ticket,
    TicketStatus,
)
from bot.pasarguard import PanelAdmin
from bot.services.tickets import CATEGORIES
from bot.utils import bytes_text, esc, fa_digits, fa_int, gb_text, jalali_date, toman, utcnow

KIND_LABEL = {
    PlanKind.volume: "📦 حجمی",
    PlanKind.volume_time: "⏳ حجمی زمان‌دار",
    PlanKind.volume_users: "👥 حجمی با سقف کاربر",
    PlanKind.users_time: "♾ حجم نامحدود",
}
KIND_HELP = {
    PlanKind.volume: "حجم مشخص، بدون محدودیت زمان و تعداد کاربر.",
    PlanKind.volume_time: "حجم و مدت مشخص، بدون محدودیت تعداد کاربر.",
    PlanKind.volume_users: "حجم و سقف تعداد کاربر مشخص، بدون محدودیت زمان.",
    PlanKind.users_time: "حجم نامحدود، با سقف تعداد کاربر و مدت مشخص.",
}
ORDER_STATUS = {
    OrderStatus.draft: "پیش‌فاکتور",
    OrderStatus.paid: "پرداخت‌شده، در صف ساخت",
    OrderStatus.provisioning: "در حال ساخت",
    OrderStatus.delivered: "✅ تحویل‌شده",
    OrderStatus.failed: "⏳ در حال پیگیری",
    OrderStatus.refunded: "↩️ وجه برگشت داده شد",
    OrderStatus.cancelled: "لغوشده",
    OrderStatus.expired: "منقضی",
}
PANEL_STATUS = {PanelStatus.active: "🟢 فعال", PanelStatus.expired: "🔴 منقضی", PanelStatus.blocked: "⛔ مسدود"}
LIVE_STATUS = {"active": "🟢 فعال", "limited": "🟠 حجم تمام شده", "disabled": "🔴 غیرفعال"}
TICKET_STATUS = {TicketStatus.open: "🟡 در انتظار پاسخ", TicketStatus.answered: "🟢 پاسخ داده شد", TicketStatus.closed: "⚪ بسته"}
LEDGER_KIND = {"topup": "شارژ کیف پول", "purchase": "خرید", "refund": "بازگشت وجه", "adjust": "اصلاح توسط مدیر"}

# ---- buttons -------------------------------------------------------------------------------------------
BTN_BUY = "🛒 خرید پنل"
BTN_PANELS = "🧩 پنل‌های من"
BTN_WALLET = "💳 کیف پول"
BTN_ORDERS = "🧾 سفارش‌های من"
BTN_ACCOUNT = "👤 حساب کاربری"
BTN_SUPPORT = "🎧 پشتیبانی"
BTN_GUIDE = "📚 راهنما"
BTN_HOME = "🏠 منوی اصلی"
BTN_BACK = "🔙 بازگشت"
BTN_CANCEL = "❌ انصراف"

# ---- general -------------------------------------------------------------------------------------------
CANCELLED = "لغو شد."
BANNED = "دسترسی شما به ربات مسدود شده است. برای پیگیری با پشتیبانی تماس بگیرید."
UNKNOWN = "متوجه نشدم. از منوی زیر انتخاب کنید."
STALE = "این دکمه دیگر معتبر نیست."
PANEL_DOWN = "ارتباط با سرور پنل برقرار نشد. لطفاً چند دقیقه دیگر دوباره امتحان کنید."
INVALID_NUMBER = "لطفاً فقط یک عدد صحیح مثبت بفرستید، مثلاً ۱۵۰."


def main_menu(brand: str, name: str) -> str:
    return f"سلام {esc(name)} 👋\nبه ربات <b>{esc(brand)}</b> خوش آمدید.\nاز منوی زیر انتخاب کنید."


def join_required(channels: list[tuple[str, str | None]]) -> str:
    lines = ["برای استفاده از ربات، ابتدا عضو کانال زیر شوید و سپس «عضو شدم» را بزنید:"]
    for title, _link in channels:
        lines.append(f"• {esc(title)}")
    return "\n".join(lines)


NOT_JOINED_YET = "هنوز عضویت شما تأیید نشده است. پس از عضویت دوباره امتحان کنید."

# ---- buying --------------------------------------------------------------------------------------------
NO_PLANS = "در حال حاضر تعرفه فعالی برای فروش وجود ندارد."
CHOOSE_KIND = "نوع پنل را انتخاب کنید:"


def kind_header(kind: PlanKind, renewing: str | None = None) -> str:
    head = f"<b>{KIND_LABEL[kind]}</b>\n{KIND_HELP[kind]}"
    if renewing:
        head = f"🔄 تمدید پنل <code>{esc(renewing)}</code>\n\n" + head
    return head + "\n\nتعرفه را انتخاب کنید:"


def plan_button(plan: Plan) -> str:
    if plan.is_custom_volume:
        return f"{plan.title} · هر گیگ {fa_int(plan.price_per_gb or 0)} تومان"
    return f"{plan.title} · {fa_int(plan.price)} تومان"


def ask_gb(plan: Plan) -> str:
    text = (
        f"<b>{esc(plan.title)}</b>\n"
        f"قیمت هر گیگابایت: {toman(plan.price_per_gb or 0)}\n"
        f"حجم مجاز: {fa_int(plan.min_gb or 1)} تا {fa_int(plan.max_gb or 0)} گیگابایت\n"
    )
    if plan.price:
        text += f"مبلغ ثابت: {toman(plan.price)}\n"
    return text + "\nحجم موردنظر را به گیگابایت بفرستید:"


def _limits(kind: PlanKind, data_gb: int | None, days: int | None, users: int | None) -> list[str]:
    return [
        f"حجم: {gb_text(data_gb) if kind.has_volume else 'نامحدود'}",
        f"مدت: {fa_int(days) + ' روز' if kind.has_time and days else 'بدون محدودیت زمان'}",
        f"سقف کاربر: {fa_int(users) if kind.has_users and users else 'نامحدود'}",
    ]


def invoice(order: Order, balance: int, panel_username: str | None = None) -> str:
    kind = order.plan_kind
    lines = [f"🧾 <b>پیش‌فاکتور #{fa_digits(order.id)}</b>"]
    if order.type == OrderType.renew:
        lines.append(f"تمدید پنل: <code>{esc(panel_username or '')}</code>")
    lines += [f"نوع: {KIND_LABEL[kind]}", f"تعرفه: {esc(order.title)}"]
    lines += _limits(kind, order.data_gb, order.duration_days, order.max_users)
    lines += ["", f"مبلغ: <b>{toman(order.price)}</b>", f"موجودی کیف پول: {toman(balance)}"]
    if balance >= order.price:
        lines.append(f"موجودی پس از خرید: {toman(balance - order.price)}")
        lines.append("\nبا تأیید، مبلغ از کیف پول کسر می‌شود.")
    else:
        lines.append(f"کسری: <b>{toman(order.price - balance)}</b>")
        lines.append("\nموجودی کافی نیست. می‌توانید کسری را شارژ کنید.")
    if order.type == OrderType.renew:
        lines.append("\nقانون تمدید: حجم به حجم فعلی اضافه می‌شود و زمان از تاریخ پایان فعلی (یا از امروز اگر گذشته باشد) ادامه پیدا می‌کند.")
    return "\n".join(lines)


def paid(order: Order, balance: int) -> str:
    return (
        f"✅ پرداخت سفارش #{fa_digits(order.id)} انجام شد.\n"
        f"موجودی فعلی: {toman(balance)}\n\n"
        "⏳ پنل شما در حال آماده‌سازی است و اطلاعات آن تا چند لحظه دیگر برایتان ارسال می‌شود."
    )


def order_not_payable(order: Order) -> str:
    return f"سفارش #{fa_digits(order.id)} در وضعیت «{ORDER_STATUS[OrderStatus(order.status)]}» است."


ORDER_EXPIRED = "مهلت این پیش‌فاکتور تمام شده است. لطفاً دوباره خرید کنید."
PLAN_INACTIVE = "این تعرفه دیگر فعال نیست. لطفاً تعرفه دیگری انتخاب کنید."
DRAFT_CANCELLED = "پیش‌فاکتور لغو شد."


def delivered_new(panel: Panel, login_url: str, password: str | None) -> str:
    text = (
        "🎉 <b>پنل نمایندگی شما آماده است</b>\n\n"
        f"🌐 آدرس ورود: {esc(login_url)}\n"
        f"👤 نام کاربری: <code>{esc(panel.panel_username)}</code>\n"
    )
    if password:
        text += f"🔑 رمز عبور: <code>{esc(password)}</code>\n\n⚠️ رمز فقط همین یک بار نمایش داده می‌شود. آن را جای امنی نگه دارید. اگر گم شد، از «پنل‌های من» رمز جدید بسازید."
    return text + "\n\n" + panel_limits(panel)


def delivered_renew(panel: Panel) -> str:
    return f"✅ تمدید پنل <code>{esc(panel.panel_username)}</code> انجام شد.\n\n" + panel_limits(panel)


def panel_limits(panel: Panel) -> str:
    kind = panel.plan_kind
    lines = [
        f"نوع: {KIND_LABEL[kind]}",
        f"سقف حجم: {bytes_text(panel.data_limit_bytes) if kind.has_volume else 'نامحدود'}",
        f"سقف کاربر: {fa_int(panel.max_users) if panel.max_users else 'نامحدود'}",
        f"پایان اعتبار: {_expiry(panel.expires_at)}",
    ]
    return "\n".join(lines)


def _expiry(moment: datetime | None) -> str:
    if moment is None:
        return "بدون محدودیت زمان"
    days = (moment - utcnow()).total_seconds() / 86400
    if days <= 0:
        return f"{jalali_date(moment)} (گذشته)"
    return f"{jalali_date(moment)} ({fa_digits(max(1, int(days + 0.999)))} روز مانده)"


def stalled_user(order: Order) -> str:
    return (
        f"⏳ آماده‌سازی سفارش #{fa_digits(order.id)} با تأخیر مواجه شده است.\n"
        "همکاران ما در حال پیگیری هستند و نتیجه به شما اطلاع داده می‌شود. مبلغ پرداختی شما محفوظ است."
    )


def panel_expired(panel: Panel) -> str:
    return f"🔴 اعتبار زمانی پنل <code>{esc(panel.panel_username)}</code> تمام شد و پنل غیرفعال شد.\nبرای فعال‌سازی دوباره، آن را تمدید کنید."


def expiry_reminder(panel: Panel) -> str:
    return f"⏳ تا پایان اعتبار پنل <code>{esc(panel.panel_username)}</code> زمان کمی مانده است.\nپایان اعتبار: {_expiry(panel.expires_at)}"


# ---- wallet --------------------------------------------------------------------------------------------


def wallet(balance: int) -> str:
    return f"💳 <b>کیف پول</b>\nموجودی: <b>{toman(balance)}</b>\n\nمبلغ شارژ را انتخاب کنید:"


def ask_amount(min_amount: int, max_amount: int) -> str:
    return f"مبلغ شارژ را به تومان بفرستید (از {fa_int(min_amount)} تا {fa_int(max_amount)}):"


TOPUP_UNAVAILABLE = "شارژ کیف پول موقتاً در دسترس نیست. لطفاً بعداً امتحان کنید یا با پشتیبانی تماس بگیرید."


def card_instructions(topup_id: int, amount: int, card: str, holder: str, bank: str) -> str:
    grouped = "-".join(card[i : i + 4] for i in range(0, len(card), 4))
    bank_line = f"\nبانک: {esc(bank)}" if bank else ""
    return (
        f"💳 <b>درخواست شارژ #{fa_digits(topup_id)}</b>\n\n"
        f"لطفاً دقیقاً مبلغ <b>{toman(amount)}</b> را به کارت زیر واریز کنید:\n\n"
        f"<code>{grouped}</code>\n"
        f"به نام: {esc(holder)}{bank_line}\n\n"
        "سپس <b>تصویر رسید</b> را همین‌جا بفرستید. پس از بررسی، کیف پول شما شارژ می‌شود.\n"
        "این درخواست تا ۲۴ ساعت معتبر است."
    )


RECEIPT_SAVED = "✅ رسید شما ثبت شد و پس از بررسی، نتیجه به شما اطلاع داده می‌شود."
NO_OPEN_TOPUP = "درخواست شارژ بازی ندارید. برای شارژ، از «کیف پول» مبلغ را انتخاب کنید و بعد رسید را بفرستید."
SEND_RECEIPT_IMAGE = "لطفاً تصویر رسید را به شکل عکس بفرستید."


def topup_approved(amount: int, balance: int) -> str:
    return f"✅ کیف پول شما {toman(amount)} شارژ شد.\nموجودی فعلی: <b>{toman(balance)}</b>"


def topup_rejected(topup_id: int, reason: str | None) -> str:
    text = f"❌ رسید درخواست شارژ #{fa_digits(topup_id)} تأیید نشد."
    if reason:
        text += f"\nتوضیح: {esc(reason)}"
    return text + "\nدر صورت نیاز با پشتیبانی تماس بگیرید."


def ledger_history(entries: list[LedgerEntry]) -> str:
    if not entries:
        return "هنوز تراکنشی ندارید."
    lines = ["<b>آخرین تراکنش‌ها</b>"]
    for entry in entries:
        sign = "➕" if entry.amount > 0 else "➖"
        lines.append(
            f"{sign} {toman(abs(entry.amount))} · {LEDGER_KIND.get(entry.kind, entry.kind)} · {jalali_date(entry.created_at)}"
        )
    return "\n".join(lines)


# ---- panels, orders, account ---------------------------------------------------------------------------
NO_PANELS = "هنوز پنلی ندارید."
MY_PANELS = "🧩 <b>پنل‌های من</b>\nپنل موردنظر را انتخاب کنید:"


def panel_button(panel: Panel) -> str:
    return f"{PANEL_STATUS[PanelStatus(panel.status)].split()[0]} {panel.panel_username} · {KIND_LABEL[panel.plan_kind]}"


def panel_detail(panel: Panel, live: PanelAdmin | None, login_url: str) -> str:
    lines = [
        f"🧩 <b>پنل <code>{esc(panel.panel_username)}</code></b>",
        f"وضعیت: {PANEL_STATUS[PanelStatus(panel.status)]}",
        f"🌐 آدرس ورود: {esc(login_url)}",
        "",
        panel_limits(panel),
    ]
    if live is None:
        lines += ["", "⚠️ اطلاعات مصرف فعلاً از سرور دریافت نشد."]
    else:
        lines += ["", f"وضعیت روی سرور: {LIVE_STATUS.get(live.status, live.status)}"]
        if panel.plan_kind.has_volume:
            lines.append(f"مصرف: {bytes_text(live.used_traffic)} از {bytes_text(live.data_limit)}")
        else:
            lines.append(f"مصرف: {bytes_text(live.used_traffic)}")
        users = f" از {fa_int(live.max_users)}" if live.max_users else ""
        lines.append(f"تعداد کاربران: {fa_int(live.total_users)}{users}")
    return "\n".join(lines)


NEW_PASSWORD_CONFIRM = "با ساخت رمز جدید، رمز فعلی پنل از کار می‌افتد. ادامه می‌دهید؟"


def new_password(panel: Panel, password: str) -> str:
    return (
        f"🔑 رمز جدید پنل <code>{esc(panel.panel_username)}</code>:\n<code>{esc(password)}</code>\n\n"
        "این رمز فقط همین یک بار نمایش داده می‌شود."
    )


PANEL_BLOCKED = "این پنل مسدود است. برای پیگیری با پشتیبانی تماس بگیرید."


def orders_list(orders: list[Order]) -> str:
    if not orders:
        return "هنوز سفارشی ثبت نکرده‌اید."
    lines = ["🧾 <b>سفارش‌های اخیر</b>"]
    for order in orders:
        kind = "تمدید" if order.type == OrderType.renew else "خرید"
        lines.append(
            f"#{fa_digits(order.id)} · {kind} {esc(order.title)} · {toman(order.price)} · "
            f"{ORDER_STATUS[OrderStatus(order.status)]} · {jalali_date(order.created_at)}"
        )
    return "\n".join(lines)


def account(user_id: int, name: str, balance: int, orders: int, panels: int, joined: datetime) -> str:
    return (
        "👤 <b>حساب کاربری</b>\n"
        f"شناسه: <code>{user_id}</code>\n"
        f"نام: {esc(name)}\n"
        f"موجودی: {toman(balance)}\n"
        f"سفارش‌های تحویل‌شده: {fa_int(orders)}\n"
        f"پنل‌های فعال: {fa_int(panels)}\n"
        f"عضویت از: {jalali_date(joined)}"
    )


# ---- support -------------------------------------------------------------------------------------------
SUPPORT_MENU = "🎧 <b>پشتیبانی</b>\nدرخواست جدید ثبت کنید یا تیکت‌های قبلی را ببینید."
CHOOSE_CATEGORY = "موضوع درخواست را انتخاب کنید:"
ASK_SUBJECT = "یک عنوان کوتاه برای درخواست بنویسید (حداکثر ۸۰ نویسه):"
ASK_TICKET_TEXT = "شرح درخواست را بنویسید (حداکثر ۲۰۰۰ نویسه):"
ASK_REPLY = "پیام خود را بنویسید:"
SEND_TEXT_ONLY = "لطفاً متن بفرستید."
NO_TICKETS = "هنوز تیکتی ندارید."
TICKET_SENT = "✅ درخواست شما ثبت شد. پاسخ پشتیبانی در همین ربات برایتان ارسال می‌شود."
REPLY_SENT = "✅ پیام شما ارسال شد."
TICKET_CLOSED = "تیکت بسته شد."


def ticket_preview(category: str, subject: str, text: str) -> str:
    return (
        "پیش‌نمایش درخواست:\n\n"
        f"موضوع: {CATEGORIES[category]}\n"
        f"عنوان: {esc(subject)}\n\n"
        f"{esc(text)}\n\n"
        "ارسال شود؟"
    )


def ticket_button(ticket: Ticket) -> str:
    return f"{TICKET_STATUS[TicketStatus(ticket.status)].split()[0]} #{ticket.id} · {ticket.subject[:30]}"


def ticket_detail(ticket: Ticket, *, for_admin: bool = False) -> str:
    lines = [
        f"🎫 <b>تیکت #{fa_digits(ticket.id)}</b> · {CATEGORIES.get(ticket.category, ticket.category)}",
        f"عنوان: {esc(ticket.subject)}",
        f"وضعیت: {TICKET_STATUS[TicketStatus(ticket.status)]}",
    ]
    if for_admin:
        lines.insert(1, f"کاربر: <code>{ticket.user_id}</code>")
    for message in ticket.messages[-10:]:
        who = "🎧 پشتیبانی" if message.from_admin else ("👤 کاربر" if for_admin else "👤 شما")
        lines += ["", f"<b>{who}</b> · {jalali_date(message.created_at, with_time=True)}", esc(message.text)]
    return "\n".join(lines)[:4000]


def ticket_reply_notice(ticket_id: int, text: str) -> str:
    return f"📩 <b>پاسخ پشتیبانی به تیکت #{fa_digits(ticket_id)}</b>\n\n{esc(text)}"
