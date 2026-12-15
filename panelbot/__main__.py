import argparse
import fcntl
import logging
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .panel import DemoPanel, PasarGuard, RemoteError
from .service import DAY, GB, Shop, load_plans
from .telegram import Bot, Telegram


def demo():
    catalog = Path(__file__).resolve().parents[1] / "plans.json"
    owner, now = 123, 1_800_000_000
    with TemporaryDirectory(prefix="panelbot-demo-") as directory:
        path = Path(directory)
        backend = DemoPanel(path / "panel.sqlite3")
        shop = Shop(path / "orders.sqlite3", backend, load_plans(catalog), clock=lambda: now)
        try:
            def buy(code, key, existing=None):
                order = shop.new_order(owner, code, key, existing)
                panel_id = shop.accept_test_payment(owner, order)
                if not shop.reconcile(panel_id):
                    raise RuntimeError("Demo sync failed")
                return shop.panel_for(owner, panel_id)

            timed = buy("month-100", "t1")
            print(f"خرید زمانی — {backend.get(timed)['seats']} کاربر برای ۳۰ روز")
            now += 30 * DAY
            shop.reconcile_pending()
            print("پایان دوره — پنل و اتصال کاربران تعلیق شد")
            buy("month-100", "t2", timed["id"])
            print(f"تمدید زمانی — همان حساب دوباره فعال شد ({backend.get(timed)['username']})")
            traffic = buy("traffic-1000", "v1")
            backend.consume(traffic, 800 * GB)
            traffic = buy("traffic-1000", "v2", traffic["id"])
            account = backend.get(traffic)
            cap, used = account["data_limit"] // GB, account["used_traffic"] // GB
            print(f"شارژ حجم — سقف {cap} گیگ، مصرف {used} گیگ، باقی‌مانده {cap - used} گیگ")
        finally:
            shop.db.close()
            backend.db.close()


def telegram_user_ids(variable):
    values = [value.strip() for value in os.environ.get(variable, "").split(",") if value.strip()]
    if any(not re.fullmatch(r"[0-9]{1,19}", value) or int(value) == 0 for value in values):
        raise ValueError(f"{variable} must contain positive numeric Telegram user IDs")
    return {int(value) for value in values}


def telegram_mode(args):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Set TELEGRAM_BOT_TOKEN in the environment")
    allowed_users = telegram_user_ids("TELEGRAM_TEST_USER_IDS")
    admins = telegram_user_ids("TELEGRAM_ADMIN_USER_IDS")
    plans = load_plans(args.plans)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with (args.data_dir / "bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A bot is already running in this data directory") from None
        if args.pasarguard_test:
            if not allowed_users:
                raise ValueError("Set TELEGRAM_TEST_USER_IDS for live API testing with simulated payments")
            backend = PasarGuard(
                os.environ.get("PASARGUARD_URL", ""),
                os.environ.get("PASARGUARD_API_KEY", ""),
                int(os.environ.get("PASARGUARD_RESELLER_ROLE_ID", "0")),
                os.environ.get("PASARGUARD_DASHBOARD_PATH", "/dashboard/"),
            )
            backend.check_role()
            shop = Shop(
                args.data_dir / "orders.sqlite3", backend, plans,
                backend_id=f"{backend.url}|{backend.role_id}",
            )
        else:
            backend = DemoPanel(args.data_dir / "panel-simulator.sqlite3")
            shop = Shop(args.data_dir / "orders.sqlite3", backend, plans)
        print("ربات آزمایشی آمادهٔ دریافت پیام تلگرامه.", flush=True)
        Bot(Telegram(token), shop, allowed_users, admins).run()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="PasarGuard reseller bot prototype")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--demo", action="store_true", help="run the offline storefront scenario")
    modes.add_argument("--telegram", action="store_true", help="start the Telegram bot")
    parser.add_argument("--pasarguard-test", action="store_true", help="use a PasarGuard test instance")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument(
        "--plans", type=Path, default=Path(__file__).resolve().parents[1] / "plans.json",
    )
    args = parser.parse_args()
    if args.pasarguard_test and not args.telegram:
        parser.error("--pasarguard-test requires --telegram")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.demo:
            demo()
        else:
            telegram_mode(args)
    except (OSError, RemoteError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
