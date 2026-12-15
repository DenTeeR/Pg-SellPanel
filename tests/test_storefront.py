import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from panelbot.panel import DemoPanel, PasarGuard, RemoteError
from panelbot.service import DAY, GB, Shop, load_plans
from panelbot.telegram import Bot


class RecordingTelegram:
    def __init__(self):
        self.messages = []

    def call(self, method, params):
        if method != "answerCallbackQuery":
            raise AssertionError(f"Unexpected method {method}")

    def send(self, chat_id, text, rows, private=False):
        self.messages.append((chat_id, text, rows))

    def message(self, bot, user, text):
        bot.dispatch({"message": {
            "chat": {"type": "private", "id": user}, "from": {"id": user}, "text": text,
        }})

    def click(self, bot, user, data):
        bot.dispatch({"callback_query": {
            "id": f"callback-{len(self.messages)}", "from": {"id": user}, "data": data,
            "message": {"chat": {"type": "private", "id": user}},
        }})


class StorefrontTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name)
        self.now = 1_800_000_000
        self.plans = load_plans(Path(__file__).resolve().parents[1] / "plans.json")
        self.db_path = path / "shop.sqlite3"
        self.backend = DemoPanel(path / "panel.sqlite3")
        self.shop = Shop(self.db_path, self.backend, self.plans, clock=lambda: self.now)
        self.addCleanup(self.backend.db.close)
        self.addCleanup(lambda: self.shop.db.close())
        self.owner = 42

    def buy(self, code, key, existing=None):
        order_id = self.shop.new_order(self.owner, code, key, existing)
        panel_id = self.shop.accept_test_payment(self.owner, order_id)
        self.assertTrue(self.shop.reconcile(panel_id))
        return self.shop.panel_for(self.owner, panel_id)

    def test_time_limit_disconnects_users_and_renews_same_account(self):
        panel = self.buy("month-100", "start")
        original = self.backend.get(panel)
        self.assertEqual(original["seats"], 100)
        self.assertTrue(original["users_connected"])
        self.now += 30 * DAY
        self.assertEqual(self.shop.reconcile_pending(), {panel["id"]: True})
        account = self.backend.get(panel)
        self.assertEqual(account["status"], "disabled")
        self.assertFalse(account["users_connected"])
        self.assertEqual(self.shop.reconcile_pending(), {})
        self.now += 5 * DAY
        renewed = self.buy("month-100", "renew", panel["id"])
        self.assertEqual(renewed["expires_at"], self.now + 30 * DAY)
        self.assertEqual(renewed["remote_id"], original["id"])
        self.assertTrue(self.backend.get(renewed)["users_connected"])

    def test_early_renewal_keeps_remaining_days(self):
        panel = self.buy("month-100", "start")
        self.now += 29 * DAY
        renewed = self.buy("month-100", "extend", panel["id"])
        self.assertEqual(renewed["expires_at"], self.now + 31 * DAY)
        self.now += DAY
        self.assertEqual(self.shop.reconcile_pending(), {})
        self.assertEqual(self.backend.get(renewed)["status"], "active")

    def test_traffic_top_up_preserves_usage_and_ignores_duplicate_payment(self):
        panel = self.buy("traffic-1000", "start")
        self.backend.consume(panel, 800 * GB)
        order = self.shop.new_order(self.owner, "traffic-1000", "top-up", panel["id"])
        self.assertEqual(self.shop.new_order(self.owner, "traffic-1000", "top-up", panel["id"]), order)
        self.shop.accept_test_payment(self.owner, order)
        self.shop.accept_test_payment(self.owner, order)
        self.assertTrue(self.shop.reconcile(panel["id"]))
        account = self.backend.get(panel)
        self.assertEqual(account["data_limit"], 2000 * GB)
        self.assertEqual(account["used_traffic"], 800 * GB)
        self.assertIsNone(self.shop.panel_for(self.owner, panel["id"])["expires_at"])

    def test_top_up_reactivates_an_exhausted_traffic_panel(self):
        panel = self.buy("traffic-1000", "start")
        self.backend.consume(panel, 1000 * GB)
        self.assertFalse(self.backend.get(panel)["users_connected"])
        self.buy("traffic-1000", "top-up", panel["id"])
        self.assertTrue(self.backend.get(panel)["users_connected"])
        self.assertEqual(self.backend.get(panel)["used_traffic"], 1000 * GB)

    def test_recovers_paid_order_after_lost_api_response_and_restart(self):
        apply = self.backend.apply

        def lose_response(panel, suspend):
            apply(panel, suspend)
            raise RemoteError("PasarGuard")

        self.backend.apply = lose_response
        order = self.shop.new_order(self.owner, "traffic-1000", "start")
        panel_id = self.shop.accept_test_payment(self.owner, order)
        self.assertFalse(self.shop.reconcile(panel_id))
        panel = self.shop.panel_for(self.owner, panel_id)
        account = self.backend.get(panel)
        self.assertIsNone(self.shop.order_for(self.owner, order)["applied_at"])
        self.shop.db.close()
        self.backend.apply = apply
        self.shop = Shop(self.db_path, self.backend, self.plans, clock=lambda: self.now)
        self.assertEqual(self.shop.reconcile_pending(), {panel_id: True})
        self.assertEqual(self.backend.get(panel)["id"], account["id"])
        self.assertIsNotNone(self.shop.order_for(self.owner, order)["applied_at"])
        self.assertEqual(self.backend.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 1)

    def test_other_telegram_users_cannot_access_or_pay_for_an_order(self):
        panel = self.buy("month-100", "start")
        with self.assertRaises(LookupError):
            self.shop.new_order(self.owner + 1, "month-100", "renew", panel["id"])
        with self.assertRaises(LookupError):
            self.shop.accept_test_payment(self.owner + 1, panel["id"])
        with self.assertRaises(LookupError):
            self.shop.panel_for(self.owner + 1, panel["id"])

    def test_telegram_callbacks_complete_checkout(self):
        telegram = RecordingTelegram()
        messages = telegram.messages
        bot = Bot(telegram, self.shop, {self.owner})
        chat = {"type": "private", "id": self.owner}
        sender = {"id": self.owner}
        bot.dispatch({"message": {"chat": chat, "from": sender, "text": "/start"}})

        def click(row=0):
            data = messages[-1][2][row][0]["callback_data"]
            bot.dispatch({"callback_query": {
                "id": f"callback-{len(messages)}", "from": sender, "data": data, "message": {"chat": chat},
            }})

        for _ in range(4):
            click()
        self.assertIn("ظرفیت 100 حساب", messages[-1][1])
        self.assertEqual(len(self.shop.panels(self.owner)), 1)
        self.assertTrue(self.backend.get(self.shop.panels(self.owner)[0])["users_connected"])

    def test_catalog_edits_persist_and_preserve_existing_order_terms(self):
        old_order = self.shop.new_order(self.owner, "traffic-1000", "old")
        self.shop.edit_plan("traffic-1000", "price", 250_000)
        self.shop.edit_plan("traffic-1000", "gb", 2000)
        self.shop.db.close()
        self.shop = Shop(self.db_path, self.backend, self.plans, clock=lambda: self.now)
        self.assertIn("2000 گیگ", self.shop.catalog()["traffic-1000"].label)
        self.assertNotIn("1000 گیگ", self.shop.catalog()["traffic-1000"].label)
        old = self.shop.order_for(self.owner, old_order)
        new_order = self.shop.new_order(self.owner, "traffic-1000", "new")
        new = self.shop.order_for(self.owner, new_order)
        self.assertEqual((old["price"], old["quota"]), (0, 1000 * GB))
        self.assertEqual((new["price"], new["quota"]), (250_000, 2000 * GB))

    def test_old_timed_panel_can_renew_after_capacity_change_and_database_upgrade(self):
        panel = self.buy("month-100", "old")
        self.shop.db.execute("ALTER TABLE orders DROP COLUMN plan_code")
        self.shop.db.close()
        self.shop = Shop(self.db_path, self.backend, self.plans, clock=lambda: self.now)
        self.shop.edit_plan("month-100", "seats", 200)
        self.shop.edit_plan("month-100", "price", 500_000)
        self.assertEqual(self.shop.catalog()["month-100"].seats, 200)
        renewal_id = self.shop.new_order(self.owner, "month-100", "renew", panel["id"])
        renewal = self.shop.order_for(self.owner, renewal_id)
        self.assertEqual((renewal["seats"], renewal["price"]), (100, 500_000))
        self.assertEqual(self.shop.accept_test_payment(self.owner, renewal_id), panel["id"])
        self.assertTrue(self.shop.reconcile(panel["id"]))
        self.assertEqual(self.backend.get(panel)["seats"], 100)

    def test_only_admin_can_edit_plans_via_telegram(self):
        telegram = RecordingTelegram()
        admin, customer = self.owner, self.owner + 1
        bot = Bot(telegram, self.shop, {admin, customer}, {admin})

        def send(user, text):
            bot.dispatch({"message": {
                "chat": {"type": "private", "id": user}, "from": {"id": user}, "text": text,
            }})

        def click(user, data):
            bot.dispatch({"callback_query": {
                "id": f"callback-{len(telegram.messages)}", "from": {"id": user}, "data": data,
                "message": {"chat": {"type": "private", "id": user}},
            }})

        send(customer, "/start")
        self.assertFalse(any(button["callback_data"].startswith("admin:") for row in telegram.messages[-1][2] for button in row))
        click(customer, "edit:month-100:price")
        self.assertIn("دسترسی نداره", telegram.messages[-1][1])
        send(customer, "30000")
        self.assertEqual(self.shop.catalog()["month-100"].price, 0)

        send(admin, "/admin")
        self.assertIn("انتخاب", telegram.messages[-1][1])
        click(admin, "manage:month-100")
        click(admin, "edit:month-100:price")
        send(admin, "-10")
        self.assertIn("معتبر نیست", telegram.messages[-1][1])
        send(admin, "۲۵۰۰۰")
        self.assertIn("ذخیره شد", telegram.messages[-1][1])
        self.assertEqual(self.shop.catalog()["month-100"].price, 25_000)

    def test_telegram_plan_wizard_can_create_and_archive_both_plan_types(self):
        telegram = RecordingTelegram()
        bot = Bot(telegram, self.shop, set(), {self.owner})
        created = []
        for kind, values in (
            ("timed", ["طرح سازمانی", "۳۵۰۰۰۰", "IRR", "45", "250"]),
            ("traffic", ["حجم یک ترابایت", "50", "USD", "1000"]),
        ):
            telegram.click(bot, self.owner, f"a:draft:{kind}")
            for value in values:
                telegram.message(bot, self.owner, value)
            confirm = telegram.messages[-1][2][0][0]["callback_data"]
            code = confirm.rsplit(":", 1)[1]
            self.assertNotIn(code, self.shop.catalog())
            telegram.click(bot, self.owner, confirm)
            telegram.click(bot, self.owner, confirm)
            self.assertIn(code, self.shop.catalog())
            created.append(code)

        timed, traffic = (self.shop.catalog()[code] for code in created)
        self.assertEqual((timed.seats, timed.days, timed.price), (250, 45, 350_000))
        self.assertEqual((traffic.gb, traffic.currency), (1000, "USD"))
        telegram.click(bot, self.owner, f"a:planask:{timed.code}:archived")
        self.assertEqual(self.shop.inventory()[timed.code][1], "active")
        telegram.click(bot, self.owner, f"a:planstate:{timed.code}:archived")
        telegram.click(bot, self.owner, f"a:planstate:{timed.code}:inactive")
        self.assertEqual(self.shop.inventory()[timed.code][1], "inactive")
        telegram.click(bot, self.owner, f"a:planstate:{timed.code}:active")
        self.shop.db.close()
        self.shop = Shop(self.db_path, self.backend, self.plans, clock=lambda: self.now)
        self.assertEqual(self.shop.inventory()[timed.code], (timed, "active"))
        self.assertIn(traffic, self.shop.available_plans())

    def test_archived_plan_stops_new_sales_and_existing_panel_can_renew(self):
        panel = self.buy("traffic-1000", "original")
        pending_purchase = self.shop.new_order(self.owner, "traffic-1000", "quote")
        self.shop.set_plan_state("traffic-1000", "archived")
        with self.assertRaises(LookupError):
            self.shop.new_order(self.owner, "traffic-1000", "new")
        self.assertIsNotNone(self.shop.accept_test_payment(self.owner, pending_purchase))
        renewed = self.buy("traffic-1000", "renew", panel["id"])
        self.assertEqual(self.backend.get(renewed)["data_limit"], 2000 * GB)

    def test_admin_can_cancel_only_unpaid_orders_and_retry_paid_orders(self):
        admin = self.owner + 1
        telegram = RecordingTelegram()
        bot = Bot(telegram, self.shop, set(), {admin})
        unpaid = self.shop.new_order(self.owner, "month-100", "unpaid")
        telegram.click(bot, self.owner, f"a:cancelconfirm:{unpaid}")
        self.assertIsNone(self.shop.admin_order(unpaid)["cancelled_at"])
        telegram.click(bot, admin, f"a:cancelconfirm:{unpaid}")
        with self.assertRaises(LookupError):
            self.shop.accept_test_payment(self.owner, unpaid)
        paid = self.shop.new_order(self.owner, "month-100", "paid")
        self.shop.accept_test_payment(self.owner, paid)
        telegram.click(bot, admin, f"a:cancelconfirm:{paid}")
        self.assertIsNone(self.shop.admin_order(paid)["cancelled_at"])
        telegram.click(bot, admin, "a:orders:pending:0")
        self.assertEqual(telegram.messages[-1][2][0][0]["callback_data"], f"a:order:{paid}")
        telegram.click(bot, admin, f"a:retry:{paid}")
        self.assertIsNotNone(self.shop.admin_order(paid)["applied_at"])
        telegram.click(bot, admin, "a:find:customer")
        telegram.message(bot, admin, str(self.owner))
        self.assertIn("سفارش‌ها 2 · پنل‌ها 1", telegram.messages[-1][1])

    def test_manual_hold_preserves_expiry_and_traffic_limits(self):
        timed = self.buy("month-100", "timed")
        traffic = self.buy("traffic-1000", "traffic")
        pending = self.shop.new_order(self.owner, "traffic-1000", "old-quote", traffic["id"])
        admin = self.owner + 1
        telegram = RecordingTelegram()
        bot = Bot(telegram, self.shop, set(), {admin})
        telegram.click(bot, admin, f"a:holdask:{timed['id']}:1")
        self.assertTrue(self.backend.get(timed)["users_connected"])
        telegram.click(bot, admin, f"a:hold:{timed['id']}:1")
        self.assertFalse(self.backend.get(timed)["users_connected"])
        telegram.click(bot, admin, f"a:hold:{traffic['id']}:1")
        self.assertEqual(self.backend.get(traffic)["status"], "disabled")
        with self.assertRaises(LookupError):
            self.shop.accept_test_payment(self.owner, pending)
        self.backend.consume(traffic, 1000 * GB)
        self.now += 30 * DAY
        telegram.click(bot, admin, f"a:hold:{timed['id']}:0")
        telegram.click(bot, admin, f"a:hold:{traffic['id']}:0")
        self.assertEqual(self.backend.get(timed)["status"], "disabled")
        self.assertEqual(self.backend.get(traffic)["status"], "limited")
        self.assertEqual(self.backend.get(traffic)["used_traffic"], 1000 * GB)
        renewed = self.buy("month-100", "renew-after-hold", timed["id"])
        self.assertTrue(self.backend.get(renewed)["users_connected"])


class PasarGuardContractTests(unittest.TestCase):
    def test_traffic_release_sends_quota_to_reapply_consumption_limit(self):
        client = PasarGuard("https://panel.example.com", "test-key", 4)
        panel = {
            "id": "volume", "remote_id": 13, "kind": "traffic", "username": "pg_volume",
            "quota": 1000 * GB, "hold_pending": 1,
        }
        account = {
            "id": 13, "role": {"id": 4}, "username": "pg_volume", "note": "panelbot:volume",
            "data_limit": 1000 * GB, "used_traffic": 1000 * GB, "status": "limited",
        }
        changes = []

        def call(method, path, payload=None):
            if method == "GET":
                return {"admins": [account]}
            changes.append(payload)
            account.update(payload)
            if account["status"] == "active" and account["used_traffic"] >= account["data_limit"]:
                account["status"] = "limited"
            return account

        client.call = call
        self.assertEqual(client.apply(panel, True)["status"], "disabled")
        self.assertEqual(client.apply(panel, False)["status"], "limited")
        self.assertEqual(changes, [{"status": "disabled"}, {"status": "active", "data_limit": 1000 * GB}])

    def test_traffic_update_sends_only_the_new_cumulative_limit(self):
        client = PasarGuard("https://panel.example.com", "test-key", 4)
        panel = {
            "id": "volume", "remote_id": 13, "kind": "traffic",
            "username": "pg_volume", "quota": 2000 * GB,
        }
        account = {
            "id": 13, "role": {"id": 4}, "username": "pg_volume", "note": "panelbot:volume",
            "data_limit": 1000 * GB, "used_traffic": 1000 * GB, "status": "limited",
        }

        def call(method, path, payload=None):
            if method == "GET":
                return {"admins": [account]}
            self.assertEqual((method, path), ("PUT", "/api/admin/by-id/13"))
            self.assertEqual(payload, {"data_limit": 2000 * GB})
            return {**account, **payload, "status": "active"}

        client.call = call
        result = client.apply(panel, False)
        self.assertEqual(result["used_traffic"], 1000 * GB)
        self.assertEqual(result["status"], "active")

    def test_create_update_and_recover_provisioned_account(self):
        client = PasarGuard("https://panel.example.com", "test-key", 4)
        account = None
        mutations = []

        def call(method, path, payload=None):
            nonlocal account
            if method == "GET":
                self.assertEqual(parse_qs(urlsplit(path).query)["usernames"], ["pg_example"])
                return {"admins": [account] if account else []}
            mutations.append((method, path, payload))
            if method == "POST":
                account = {"id": 12, "role": {"id": 4}, **payload}
            else:
                self.assertEqual(path, "/api/admin/by-id/12")
                account.update(payload)
            return account

        client.call = call
        panel = {"id": "example", "remote_id": None, "kind": "timed", "username": "pg_example", "seats": 100}
        self.assertEqual(client.apply(panel, False)["id"], 12)
        self.assertEqual(client.apply(panel, False)["id"], 12)
        self.assertEqual(client.apply(panel, True)["status"], "disabled")
        self.assertEqual(client.apply(panel, False)["status"], "active")
        self.assertEqual(len(mutations), 3)
        self.assertEqual(mutations[0][:2], ("POST", "/api/admin"))
        self.assertEqual(mutations[0][2]["permission_overrides"]["max_users"], 100)
        self.assertEqual(mutations[0][2]["note"], "panelbot:example")
        account["note"] = "externally owned"
        with self.assertRaises(ValueError):
            client.apply(panel, True)


if __name__ == "__main__":
    unittest.main()
