import logging
import time
from datetime import datetime, timezone
from decimal import Decimal

from .panel import RemoteError, request_json
from .service import GB, plan_label, plan_limits


PAGE_SIZE = 8
PLAN_FIELDS = {
    "title": "نام نمایشی",
    "price": "مبلغ",
    "currency": "کد ارز",
    "days": "مدت به روز",
    "seats": "تعداد حساب",
    "gb": "حجم به گیگابایت",
}


def button(text, callback):
    return {"text": text, "callback_data": callback}


def home():
    return [button("منوی اصلی", "home")]


def traffic_size(amount):
    text = f"{Decimal(amount) / GB:,.2f}".rstrip("0").rstrip(".")
    return f"{text} گیگ"


class Telegram:
    def __init__(self, token):
        self.url = f"https://api.telegram.org/bot{token}"

    def call(self, method, data, timeout=8):
        response = request_json("Telegram", f"{self.url}/{method}", "POST", data, timeout=timeout)
        if not response.get("ok"):
            raise RemoteError("Telegram", response.get("error_code"))
        return response["result"]

    def send(self, chat_id, text, rows, private=False):
        return self.call("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": {"inline_keyboard": rows},
            "protect_content": private,
            "link_preview_options": {"is_disabled": True},
        })


class Bot:
    def __init__(self, telegram, shop, allowed_users, admin_ids=None):
        self.telegram = telegram
        self.shop = shop
        self.allowed_users = allowed_users
        self.admin_ids = frozenset(admin_ids or ())
        self.plan_edits = {}

    def dispatch(self, update):
        query = update.get("callback_query")
        message = query.get("message") if query else update.get("message")
        if not message or message.get("chat", {}).get("type") != "private":
            return
        owner = (query or message)["from"]["id"]
        chat_id = message["chat"]["id"]
        if owner != chat_id or (self.allowed_users and owner not in self.allowed_users):
            if query:
                self.telegram.call("answerCallbackQuery", {
                    "callback_query_id": query["id"], "text": "دسترسی آزمایشی محدود است.",
                })
            else:
                self.telegram.send(chat_id, "دسترسی آزمایشی محدود است.", [])
            return
        if not query:
            self.handle_text(owner, message.get("text", ""))
            return
        try:
            self.telegram.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        except RemoteError as error:
            # Telegram may reject an old callback after reconnecting.
            if error.status != 400:
                raise
        try:
            self.plan_edits.pop(owner, None)
            self.route(owner, query["id"], query.get("data", ""))
        except LookupError as error:
            self.telegram.send(chat_id, str(error), [home()])
        except (RemoteError, ValueError):
            self.telegram.send(chat_id, "اتصال به پنل برقرار نشد. دوباره تلاش کن.", [home()])

    def handle_text(self, owner, text):
        text = text.strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
        if command in {"/start", "/help", "/menu"}:
            self.plan_edits.pop(owner, None)
            self.main_menu(owner)
        elif command == "/admin":
            self.plan_edits.pop(owner, None)
            if owner in self.admin_ids:
                self.admin_catalog(owner)
            else:
                self.telegram.send(owner, "این حساب به مدیریت دسترسی نداره.", [home()])
        elif command == "/cancel":
            if self.plan_edits.pop(owner, None) is not None:
                self.admin_catalog(owner)
        elif text and not command.startswith("/") and owner in self.admin_ids and owner in self.plan_edits:
            code, field = self.plan_edits[owner]
            try:
                if field == "title":
                    if len(text) > 100:
                        raise ValueError("The display name is too long")
                    value = text
                elif field == "currency":
                    value = text.upper()
                else:
                    if not text.isdecimal() or len(text) > 19:
                        raise ValueError("Expected an integer")
                    value = int(text)
                plan = self.shop.edit_plan(code, field, value)
            except (ValueError, LookupError):
                self.telegram.send(owner, "مقدار معتبر نیست. دوباره وارد کن.", [
                    [button("لغو ویرایش", f"manage:{code}")],
                ])
            else:
                self.plan_edits.pop(owner, None)
                self.admin_plan(owner, plan, saved=True)

    def main_menu(self, owner):
        rows = [
            [button("خرید پنل", "buy")],
            [button("پنل‌های من", "list:0")],
        ]
        if owner in self.admin_ids:
            rows.append([button("مدیریت پلن‌ها", "admin:0")])
        self.telegram.send(owner, "پنل نمایندگی پاسارگارد\nنسخهٔ آزمایشی", rows)

    def route(self, owner, query_id, data):
        action, _, target = data.partition(":")
        if action == "home":
            self.main_menu(owner)
        elif action == "buy":
            self.catalog(owner)
        elif action == "list" and target.isascii() and target.isdecimal() and len(target) <= 8:
            self.list_panels(owner, int(target))
        elif action == "panel":
            self.show_panel(owner, target)
        elif action == "renew":
            self.catalog(owner, self.shop.panel_for(owner, target))
        elif action == "plan":
            plan, _, panel_id = target.partition(":")
            order_id = self.shop.new_order(owner, plan, query_id, panel_id or None)
            self.show_order(owner, order_id)
        elif action == "pay":
            panel_id = self.shop.accept_test_payment(owner, target)
            self.shop.reconcile(panel_id)
            self.show_order(owner, target)
        elif action == "order":
            self.show_order(owner, target)
        elif action == "credentials" and self.shop.panel.login_url:
            self.show_credentials(owner, target)
        elif action in {"admin", "manage", "edit"}:
            if owner not in self.admin_ids:
                raise LookupError("این حساب به مدیریت دسترسی نداره.")
            if action == "admin" and target.isascii() and target.isdecimal() and len(target) <= 8:
                self.admin_catalog(owner, int(target))
            elif action == "manage":
                self.admin_plan(owner, self.admin_plan_for(target))
            elif action == "edit":
                code, _, field = target.partition(":")
                plan = self.admin_plan_for(code)
                if field not in plan.editable_fields:
                    raise LookupError("این ویژگی برای پلن در دسترس نیست.")
                self.plan_edits[owner] = (code, field)
                self.telegram.send(
                    owner, f"مقدار تازهٔ «{PLAN_FIELDS[field]}» رو بفرست.\nمقدار فعلی {getattr(plan, field)}",
                    [[button("لغو ویرایش", f"manage:{code}")]],
                )

    def admin_plan_for(self, code):
        plan = self.shop.catalog().get(code)
        if plan is None:
            raise LookupError("پلن پیدا نشد.")
        return plan

    def admin_catalog(self, owner, page=0):
        plans = list(self.shop.catalog().values())
        page = min(page, max(0, (len(plans) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = [
            [button(plan.label, f"manage:{plan.code}")]
            for plan in plans[start:start + PAGE_SIZE]
        ]
        navigation = []
        if page:
            navigation.append(button("صفحهٔ قبل", f"admin:{page - 1}"))
        if start + PAGE_SIZE < len(plans):
            navigation.append(button("صفحهٔ بعد", f"admin:{page + 1}"))
        if navigation:
            rows.append(navigation)
        self.telegram.send(owner, "پلن موردنظر رو برای ویرایش انتخاب کن.", rows + [home()])

    def admin_plan(self, owner, plan, saved=False):
        lines = ["تغییر ذخیره شد." if saved else "ویرایش پلن"]
        rows = []
        for field in plan.editable_fields:
            label = PLAN_FIELDS[field]
            lines.append(f"{label} · {getattr(plan, field)}")
            rows.append([button(f"ویرایش {label}", f"edit:{plan.code}:{field}")])
        rows.append([button("بازگشت به پلن‌ها", "admin:0")])
        self.telegram.send(owner, "\n".join(lines), rows)

    def catalog(self, owner, panel=None):
        plans = self.shop.available_plans(panel)
        rows = []
        for plan in plans:
            suffix = f":{panel['id']}" if panel else ""
            rows.append([button(plan.label, f"plan:{plan.code}{suffix}")])
        if panel:
            rows.append([button("بازگشت به پنل", f"panel:{panel['id']}")])
        rows.append(home())
        heading = "پلن تمدید رو انتخاب کن." if panel else "پلن خرید رو انتخاب کن."
        if not plans:
            heading = "پلنی برای تمدید این پنل تعریف نشده."
        self.telegram.send(owner, heading, rows)

    def list_panels(self, owner, page):
        panels = self.shop.panels(owner)
        page = min(page, max(0, (len(panels) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = [
            [button(
                ("زمانی" if panel["kind"] == "timed" else "حجمی") + " · " + panel["username"],
                f"panel:{panel['id']}",
            )]
            for panel in panels[start:start + PAGE_SIZE]
        ]
        nav = []
        if page:
            nav.append(button("صفحهٔ قبل", f"list:{page - 1}"))
        if start + PAGE_SIZE < len(panels):
            nav.append(button("صفحهٔ بعد", f"list:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append(home())
        title = "پنل‌های من" if panels else "هنوز پنلی نخریدی."
        self.telegram.send(owner, title, rows)

    def show_order(self, owner, order_id):
        order = self.shop.order_for(owner, order_id)
        currency = "ریال" if order["currency"] == "IRR" else order["currency"]
        amount = f"{order['price']:,} {currency}"
        rows = []
        if order["paid_at"] is None:
            status = "در انتظار تأیید آزمایشی"
            rows.append([button("تأیید پرداخت آزمایشی", f"pay:{order_id}")])
        elif order["applied_at"] is None:
            status = "پرداخت ثبت شد. ربات اعمال سفارش رو دوباره امتحان می‌کنه."
            rows.append([button("وضعیت سفارش", f"order:{order_id}")])
        else:
            status = "سفارش روی پنل اعمال شد."
            rows.append([button("نمایش پنل", f"panel:{order['panel_id']}")])
        rows.append(home())
        limits = plan_limits(
            order["kind"], order["days"], order["seats"], (order["quota"] or 0) // GB,
        )
        title = plan_label(order["title"], limits)
        self.telegram.send(
            owner, f"{title}\nمبلغ نمونه {amount}\n{status}\nپولی دریافت نمی‌شه.", rows
        )

    def show_panel(self, owner, panel_id):
        panel = self.shop.panel_for(owner, panel_id)
        account = self.shop.panel.get(panel) if panel["remote_id"] is not None else None
        status_by_code = {"active": "فعال", "disabled": "تعلیق‌شده", "limited": "حجم تمام شده"}
        status = status_by_code.get(account["status"], "نامشخص") if account else "در انتظار ساخت"
        if panel["revision"] != panel["synced_revision"]:
            status += " · در انتظار همگام‌سازی"
        if panel["expires_at"] is not None and panel["expires_at"] <= self.shop.now():
            status = "دوره تمام شده" if panel["suspended"] else "دوره تمام شده · در انتظار تعلیق"
        lines = [f"نام کاربری {panel['username']}", f"وضعیت {status}"]
        if panel["kind"] == "timed":
            expires = datetime.fromtimestamp(panel["expires_at"], timezone.utc)
            lines += [f"ظرفیت {panel['seats']} حساب", f"پایان دوره {expires:%Y-%m-%d %H:%M} UTC"]
        else:
            limit = account.get("data_limit") if account else panel["quota"]
            lines += ["بدون تاریخ انقضا", f"سقف حجم {traffic_size(limit or panel['quota'])}"]
            if account:
                used = account["used_traffic"]
                remaining = traffic_size(max(0, limit - used)) if limit else "نامحدود"
                lines += [f"مصرف {traffic_size(used)}", f"باقی‌مانده {remaining}"]
        rows = []
        if account:
            rows.append([button("تمدید دوره" if panel["kind"] == "timed" else "شارژ حجم", f"renew:{panel_id}")])
            expired = panel["expires_at"] is not None and panel["expires_at"] <= self.shop.now()
            if self.shop.panel.login_url and account["status"] == "active" and not expired:
                rows.append([button("صدور رمز تازه", f"credentials:{panel_id}")])
                rows.append([{"text": "ورود به پاسارگارد", "url": self.shop.panel.login_url}])
        rows += [[button("به‌روزرسانی", f"panel:{panel_id}")], [button("پنل‌های من", "list:0")], home()]
        self.telegram.send(owner, "\n".join(lines), rows)

    def show_credentials(self, owner, panel_id):
        panel = self.shop.panel_for(owner, panel_id)
        password = self.shop.issue_password(owner, panel_id)
        self.telegram.send(
            owner, f"نام کاربری {panel['username']}\nرمز تازه {password}",
            [[button("بازگشت به پنل", f"panel:{panel_id}")]], private=True,
        )

    def run(self):
        offset = 0
        next_sync = 0
        while True:
            if time.monotonic() >= next_sync:
                self.shop.reconcile_pending()
                next_sync = time.monotonic() + 5
            try:
                updates = self.telegram.call("getUpdates", {
                    "offset": offset, "timeout": 4,
                    "allowed_updates": ["message", "callback_query"],
                })
                for update in updates:
                    self.dispatch(update)
                    offset = update["update_id"] + 1
            except RemoteError as error:
                if error.status in {401, 409}:
                    raise
                logging.warning("%s", error)
                time.sleep(2)
