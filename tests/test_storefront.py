import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from panelbot.panel import DemoPanel, PasarGuard, RemoteError
from panelbot.service import DAY, GB, Shop, load_plans
from panelbot.telegram import Bot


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
        messages = []

        class RecordingTelegram:
            def call(telegram, method, params):
                self.assertEqual(method, "answerCallbackQuery")

            def send(self, chat_id, text, rows, private=False):
                messages.append((chat_id, text, rows))

        bot = Bot(RecordingTelegram(), self.shop, {self.owner})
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


class PasarGuardContractTests(unittest.TestCase):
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
