import json
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from .panel import RemoteError


GB = 1_000_000_000
DAY = 86_400
MAX_SQL_INTEGER = 2**63 - 1
MAX_EXPIRY = 253_402_300_799
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
ORDER_FILTERS = {
    "all": "1",
    "unpaid": "paid_at IS NULL AND cancelled_at IS NULL",
    "pending": "paid_at IS NOT NULL AND applied_at IS NULL",
    "done": "applied_at IS NOT NULL",
    "cancelled": "cancelled_at IS NOT NULL",
}


def plan_limits(kind, days, seats, gb):
    if kind == "timed":
        return f"{seats} کاربر · {days} روز"
    return f"{gb} گیگ · بدون تاریخ"


def plan_label(title, limits):
    return limits if title.translate(DIGITS) == limits else f"{title} · {limits}"


def plan_fields(kind):
    return ("title", "price", "currency") + (("days", "seats") if kind == "timed" else ("gb",))


@dataclass(frozen=True)
class Plan:
    code: str
    kind: str
    title: str
    price: int
    currency: str
    days: int | None = None
    seats: int | None = None
    gb: int | None = None

    def __post_init__(self):
        def positive(value):
            return type(value) is int and value > 0

        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,20}", self.code)
            or not isinstance(self.title, str) or not self.title.strip()
            or type(self.price) is not int or not 0 <= self.price <= MAX_SQL_INTEGER
            or not re.fullmatch(r"[A-Z]{3}", self.currency)
        ):
            raise ValueError("Invalid code, title, price or currency in plans.json")
        if self.kind == "timed":
            if not (
                positive(self.days) and self.days <= MAX_EXPIRY // DAY
                and positive(self.seats) and self.seats <= MAX_SQL_INTEGER and self.gb is None
            ):
                raise ValueError(f"{self.code} needs days and seats")
        elif self.kind == "traffic":
            if not (
                positive(self.gb) and self.gb * GB <= MAX_SQL_INTEGER
                and self.days is None and self.seats is None
            ):
                raise ValueError(f"{self.code} needs a traffic allowance in GB")
        else:
            raise ValueError(f"Unknown plan kind {self.kind}")

    @property
    def editable_fields(self):
        return plan_fields(self.kind)

    @property
    def limits(self):
        return plan_limits(self.kind, self.days, self.seats, self.gb)

    @property
    def label(self):
        return plan_label(self.title, self.limits)

    def edited(self, **changes):
        updated = replace(self, **changes)
        if "title" not in changes and updated.limits != self.limits and self.title.translate(DIGITS) == self.limits:
            return replace(updated, title=updated.limits)
        return updated


def load_plans(path: Path):
    plans = [Plan(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    by_code = {plan.code: plan for plan in plans}
    if not plans or len(by_code) != len(plans):
        raise ValueError("Provide a nonempty list of plans with unique codes")
    return by_code


class Shop:
    def __init__(self, path, panel, plans, backend_id="demo", clock=time.time):
        self.panel = panel
        self.base_plans = plans
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=20)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS panels (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL,
                username TEXT NOT NULL UNIQUE, remote_id INTEGER,
                kind TEXT NOT NULL CHECK (kind IN ('timed', 'traffic')),
                seats INTEGER, quota INTEGER, expires_at INTEGER,
                revision INTEGER NOT NULL DEFAULT 1,
                synced_revision INTEGER NOT NULL DEFAULT 0,
                suspended INTEGER NOT NULL DEFAULT 0, manual_hold INTEGER NOT NULL DEFAULT 0,
                hold_pending INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS panels_owner ON panels(owner);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                owner INTEGER NOT NULL, panel_id TEXT REFERENCES panels(id),
                kind TEXT NOT NULL, title TEXT NOT NULL, days INTEGER, seats INTEGER,
                quota INTEGER, price INTEGER NOT NULL, currency TEXT NOT NULL,
                created_at INTEGER NOT NULL, paid_at INTEGER, payment_provider TEXT,
                payment_reference TEXT UNIQUE, applied_at INTEGER, plan_code TEXT, cancelled_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS plan_overrides (
                code TEXT PRIMARY KEY, kind TEXT NOT NULL, fields TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS plan_inventory (
                code TEXT PRIMARY KEY, definition TEXT,
                state TEXT NOT NULL CHECK (state IN ('active', 'inactive', 'archived'))
            );
            CREATE INDEX IF NOT EXISTS orders_panel ON orders(panel_id);
            CREATE INDEX IF NOT EXISTS orders_owner ON orders(owner);
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(orders)")}
            if "plan_code" not in order_columns:
                self.db.execute("ALTER TABLE orders ADD COLUMN plan_code TEXT")
            if "cancelled_at" not in order_columns:
                self.db.execute("ALTER TABLE orders ADD COLUMN cancelled_at INTEGER")
            panel_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(panels)")}
            if "manual_hold" not in panel_columns:
                self.db.execute("ALTER TABLE panels ADD COLUMN manual_hold INTEGER NOT NULL DEFAULT 0")
            if "hold_pending" not in panel_columns:
                self.db.execute("ALTER TABLE panels ADD COLUMN hold_pending INTEGER NOT NULL DEFAULT 0")
            self.db.execute(
                "INSERT OR IGNORE INTO settings VALUES ('backend_id', ?)", (backend_id,)
            )
            configured = self.db.execute(
                "SELECT value FROM settings WHERE name = 'backend_id'"
            ).fetchone()[0]
            if configured != backend_id:
                raise ValueError("Use a separate database for each PasarGuard backend")

    def now(self):
        return int(self.clock())

    def panels(self, owner):
        return self.db.execute(
            "SELECT * FROM panels WHERE owner = ? ORDER BY rowid DESC", (owner,)
        ).fetchall()

    def panel_for(self, owner, panel_id):
        panel = self.db.execute(
            "SELECT * FROM panels WHERE id = ? AND owner = ?", (panel_id, owner)
        ).fetchone()
        if panel is None:
            raise LookupError("پنل پیدا نشد.")
        return panel

    def order_for(self, owner, order_id):
        order = self.db.execute(
            "SELECT * FROM orders WHERE id = ? AND owner = ?", (order_id, owner)
        ).fetchone()
        if order is None:
            raise LookupError("سفارش پیدا نشد.")
        return order

    def inventory(self):
        plans = dict(self.base_plans)
        states = {}
        for row in self.db.execute("SELECT * FROM plan_inventory ORDER BY rowid"):
            if row["definition"] is not None:
                plans[row["code"]] = Plan(**json.loads(row["definition"]))
            states[row["code"]] = row["state"]
        for row in self.db.execute("SELECT * FROM plan_overrides"):
            original = plans.get(row["code"])
            if original is not None and original.kind == row["kind"]:
                plans[original.code] = original.edited(**json.loads(row["fields"]))
        return {code: (plan, states.get(code, "active")) for code, plan in plans.items()}

    def catalog(self):
        return {code: plan for code, (plan, _) in self.inventory().items()}

    def add_plan(self, plan):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if plan.code in self.inventory():
                raise LookupError("این پلن قبلاً ثبت شده.")
            self.db.execute(
                "INSERT INTO plan_inventory (code, definition, state) VALUES (?, ?, 'active')",
                (plan.code, json.dumps(asdict(plan))),
            )

    def set_plan_state(self, code, state):
        transitions = {
            "active": {"inactive", "archived"},
            "inactive": {"active", "archived"},
            "archived": {"inactive"},
        }
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            item = self.inventory().get(code)
            if item is None:
                raise LookupError("پلن پیدا نشد.")
            old = item[1]
            if old == state:
                return
            if state not in transitions[old]:
                raise LookupError("وضعیت پلن تغییر کرده. دوباره صفحهٔ پلن رو باز کن.")
            self.db.execute("""
                INSERT INTO plan_inventory (code, state) VALUES (?, ?)
                ON CONFLICT(code) DO UPDATE SET state = excluded.state
            """, (code, state))

    def edit_plan(self, code, field, value):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            plan = self.catalog().get(code)
            if plan is None or field not in plan.editable_fields:
                raise LookupError("این ویژگی برای پلن در دسترس نیست.")
            updated = plan.edited(**{field: value})
            row = self.db.execute(
                "SELECT fields FROM plan_overrides WHERE code = ? AND kind = ?", (code, plan.kind)
            ).fetchone()
            overrides = json.loads(row["fields"]) if row else {}
            overrides[field] = value
            if field != "title" and "title" in overrides and updated.title != plan.title:
                overrides["title"] = updated.title
            self.db.execute("""
                INSERT INTO plan_overrides (code, kind, fields) VALUES (?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET kind = excluded.kind, fields = excluded.fields
            """, (code, plan.kind, json.dumps(overrides)))
            return updated

    def available_plans(self, panel=None):
        inventory = self.inventory()
        enabled = [plan for plan, state in inventory.values() if state == "active"]
        if panel is None:
            return enabled
        if panel["manual_hold"]:
            return []
        compatible = [
            plan for plan in enabled
            if plan.kind == panel["kind"] and plan.seats == panel["seats"]
        ]
        if compatible:
            return compatible

        # A capacity change applies to new panels. Keep a renewal available for older panels.
        previous = self.db.execute("""
            SELECT * FROM orders WHERE panel_id = ? AND paid_at IS NOT NULL
            ORDER BY paid_at DESC, rowid DESC LIMIT 1
        """, (panel["id"],)).fetchone()
        if previous is None:
            return []
        code = previous["plan_code"]
        if code is None:
            # Older installations recorded the selected plan's terms before storing plan codes.
            matching = [
                plan.code for plan in self.base_plans.values()
                if plan.kind == previous["kind"] and plan.title == previous["title"]
                and plan.days == previous["days"] and plan.seats == previous["seats"]
            ]
            code = matching[0] if len(matching) == 1 else None
        current, _ = inventory.get(code, (None, None))
        if current is not None and current.kind == panel["kind"]:
            return [current.edited(seats=panel["seats"])]
        return [Plan(
            code=code or "legacy-renewal", kind=panel["kind"], title=previous["title"],
            days=previous["days"], seats=panel["seats"], price=previous["price"],
            currency=previous["currency"], gb=previous["quota"] // GB if previous["quota"] else None,
        )]

    def new_order(self, owner, plan_code, request_key, panel_id=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute(
                "SELECT id, owner FROM orders WHERE request_key = ?", (request_key,)
            ).fetchone()
            if previous:
                if previous["owner"] != owner:
                    raise LookupError("سفارش پیدا نشد.")
                return previous["id"]
            panel = self.panel_for(owner, panel_id) if panel_id else None
            if panel is not None and panel["remote_id"] is None:
                raise LookupError("ابتدا باید پنل ساخته بشه.")
            plan = next((plan for plan in self.available_plans(panel) if plan.code == plan_code), None)
            if plan is None:
                raise LookupError("این پلن برای سفارش در دسترس نیست.")
            order_id = uuid4().hex
            self.db.execute("""
                INSERT INTO orders (
                    id, request_key, owner, panel_id, kind, title, days, seats,
                    quota, price, currency, created_at, plan_code
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                order_id, request_key, owner, panel_id, plan.kind, plan.title, plan.days,
                plan.seats, plan.gb * GB if plan.gb else None, plan.price,
                plan.currency, self.now(), plan.code,
            ))
            return order_id

    def accept_test_payment(self, owner, order_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.order_for(owner, order_id)
            if order["cancelled_at"] is not None:
                raise LookupError("این سفارش لغو شده.")
            if order["paid_at"] is not None:
                return order["panel_id"]
            now = self.now()
            panel_id = order["panel_id"] or order_id
            if order["panel_id"] is None:
                expiry = now + order["days"] * DAY if order["kind"] == "timed" else None
                if expiry is not None and expiry > MAX_EXPIRY:
                    raise LookupError("تاریخ پایان پلن خارج از محدودهٔ قابل ثبت است.")
                self.db.execute("""
                    INSERT INTO panels (id, owner, username, kind, seats, quota, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    panel_id, owner, f"pg_{panel_id[:24]}", order["kind"],
                    order["seats"], order["quota"], expiry,
                ))
            else:
                panel = self.panel_for(owner, panel_id)
                if panel["manual_hold"]:
                    raise LookupError("پنل به درخواست مدیر تعلیق شده.")
                expiry, quota = panel["expires_at"], panel["quota"]
                if panel["kind"] == "timed":
                    expiry = max(now, expiry) + order["days"] * DAY
                    if expiry > MAX_EXPIRY:
                        raise LookupError("تاریخ پایان پلن خارج از محدودهٔ قابل ثبت است.")
                else:
                    quota += order["quota"]
                    if quota > MAX_SQL_INTEGER:
                        raise LookupError("مجموع حجم از ظرفیت قابل ثبت بیشتره.")
                self.db.execute("""
                    UPDATE panels
                    SET expires_at = ?, quota = ?, revision = revision + 1
                    WHERE id = ?
                """, (expiry, quota, panel_id))
            self.db.execute("""
                UPDATE orders
                SET panel_id = ?, paid_at = ?, payment_provider = ?, payment_reference = ?
                WHERE id = ?
            """, (panel_id, now, "simulator", f"test:{order_id}", order_id))
            return panel_id

    def reconcile(self, panel_id):
        # A write lock serializes panel changes from concurrent checkout and expiry checks.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            panel = self.db.execute("SELECT * FROM panels WHERE id = ?", (panel_id,)).fetchone()
            suspend = bool(panel["manual_hold"]) or (
                panel["expires_at"] is not None and panel["expires_at"] <= self.now()
            )
            if panel["synced_revision"] == panel["revision"] and bool(panel["suspended"]) == suspend:
                return True
            try:
                remote_id = self.panel.apply(panel, suspend)["id"]
            except (RemoteError, ValueError, KeyError, TypeError) as error:
                message = str(error) if isinstance(error, RemoteError) else "PasarGuard could not apply panel state"
                self.db.execute("UPDATE panels SET last_error = ? WHERE id = ?", (message, panel_id))
                return False
            self.db.execute("""
                UPDATE panels SET remote_id = ?, synced_revision = revision, suspended = ?,
                    hold_pending = 0, last_error = NULL
                WHERE id = ?
            """, (remote_id, suspend, panel_id))
            self.db.execute("""
                UPDATE orders SET applied_at = ?
                WHERE panel_id = ? AND paid_at IS NOT NULL AND applied_at IS NULL
            """, (self.now(), panel_id))
            return True

    def reconcile_pending(self):
        now = self.now()
        pending = self.db.execute("""
            SELECT id FROM panels
            WHERE synced_revision != revision OR (suspended = 0 AND expires_at <= ?)
            ORDER BY (expires_at IS NOT NULL AND expires_at <= ?) DESC
        """, (now, now)).fetchall()
        return {row["id"]: self.reconcile(row["id"]) for row in pending}

    def issue_password(self, owner, panel_id):
        panel = self.panel_for(owner, panel_id)
        if (
            panel["remote_id"] is None
            or panel["manual_hold"]
            or (panel["expires_at"] is not None and panel["expires_at"] <= self.now())
        ):
            raise LookupError("این پنل فعلاً برای ورود فعال نیست.")
        return self.panel.issue_password(panel)

    def admin_order(self, order_id):
        order = self.db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise LookupError("سفارش پیدا نشد.")
        return order

    def admin_orders(self, status, offset, limit, owner=None):
        if status not in ORDER_FILTERS:
            raise LookupError("فیلتر سفارش معتبر نیست.")
        return self.db.execute(f"""
            SELECT * FROM orders WHERE ({ORDER_FILTERS[status]}) AND (? IS NULL OR owner = ?)
            ORDER BY rowid DESC LIMIT ? OFFSET ?
        """, (owner, owner, limit, offset)).fetchall()

    def cancel_unpaid_order(self, order_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.admin_order(order_id)
            if order["paid_at"] is not None:
                raise LookupError("سفارش پرداخت‌شده از این بخش قابل لغو نیست.")
            self.db.execute(
                "UPDATE orders SET cancelled_at = ? WHERE id = ? AND cancelled_at IS NULL",
                (self.now(), order_id),
            )

    def admin_panel(self, panel_id):
        panel = self.db.execute("SELECT * FROM panels WHERE id = ?", (panel_id,)).fetchone()
        if panel is None:
            raise LookupError("پنل پیدا نشد.")
        return panel

    def admin_panels(self, offset, limit, owner=None, username=None):
        return self.db.execute("""
            SELECT * FROM panels
            WHERE (? IS NULL OR owner = ?) AND (? IS NULL OR username = ?)
            ORDER BY rowid DESC LIMIT ? OFFSET ?
        """, (owner, owner, username, username, limit, offset)).fetchall()

    def set_panel_hold(self, panel_id, hold):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.admin_panel(panel_id)
            self.db.execute("""
                UPDATE panels SET manual_hold = ?, hold_pending = 1, revision = revision + 1
                WHERE id = ? AND manual_hold != ?
            """, (hold, panel_id, hold))
        return self.reconcile(panel_id)

    def customers(self, offset, limit, owner=None):
        return self.db.execute("""
            SELECT customer.owner, customer.orders,
                (SELECT COUNT(*) FROM panels WHERE owner = customer.owner) AS panels
            FROM (SELECT owner, COUNT(*) AS orders, MAX(rowid) AS latest FROM orders
                WHERE (? IS NULL OR owner = ?) GROUP BY owner) AS customer
            ORDER BY customer.latest DESC LIMIT ? OFFSET ?
        """, (owner, owner, limit, offset)).fetchall()

    def summary(self):
        return self.db.execute("""
            SELECT (SELECT COUNT(*) FROM orders) AS orders,
                (SELECT COUNT(DISTINCT owner) FROM orders) AS customers,
                (SELECT COUNT(*) FROM panels) AS panels,
                (SELECT COUNT(*) FROM orders WHERE paid_at IS NOT NULL AND applied_at IS NULL) AS pending
        """).fetchone()
