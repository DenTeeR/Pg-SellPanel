import re
from dataclasses import dataclass, field
from uuid import uuid4

from .panel import RemoteError
from .service import GB, DAY, MAX_EXPIRY, MAX_SQL_INTEGER, Plan, plan_fields
from .views import PAGE_SIZE, button, home, order_amount, order_title, page_row, panel_summary


PLAN_FIELDS = {
    "title": "نام نمایشی",
    "price": "مبلغ",
    "currency": "کد ارز",
    "days": "مدت به روز",
    "seats": "تعداد حساب",
    "gb": "حجم به گیگابایت",
}
PLAN_STATES = {"active": "در حال فروش", "inactive": "فروش متوقف", "archived": "بایگانی‌شده"}
ORDER_STATES = {
    "all": "همه", "unpaid": "در انتظار پرداخت", "pending": "در انتظار اعمال",
    "done": "انجام‌شده", "cancelled": "لغو‌شده",
}
ADMIN_HOME = [button("منوی مدیر", "a:home")]


@dataclass
class PlanDraft:
    kind: str
    code: str = field(default_factory=lambda: f"p_{uuid4().hex[:14]}")
    values: dict = field(default_factory=dict)

    @property
    def fields(self):
        return plan_fields(self.kind)

    def plan(self):
        return Plan(code=self.code, kind=self.kind, **self.values)


def parse_value(name, text):
    if name == "title":
        if not text or len(text) > 100 or "\n" in text:
            raise ValueError("Invalid plan title")
        return text
    if name == "currency":
        if not re.fullmatch(r"[A-Za-z]{3}", text):
            raise ValueError("Invalid currency")
        return text.upper()
    if not text.isdecimal() or len(text) > 19:
        raise ValueError("Expected an integer")
    value = int(text)
    lower = 0 if name == "price" else 1
    upper = {"days": MAX_EXPIRY // DAY, "gb": MAX_SQL_INTEGER // GB}.get(name, MAX_SQL_INTEGER)
    if not lower <= value <= upper:
        raise ValueError("Number out of range")
    return value


def order_state(order):
    if order["cancelled_at"] is not None:
        return "cancelled"
    if order["paid_at"] is None:
        return "unpaid"
    return "done" if order["applied_at"] is not None else "pending"


def page_number(text):
    if text.isascii() and text.isdecimal() and len(text) <= 8:
        return int(text)
    raise LookupError("شمارهٔ صفحه معتبر نیست.")


class AdminMenu:
    def __init__(self, telegram, shop):
        self.telegram = telegram
        self.shop = shop
        self.sessions = {}

    def clear(self, owner):
        self.sessions.pop(owner, None)

    def dashboard(self, owner):
        self.clear(owner)
        totals = self.shop.summary()
        self.telegram.send(owner, (
            f"منوی مدیر\nمشتریان {totals['customers']} · پنل‌ها {totals['panels']}\n"
            f"سفارش‌ها {totals['orders']} · منتظر اعمال {totals['pending']}\n"
            "بخش موردنظر رو انتخاب کن."
        ), [
            [button("مدیریت پلن‌ها", "a:plans:live:0"), button("سفارش‌ها", "a:orders:all:0")],
            [button("پنل‌ها", "a:panels:0"), button("مشتری‌ها", "a:customers:0")],
            home(),
        ])

    def dispatch(self, owner, action, target):
        if action in {"backstep", "publish"}:
            draft = self.sessions.get(owner)
            if not isinstance(draft, PlanDraft) or draft.code != target:
                raise LookupError("این پیش‌نویس در دسترس نیست. ساخت پلن رو دوباره شروع کن.")
            if action == "backstep":
                if draft.values:
                    draft.values.popitem()
                self.prompt_draft(owner, draft)
            elif len(draft.values) == len(draft.fields):
                plan = draft.plan()
                self.shop.add_plan(plan)
                self.clear(owner)
                self.show_plan(owner, plan.code, "پلن ساخته شد و در فروشگاه فعاله.")
            return

        self.clear(owner)
        part, _, rest = target.partition(":")
        if action == "home":
            self.dashboard(owner)
        elif action == "plans":
            self.list_plans(owner, part, page_number(rest))
        elif action == "new":
            self.telegram.send(owner, "نوع پلن جدید رو انتخاب کن.", [
                [button("زمانی و کاربری", "a:draft:timed"), button("حجمی بدون تاریخ", "a:draft:traffic")],
                [button("بازگشت به پلن‌ها", "a:plans:live:0")],
            ])
        elif action == "draft" and target in {"timed", "traffic"}:
            draft = PlanDraft(target)
            self.sessions[owner] = draft
            self.prompt_draft(owner, draft)
        elif action == "manage":
            self.show_plan(owner, target)
        elif action == "edit":
            self.edit_prompt(owner, part, rest)
        elif action == "planask" and rest in PLAN_STATES:
            plan, _ = self.get_plan(part)
            self.telegram.send(owner, f"وضعیت «{plan.title}» به «{PLAN_STATES[rest]}» تغییر کنه؟", [
                [button("تأیید تغییر وضعیت", f"a:planstate:{part}:{rest}")],
                [button("بازگشت", f"a:manage:{part}")],
            ])
        elif action == "planstate" and rest in PLAN_STATES:
            self.shop.set_plan_state(part, rest)
            self.show_plan(owner, part, "وضعیت پلن ذخیره شد.")
        elif action == "orders":
            self.list_orders(owner, part, page_number(rest))
        elif action == "order":
            self.show_order(owner, target)
        elif action == "retry":
            order = self.shop.admin_order(target)
            if order_state(order) != "pending":
                self.show_order(owner, target)
                return
            synced = self.shop.reconcile(order["panel_id"])
            note = "سفارش روی پنل اعمال شد." if synced else "همگام‌سازی هنوز موفق نشده. سفارش در صف می‌مونه."
            self.show_order(owner, target, note)
        elif action == "cancelorder":
            self.shop.admin_order(target)
            self.telegram.send(owner, "سفارش پرداخت‌نشده لغو بشه؟", [
                [button("تأیید لغو سفارش", f"a:cancelconfirm:{target}")],
                [button("بازگشت", f"a:order:{target}")],
            ])
        elif action == "cancelconfirm":
            self.shop.cancel_unpaid_order(target)
            self.show_order(owner, target, "سفارش لغو شد.")
        elif action == "panels":
            self.list_panels(owner, page_number(target))
        elif action == "panel":
            self.show_panel(owner, target)
        elif action == "sync":
            self.shop.admin_panel(target)
            note = "پنل همگام شد." if self.shop.reconcile(target) else "پنل هنوز در انتظار همگام‌سازیه."
            self.show_panel(owner, target, note)
        elif action == "holdask" and rest in {"0", "1"}:
            self.shop.admin_panel(part)
            prompt = "دسترسی نماینده و زیرمجموعه‌اش تعلیق بشه؟" if rest == "1" else "تعلیق مدیریتی برداشته بشه؟"
            self.telegram.send(owner, prompt, [
                [button("تأیید", f"a:hold:{part}:{rest}")], [button("بازگشت", f"a:panel:{part}")],
            ])
        elif action == "hold" and rest in {"0", "1"}:
            synced = self.shop.set_panel_hold(part, rest == "1")
            note = "وضعیت پنل همگام شد." if synced else "درخواست ثبت شد و در صف همگام‌سازی است."
            self.show_panel(owner, part, note)
        elif action == "customers":
            self.list_customers(owner, page_number(target))
        elif action == "customer":
            self.show_customer(owner, parse_customer_id(target))
        elif action in {"corders", "cpanels"}:
            customer, page = parse_customer_id(part), page_number(rest)
            if action == "corders":
                self.list_orders(owner, "all", page, customer)
            else:
                self.list_panels(owner, page, customer)
        elif action == "find" and target in {"panel", "customer"}:
            self.sessions[owner] = ("search", target)
            prompt = "نام کاربری پنل رو کامل بفرست." if target == "panel" else "شناسهٔ عددی تلگرام مشتری رو بفرست."
            self.telegram.send(owner, prompt, [ADMIN_HOME])

    def handle_text(self, owner, text):
        session = self.sessions.get(owner)
        if session is None:
            return
        if isinstance(session, PlanDraft):
            if len(session.values) == len(session.fields):
                self.prompt_draft(owner, session)
                return
            name = session.fields[len(session.values)]
            try:
                session.values[name] = parse_value(name, text)
            except ValueError:
                self.prompt_draft(owner, session, "مقدار معتبر نیست.")
            else:
                self.prompt_draft(owner, session)
            return
        action, *args = session
        if action == "edit":
            code, name = args
            try:
                self.shop.edit_plan(code, name, parse_value(name, text))
            except (ValueError, LookupError):
                self.telegram.send(owner, "مقدار معتبر نیست. دوباره وارد کن.", [
                    [button("لغو ویرایش", f"a:manage:{code}")],
                ])
            else:
                self.clear(owner)
                self.show_plan(owner, code, "تغییر ذخیره شد.")
        elif action == "search":
            try:
                if args[0] == "panel":
                    matches = self.shop.admin_panels(0, 1, username=text)
                    if not matches:
                        raise LookupError("پنلی با این نام پیدا نشد.")
                    self.show_panel(owner, matches[0]["id"])
                else:
                    self.show_customer(owner, parse_customer_id(text))
            except LookupError as error:
                self.telegram.send(owner, str(error), [ADMIN_HOME])
            else:
                self.clear(owner)

    def prompt_draft(self, owner, draft, notice=""):
        rows = []
        if len(draft.values) == len(draft.fields):
            plan = draft.plan()
            text = f"پلن آمادهٔ ثبت\n{plan.label}\nمبلغ {plan.price:,} {plan.currency}"
            rows.append([button("ثبت و فعال‌کردن پلن", f"a:publish:{draft.code}")])
        else:
            name = draft.fields[len(draft.values)]
            example = "\nمثلاً IRR یا USD" if name == "currency" else ""
            text = f"مرحلهٔ {len(draft.values) + 1} از {len(draft.fields)}\n{PLAN_FIELDS[name]} رو بفرست.{example}"
        if draft.values:
            rows.append([button("مرحلهٔ قبل", f"a:backstep:{draft.code}")])
        rows.append([button("لغو ساخت", "a:plans:live:0")])
        self.telegram.send(owner, f"{notice}\n{text}" if notice else text, rows)

    def get_plan(self, code):
        item = self.shop.inventory().get(code)
        if item is None:
            raise LookupError("پلن پیدا نشد.")
        return item

    def edit_prompt(self, owner, code, name):
        plan, _ = self.get_plan(code)
        if name not in plan.editable_fields:
            raise LookupError("این ویژگی برای پلن در دسترس نیست.")
        self.sessions[owner] = ("edit", code, name)
        self.telegram.send(
            owner, f"مقدار تازهٔ «{PLAN_FIELDS[name]}» رو بفرست.\nمقدار فعلی {getattr(plan, name)}",
            [[button("لغو ویرایش", f"a:manage:{code}")]],
        )

    def list_plans(self, owner, section, page):
        if section not in {"live", "archive"}:
            raise LookupError("فهرست پلن معتبر نیست.")
        items = [(plan, state) for plan, state in self.shop.inventory().values()
                 if (state == "archived") == (section == "archive")]
        page = min(page, max(0, (len(items) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = [
            [button(f"{plan.label} · {PLAN_STATES[state]}", f"a:manage:{plan.code}")]
            for plan, state in items[start:start + PAGE_SIZE]
        ]
        rows += page_row(page, start + PAGE_SIZE < len(items), f"a:plans:{section}:")
        rows.append([button("ساخت پلن جدید", "a:new")])
        rows.append([button("بایگانی" if section == "live" else "پلن‌های جاری",
                            "a:plans:archive:0" if section == "live" else "a:plans:live:0")])
        self.telegram.send(owner, "پلن موردنظر رو انتخاب کن." if items else "این فهرست خالیه.", rows + [ADMIN_HOME])

    def show_plan(self, owner, code, note=""):
        plan, state = self.get_plan(code)
        rows = [[button(f"ویرایش {PLAN_FIELDS[name]}", f"a:edit:{code}:{name}")] for name in plan.editable_fields]
        lines = [note or "مدیریت پلن", f"وضعیت · {PLAN_STATES[state]}"]
        lines += [f"{PLAN_FIELDS[name]} · {getattr(plan, name)}" for name in plan.editable_fields]
        if state == "active":
            rows.append([button("توقف فروش جدید", f"a:planask:{code}:inactive")])
        elif state == "inactive":
            rows.append([button("فعال‌کردن فروش", f"a:planask:{code}:active")])
        if state == "archived":
            rows.append([button("بازگردانی از بایگانی", f"a:planask:{code}:inactive")])
        else:
            rows.append([button("بایگانی پلن", f"a:planask:{code}:archived")])
        section = "archive" if state == "archived" else "live"
        rows.append([button("بازگشت به پلن‌ها", f"a:plans:{section}:0")])
        self.telegram.send(owner, "\n".join(lines), rows)

    def list_orders(self, owner, status, page, customer=None):
        orders = self.shop.admin_orders(status, page * PAGE_SIZE, PAGE_SIZE + 1, customer)
        rows = [
            [button(f"{order['id'][:8]} · {ORDER_STATES[order_state(order)]}", f"a:order:{order['id']}")]
            for order in orders[:PAGE_SIZE]
        ]
        prefix = f"a:orders:{status}:" if customer is None else f"a:corders:{customer}:"
        rows += page_row(page, len(orders) > PAGE_SIZE, prefix)
        if customer is None:
            filters = [button(label, f"a:orders:{key}:0") for key, label in ORDER_STATES.items() if key != status]
            rows += [filters[i:i + 2] for i in range(0, len(filters), 2)] + [ADMIN_HOME]
        else:
            rows.append([button("بازگشت به مشتری", f"a:customer:{customer}")])
        self.telegram.send(owner, f"سفارش‌ها · {ORDER_STATES[status]}\n" + (
            "سفارش موردنظر رو انتخاب کن." if orders else "این صفحه سفارشی نداره."
        ), rows)

    def show_order(self, owner, order_id, note=""):
        order = self.shop.admin_order(order_id)
        state = order_state(order)
        rows = []
        if state == "pending":
            rows.append([button("تلاش دوباره برای اعمال سفارش", f"a:retry:{order_id}")])
        elif state == "unpaid":
            rows.append([button("لغو سفارش پرداخت‌نشده", f"a:cancelorder:{order_id}")])
        if order["panel_id"]:
            rows.append([button("بازکردن پنل", f"a:panel:{order['panel_id']}")])
        rows += [[button("مشتری", f"a:customer:{order['owner']}")], [button("همهٔ سفارش‌ها", "a:orders:all:0")]]
        text = [
            note or f"سفارش {order_id[:8]}", f"مشتری {order['owner']}", order_title(order),
            f"مبلغ نمونه {order_amount(order)}", f"وضعیت {ORDER_STATES[state]}",
        ]
        self.telegram.send(owner, "\n".join(text), rows)

    def list_panels(self, owner, page, customer=None):
        panels = self.shop.admin_panels(page * PAGE_SIZE, PAGE_SIZE + 1, customer)
        rows = [[button(panel["username"], f"a:panel:{panel['id']}")] for panel in panels[:PAGE_SIZE]]
        prefix = "a:panels:" if customer is None else f"a:cpanels:{customer}:"
        rows += page_row(page, len(panels) > PAGE_SIZE, prefix)
        if customer is None:
            rows += [[button("جست‌وجوی نام کاربری", "a:find:panel")], ADMIN_HOME]
        else:
            rows.append([button("بازگشت به مشتری", f"a:customer:{customer}")])
        self.telegram.send(owner, "پنل‌ها" if panels else "این صفحه پنلی نداره.", rows)

    def show_panel(self, owner, panel_id, note=""):
        panel = self.shop.admin_panel(panel_id)
        account = None
        if panel["remote_id"] is not None:
            try:
                account = self.shop.panel.get(panel)
            except (RemoteError, ValueError):
                pass
        hold_button = "رفع تعلیق مدیریتی" if panel["manual_hold"] else "تعلیق پنل و کاربران"
        target = 0 if panel["manual_hold"] else 1
        rows = [
            [button(hold_button, f"a:holdask:{panel_id}:{target}")],
            [button("به‌روزرسانی وضعیت", f"a:panel:{panel_id}")],
            [button("مشتری", f"a:customer:{panel['owner']}"), button("همهٔ پنل‌ها", "a:panels:0")],
        ]
        if panel["last_error"] or panel["revision"] != panel["synced_revision"]:
            rows.insert(1, [button("تلاش دوباره برای همگام‌سازی", f"a:sync:{panel_id}")])
        lines = [note] if note else []
        lines += [f"مشتری {panel['owner']}", *panel_summary(panel, account, self.shop.now())]
        if panel["last_error"]:
            lines.append(f"آخرین خطای همگام‌سازی · {panel['last_error']}")
        self.telegram.send(owner, "\n".join(lines), rows)

    def list_customers(self, owner, page):
        customers = self.shop.customers(page * PAGE_SIZE, PAGE_SIZE + 1)
        rows = [
            [button(f"{row['owner']} · {row['panels']} پنل", f"a:customer:{row['owner']}")]
            for row in customers[:PAGE_SIZE]
        ]
        rows += page_row(page, len(customers) > PAGE_SIZE, "a:customers:")
        rows += [[button("جست‌وجوی شناسهٔ تلگرام", "a:find:customer")], ADMIN_HOME]
        self.telegram.send(owner, "مشتریان" if customers else "این صفحه مشتری‌ای نداره.", rows)

    def show_customer(self, owner, customer):
        records = self.shop.customers(0, 1, customer)
        if not records:
            raise LookupError("مشتری پیدا نشد.")
        row = records[0]
        self.telegram.send(owner, f"شناسهٔ تلگرام {customer}\nسفارش‌ها {row['orders']} · پنل‌ها {row['panels']}", [
            [button("سفارش‌ها", f"a:corders:{customer}:0"), button("پنل‌ها", f"a:cpanels:{customer}:0")],
            [button("همهٔ مشتری‌ها", "a:customers:0")],
        ])


def parse_customer_id(text):
    if text.isdecimal() and len(text) <= 19 and 0 < int(text) <= MAX_SQL_INTEGER:
        return int(text)
    raise LookupError("شناسهٔ عددی معتبر نیست.")
