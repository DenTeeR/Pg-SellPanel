import logging
import time
from datetime import datetime, timezone
from decimal import Decimal

from .panel import RemoteError, request_json
from .service import GB


PAGE_SIZE = 8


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
    def __init__(self, telegram, shop, allowed_users):
        self.telegram = telegram
        self.shop = shop
        self.allowed_users = allowed_users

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
            text = message.get("text", "").split()
            if text and text[0] in {"/start", "/help", "/menu"}:
                self.main_menu(chat_id)
            return
        try:
            self.telegram.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        except RemoteError as error:
            # Telegram may reject an old callback after reconnecting.
            if error.status != 400:
                raise
        try:
            self.route(owner, query["id"], query.get("data", ""))
        except LookupError as error:
            self.telegram.send(chat_id, str(error), [home()])
        except (RemoteError, ValueError):
            self.telegram.send(chat_id, "اتصال به پنل برقرار نشد. دوباره تلاش کن.", [home()])

    def main_menu(self, owner):
        self.telegram.send(owner, "پنل نمایندگی پاسارگارد\nنسخهٔ آزمایشی", [
            [button("خرید پنل", "buy")],
            [button("پنل‌های من", "list:0")],
        ])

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

    def catalog(self, owner, panel=None):
        plans = self.shop.available_plans(panel)
        rows = []
        for plan in plans:
            suffix = f":{panel['id']}" if panel else ""
            rows.append([button(plan.title, f"plan:{plan.code}{suffix}")])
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
        self.telegram.send(
            owner, f"{order['title']}\nمبلغ نمونه {amount}\n{status}\nپولی دریافت نمی‌شه.", rows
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
