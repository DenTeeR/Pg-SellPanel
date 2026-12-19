"""End-to-end flows through the real dispatcher, handlers and services, with fake Telegram and PasarGuard."""

from __future__ import annotations

import asyncio

import pytest
from aiogram.fsm.storage.memory import MemoryStorage

from bot.app import build_dispatcher
from bot.config import Config
from bot.db.models import Plan, PlanKind, User
from bot.notifier import TelegramNotifier
from bot.services import plans
from bot.services.plans import PlanDraft
from bot.services.provisioning import Provisioner
from bot.services.settings import SettingsService
from bot.utils import GIB
from tests.fakes import FakePanel
from tests.telegram import FakeSession, callback_update, make_bot, photo_update, text_update

ADMIN = 900
USER = 1001


CFG = Config(
    bot_token="42:TEST",
    admin_ids=[ADMIN],
    database_url="unused",
    pasarguard_url="https://panel.example.com",
    pasarguard_api_key="k",
    pasarguard_role_id=7,
    brand_name="تست",
)


@pytest.fixture(scope="session")
def dispatcher():
    # Routers can join one dispatcher only, so the tests share one and swap its dependencies per test.
    return build_dispatcher(
        cfg=CFG, sm=None, storage=MemoryStorage(), settings=None, provisioner=None, notifier=None
    )


class Harness:
    def __init__(self, dp, sm, panel: FakePanel):
        self.sm = sm
        self.panel = panel
        self.session = FakeSession()
        self.bot = make_bot(self.session)
        self.cfg = CFG
        self.settings = SettingsService(sm)
        self.notifier = TelegramNotifier(self.bot, self.cfg)
        self.provisioner = Provisioner(sm, panel, self.notifier, role_id=7, max_attempts=3)
        dp.workflow_data.update(
            sm=sm, settings=self.settings, provisioner=self.provisioner, notifier=self.notifier
        )
        dp.fsm.storage = MemoryStorage()
        dp["membership"].reset()
        self.dp = dp

    async def text(self, user_id: int, text: str):
        await self.dp.feed_update(self.bot, text_update(user_id, text))
        return self.session.last(user_id)

    async def photo(self, user_id: int, unique: str = "receipt-1"):
        await self.dp.feed_update(self.bot, photo_update(user_id, unique))
        return self.session.last(user_id)

    async def press(self, user_id: int, data: str, on=None):
        await self.dp.feed_update(self.bot, callback_update(user_id, data, on))
        return self.session.last(user_id)

    async def press_label(self, user_id: int, label: str, on=None):
        on = on or self.session.last(user_id)
        return await self.press(user_id, on.data_for(label), on)

    async def settle(self) -> None:
        """Let background provisioning tasks finish."""
        for _ in range(50):
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and "process" in repr(t.get_coro())]
            if not pending:
                return
            await asyncio.sleep(0.02)

    async def balance(self, user_id: int) -> int:
        async with self.sm() as session:
            return (await session.get(User, user_id)).balance


@pytest.fixture
async def h(dispatcher, sm, panel_api) -> Harness:
    harness = Harness(dispatcher, sm, panel_api)
    await harness.settings.set("card_number", "6037997712345678")
    await harness.settings.set("card_holder", "علی رضایی")
    return harness


async def test_start_shows_menu(h):
    sent = await h.text(USER, "/start")
    assert "خوش آمدید" in sent.text
    assert any("خرید پنل" in label for label, _ in sent.buttons())


async def test_membership_gate(h):
    await h.settings.set("required_channels", ["@mychannel"])
    sent = await h.text(USER, "/start")
    assert "عضو کانال" in sent.text
    await h.press_label(USER, "عضو شدم", sent)
    assert "هنوز عضویت" in h.session.last_alert()
    h.session.members[USER] = True
    sent = await h.press_label(USER, "عضو شدم", sent)
    assert "خوش آمدید" in sent.text


async def test_membership_errors_let_users_in_and_alert_admin(h):
    await h.settings.set("required_channels", ["@mychannel"])
    h.session.member_error = True
    sent = await h.text(USER, "/start")
    assert "خوش آمدید" in sent.text
    assert "ادمین" in h.session.last(ADMIN).text


async def test_full_purchase_with_card_to_card(h):
    plan = await plans.create_plan(
        h.sm, PlanDraft(PlanKind.volume, "حجمی دلخواه", price=0, price_per_gb=2500, min_gb=100, max_gb=5000)
    )
    await h.text(USER, "/start")
    await h.press_label(USER, "خرید پنل")
    await h.press_label(USER, "حجمی")
    sent = await h.press_label(USER, "حجمی دلخواه")
    assert "به گیگابایت" in sent.text

    assert "حداقل حجم" in (await h.text(USER, "۹۹")).text
    assert "عدد صحیح" in (await h.text(USER, "100.5")).text
    invoice = await h.text(USER, "۱۰۰")
    assert "۲۵۰٬۰۰۰ تومان" in invoice.text and "کسری" in invoice.text

    instructions = await h.press_label(USER, "شارژ مابه‌التفاوت", invoice)
    assert "6037-9977-1234-5678" in instructions.text and "۲۵۰٬۰۰۰" in instructions.text

    saved = await h.photo(USER)
    assert "رسید شما ثبت شد" in saved.text
    review = h.session.last(ADMIN)
    assert review.kind == "photo" and "۲۵۰٬۰۰۰" in review.text

    await h.press_label(ADMIN, "تأیید", review)
    assert "✅ تأیید شد" in h.session.last(ADMIN).text
    approved = h.session.last(USER)
    assert "شارژ شد" in approved.text
    assert await h.balance(USER) == 250_000

    # A second admin tap changes nothing.
    await h.press_label(ADMIN, "تأیید", review)
    assert "قبلاً بررسی" in h.session.last_alert()
    assert await h.balance(USER) == 250_000

    invoice = await h.press_label(USER, "ادامهٔ خرید", approved)
    paid = await h.press_label(USER, "تأیید و پرداخت", invoice)
    assert "پرداخت سفارش" in paid.text
    await h.settle()
    delivered = h.session.last(USER)
    assert "آماده است" in delivered.text
    admin = next(iter(h.panel.admins.values()))
    assert admin.username in delivered.text and admin.password in delivered.text
    assert admin.data_limit == 100 * GIB and admin.max_users is None
    assert await h.balance(USER) == 0

    # Pressing pay again on the old invoice does not charge twice.
    await h.press_label(USER, "تأیید و پرداخت", invoice)
    assert "وضعیت" in h.session.last(USER).text
    assert await h.balance(USER) == 0


async def give_balance(h, amount: int) -> None:
    async with h.sm.begin() as session:
        user = await session.get(User, USER)
        user.balance = amount


async def buy_fixed(h, kind: PlanKind, **fields) -> Plan:
    plan = await plans.create_plan(h.sm, PlanDraft(kind, "پلن", **fields))
    await h.text(USER, "/start")
    await h.press_label(USER, "خرید پنل")
    await h.press_label(USER, {PlanKind.users_time: "نامحدود", PlanKind.volume_users: "سقف کاربر"}.get(kind, "حجمی"))
    invoice = await h.press_label(USER, "پلن")
    await h.press_label(USER, "تأیید و پرداخت", invoice)
    await h.settle()
    return plan


async def test_panels_password_and_renewal(h):
    await h.text(USER, "/start")
    await give_balance(h, 1_000_000)
    plan = await buy_fixed(h, PlanKind.users_time, duration_days=30, max_users=20, price=400_000)
    admin = next(iter(h.panel.admins.values()))
    assert (admin.data_limit, admin.max_users) == (None, 20)
    admin.used_traffic = 3 * GIB
    admin.total_users = 4

    await h.press(USER, "n:panels")
    detail = await h.press_label(USER, admin.username)
    assert "تعداد کاربران: ۴ از ۲۰" in detail.text and "روز مانده" in detail.text

    confirm = await h.press_label(USER, "رمز جدید", detail)
    assert "از کار می‌افتد" in confirm.text
    old_password = admin.password
    sent = await h.press_label(USER, "بله", confirm)
    assert admin.password != old_password and admin.password in sent.text

    detail = await h.press_label(USER, "تمدید", h.session.to(USER)[-2])
    invoice = await h.press_label(USER, "پلن", detail)
    assert "تمدید پنل" in invoice.text
    await h.press_label(USER, "تأیید و پرداخت", invoice)
    await h.settle()
    assert "تمدید پنل" in h.session.last(USER).text
    assert await h.balance(USER) == 200_000


async def test_cancel_clears_form(h):
    await plans.create_plan(h.sm, PlanDraft(PlanKind.volume, "دلخواه", price=0, price_per_gb=2500, min_gb=100, max_gb=500))
    await h.text(USER, "/start")
    await h.press_label(USER, "خرید پنل")
    await h.press_label(USER, "حجمی")
    form = await h.press_label(USER, "دلخواه")
    await h.press_label(USER, "انصراف", form)
    sent = await h.text(USER, "100")
    assert "متوجه نشدم" in sent.text  # the form is gone, so no invoice
    await h.press_label(USER, "خرید پنل", sent)
    await h.press_label(USER, "حجمی")
    await h.press_label(USER, "دلخواه")
    assert "خوش آمدید" in (await h.text(USER, "/cancel")).text


async def test_receipt_without_request_and_rejection(h):
    await h.text(USER, "/start")
    assert "درخواست شارژ بازی ندارید" in (await h.photo(USER)).text
    await h.press(USER, "n:wallet")
    instructions = await h.press_label(USER, "۵۰۰٬۰۰۰")
    assert "۵۰۰٬۰۰۰ تومان" in instructions.text
    await h.photo(USER, "img-a")
    review = h.session.last(ADMIN)
    prompt = await h.press_label(ADMIN, "رد", review)
    assert "دلیل رد" in prompt.text
    await h.text(ADMIN, "مبلغ واریزی مطابقت ندارد")
    assert "مطابقت ندارد" in h.session.last(USER).text
    assert await h.balance(USER) == 0

    # The same image again is flagged to admins.
    await h.press(USER, "n:wallet")
    await h.press_label(USER, "۵۰۰٬۰۰۰")
    await h.photo(USER, "img-a")
    assert "قبلاً برای درخواست" in h.session.last(ADMIN).text


async def test_custom_topup_amount_limits(h):
    await h.text(USER, "/start")
    await h.press(USER, "n:wallet")
    await h.press_label(USER, "مبلغ دلخواه")
    assert "از ۲۵۰٬۰۰۰" in (await h.text(USER, "1000")).text
    assert "۳۰۰٬۰۰۰ تومان" in (await h.text(USER, "۳۰۰,۰۰۰")).text


async def test_ticket_round_trip(h):
    await h.text(USER, "/start")
    await h.press(USER, "n:support")
    await h.press_label(USER, "درخواست جدید")
    await h.press_label(USER, "مشکل فنی")
    await h.text(USER, "اتصال قطع است")
    preview = await h.text(USER, "از دیشب کاربران وصل نمی‌شوند")
    assert "پیش‌نمایش" in preview.text
    sent = await h.press_label(USER, "ارسال", preview)
    assert "ثبت شد" in sent.text
    await h.press_label(USER, "ارسال", preview)  # second tap: no second ticket
    alert = h.session.last_alert()
    assert alert and "معتبر" in alert

    notice = h.session.last(ADMIN)
    assert "تیکت جدید" in notice.text
    await h.press_label(ADMIN, "پاسخ", notice)
    await h.text(ADMIN, "در حال بررسی هستیم")
    answer = h.session.last(USER)
    assert "در حال بررسی هستیم" in answer.text
    detail = await h.press_label(USER, "مشاهده تیکت", answer)
    assert "پاسخ داده شد" in detail.text


async def test_admin_plan_wizard_and_settings(h):
    await h.text(ADMIN, "/admin")
    await h.press(ADMIN, "an:plans")
    await h.press_label(ADMIN, "افزودن تعرفه")
    await h.press_label(ADMIN, "سقف کاربر")
    await h.text(ADMIN, "۲۰۰ گیگ ۵۰ کاربر")
    await h.text(ADMIN, "200")
    await h.text(ADMIN, "50")
    preview = await h.text(ADMIN, "600,000")
    assert "پیش‌نمایش" in preview.text and "سقف کاربر: ۵۰" in preview.text
    saved = await h.press_label(ADMIN, "ذخیره", preview)
    assert "ذخیره شد" in saved.text
    [plan] = await plans.list_plans(h.sm)
    assert (plan.kind, plan.data_gb, plan.max_users, plan.duration_days, plan.price) == (
        "volume_users", 200, 50, None, 600_000
    )

    await h.press(ADMIN, "an:settings")
    await h.press_label(ADMIN, "حداقل شارژ")
    assert "❌" in (await h.text(ADMIN, "abc")).text
    assert "ذخیره شد" in (await h.text(ADMIN, "100000")).text
    assert await h.settings.get("topup_min") == 100_000


async def test_admin_manual_balance_is_applied_once(h):
    await h.text(USER, "/start")
    await h.text(ADMIN, "/admin")
    await h.press(ADMIN, "an:user")
    card = await h.text(ADMIN, str(USER))
    assert "موجودی" in card.text
    await h.press_label(ADMIN, "شارژ دستی", card)
    await h.text(ADMIN, "70000")
    await h.text(ADMIN, "جبران قطعی")
    await h.text(ADMIN, "جبران قطعی")  # resent: the form is already closed
    assert await h.balance(USER) == 70_000
    assert "۷۰٬۰۰۰" in h.session.last(USER).text

    assert "متوجه نشدم" in h.session.last(ADMIN).text
    card = h.session.last_with(ADMIN, "کسر دستی")
    await h.press_label(ADMIN, "کسر دستی", card)
    await h.text(ADMIN, "100000")
    sent = await h.text(ADMIN, "اصلاح")
    assert "کافی نیست" in sent.text
    assert await h.balance(USER) == 70_000


async def test_non_admin_cannot_open_admin(h):
    sent = await h.text(USER, "/admin")
    assert "متوجه نشدم" in sent.text
    await h.press(USER, "an:plans")
    assert h.session.last_alert() == "این دکمه دیگر معتبر نیست."


async def test_banned_user_is_stopped(h):
    await h.text(USER, "/start")
    async with h.sm.begin() as session:
        (await session.get(User, USER)).is_banned = True
    assert "مسدود" in (await h.text(USER, "/start")).text


async def test_failed_delivery_admin_retry_and_refund(h):
    await h.text(USER, "/start")
    await give_balance(h, 300_000)
    from tests.fakes import lost_response

    h.panel.fail_before.extend([lost_response()] * 10)
    await buy_fixed(h, PlanKind.volume, data_gb=100, price=250_000)
    await h.text(ADMIN, "/admin")
    listing = await h.press(ADMIN, "an:orders")
    detail = await h.press_label(ADMIN, "#1", listing)
    assert "ReadTimeout" in detail.text
    confirm = await h.press_label(ADMIN, "بازگشت وجه", detail)
    done = await h.press_label(ADMIN, "بله", confirm)
    assert "برگشت داده شد" in done.text
    assert "دستی حذف کنید" in done.text  # the panel was unreachable, so the admin is told to check it
    assert await h.balance(USER) == 300_000
    assert "به کیف پول شما برگشت" in h.session.last(USER).text
