import logging
import time
from .administrator import AdminMenu
from .panel import RemoteError, request_json
from .views import PAGE_SIZE, button, home, order_amount, order_title, page_row, panel_summary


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
        self.admin = AdminMenu(telegram, shop)

    def dispatch(self, update):
        query = update.get("callback_query")
        message = query.get("message") if query else update.get("message")
        if not message or message.get("chat", {}).get("type") != "private":
            return
        owner = (query or message)["from"]["id"]
        chat_id = message["chat"]["id"]
        if owner != chat_id:
            return
        if not query and message.get("text", "").strip().split("@", 1)[0] == "/id":
            self.telegram.send(owner, f"شناسهٔ عددی تلگرام شما {owner}", [])
            return
        if self.allowed_users and owner not in self.allowed_users:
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
            self.route(owner, query["id"], query.get("data", ""))
        except LookupError as error:
            self.telegram.send(chat_id, str(error), [home()])
        except (RemoteError, ValueError):
            self.telegram.send(chat_id, "اتصال به پنل برقرار نشد. دوباره تلاش کن.", [home()])

    def handle_text(self, owner, text):
        text = text.strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
        if command in {"/start", "/help", "/menu"}:
            self.admin.clear(owner)
            self.main_menu(owner)
        elif command == "/admin":
            if owner in self.admin_ids:
                self.admin.dashboard(owner)
            else:
                self.telegram.send(owner, "این حساب به مدیریت دسترسی نداره.", [home()])
        elif command == "/cancel" and owner in self.admin_ids:
            self.admin.dashboard(owner)
        elif text and not command.startswith("/") and owner in self.admin_ids:
            self.admin.handle_text(owner, text)

    def main_menu(self, owner):
        rows = [
            [button("خرید پنل", "buy")],
            [button("پنل‌های من", "list:0")],
        ]
        if owner in self.admin_ids:
            rows.append([button("منوی مدیر", "a:home")])
        self.telegram.send(owner, "پنل نمایندگی پاسارگارد\nنسخهٔ آزمایشی", rows)

    def route(self, owner, query_id, data):
        action, _, target = data.partition(":")
        if action in {"a", "admin", "manage", "edit"}:
            if owner not in self.admin_ids:
                raise LookupError("این حساب به مدیریت دسترسی نداره.")
            if action == "a":
                admin_action, _, admin_target = target.partition(":")
                self.admin.dispatch(owner, admin_action, admin_target)
            elif action == "admin":
                self.admin.dispatch(owner, "plans", f"live:{target}")
            else:
                self.admin.dispatch(owner, action, target)
            return
        self.admin.clear(owner)
        if action == "home":
            self.main_menu(owner)
        elif action == "buy":
            self.catalog(owner)
        elif action == "catalog":
            page, _, panel_id = target.partition(":")
            if page.isascii() and page.isdecimal() and len(page) <= 8:
                panel = self.shop.panel_for(owner, panel_id) if panel_id else None
                self.catalog(owner, panel, int(page))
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
    def catalog(self, owner, panel=None, page=0):
        plans = self.shop.available_plans(panel)
        page = min(page, max(0, (len(plans) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = []
        suffix = f":{panel['id']}" if panel else ""
        for plan in plans[start:start + PAGE_SIZE]:
            rows.append([button(plan.label, f"plan:{plan.code}{suffix}")])
        nav = []
        if page:
            nav.append(button("صفحهٔ قبل", f"catalog:{page - 1}{suffix}"))
        if start + PAGE_SIZE < len(plans):
            nav.append(button("صفحهٔ بعد", f"catalog:{page + 1}{suffix}"))
        if nav:
            rows.append(nav)
        if panel:
            rows.append([button("بازگشت به پنل", f"panel:{panel['id']}")])
        rows.append(home())
        heading = "پلن تمدید رو انتخاب کن." if panel else "پلن خرید رو انتخاب کن."
        if not plans:
            if panel is not None and panel["manual_hold"]:
                heading = "پنل به درخواست مدیر تعلیق شده."
            else:
                heading = "در حال حاضر پلنی برای این سفارش در دسترس نیست."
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
        rows += page_row(page, start + PAGE_SIZE < len(panels), "list:")
        rows.append(home())
        title = "پنل‌های من" if panels else "هنوز پنلی نخریدی."
        self.telegram.send(owner, title, rows)

    def show_order(self, owner, order_id):
        order = self.shop.order_for(owner, order_id)
        rows = []
        if order["cancelled_at"] is not None:
            status = "این سفارش لغو شده."
        elif order["paid_at"] is None:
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
            owner, f"{order_title(order)}\nمبلغ نمونه {order_amount(order)}\n{status}\nپولی دریافت نمی‌شه.", rows
        )

    def show_panel(self, owner, panel_id):
        panel = self.shop.panel_for(owner, panel_id)
        account = self.shop.panel.get(panel) if panel["remote_id"] is not None else None
        lines = panel_summary(panel, account, self.shop.now())
        rows = []
        if account and not panel["manual_hold"]:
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
