import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .panel import RemoteError


GB = 1_000_000_000
DAY = 86_400
MAX_SQL_INTEGER = 2**63 - 1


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
            if not (positive(self.days) and positive(self.seats) and self.gb is None):
                raise ValueError(f"{self.code} needs days and seats")
        elif self.kind == "traffic":
            if not (
                positive(self.gb) and self.gb * GB <= MAX_SQL_INTEGER
                and self.days is None and self.seats is None
            ):
                raise ValueError(f"{self.code} needs a traffic allowance in GB")
        else:
            raise ValueError(f"Unknown plan kind {self.kind}")


def load_plans(path: Path):
    plans = [Plan(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    by_code = {plan.code: plan for plan in plans}
    if not plans or len(by_code) != len(plans):
        raise ValueError("Provide a nonempty list of plans with unique codes")
    return by_code


class Shop:
    def __init__(self, path, panel, plans, backend_id="demo", clock=time.time):
        self.panel = panel
        self.plans = plans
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
                suspended INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS panels_owner ON panels(owner);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                owner INTEGER NOT NULL, panel_id TEXT REFERENCES panels(id),
                kind TEXT NOT NULL, title TEXT NOT NULL, days INTEGER, seats INTEGER,
                quota INTEGER, price INTEGER NOT NULL, currency TEXT NOT NULL,
                created_at INTEGER NOT NULL, paid_at INTEGER, payment_provider TEXT,
                payment_reference TEXT UNIQUE, applied_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS orders_panel ON orders(panel_id);
        """)
        with self.db:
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

    def available_plans(self, panel=None):
        if panel is None:
            return list(self.plans.values())
        return [
            plan for plan in self.plans.values()
            if plan.kind == panel["kind"] and plan.seats == panel["seats"]
        ]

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
            plan = self.plans.get(plan_code)
            if plan is None or plan not in self.available_plans(panel):
                raise LookupError("این پلن برای سفارش در دسترس نیست.")
            order_id = uuid4().hex
            self.db.execute("""
                INSERT INTO orders (
                    id, request_key, owner, panel_id, kind, title, days, seats,
                    quota, price, currency, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                order_id, request_key, owner, panel_id, plan.kind, plan.title, plan.days,
                plan.seats, plan.gb * GB if plan.gb else None, plan.price,
                plan.currency, self.now(),
            ))
            return order_id

    def accept_test_payment(self, owner, order_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.order_for(owner, order_id)
            if order["paid_at"] is not None:
                return order["panel_id"]
            now = self.now()
            panel_id = order["panel_id"] or order_id
            if order["panel_id"] is None:
                expiry = now + order["days"] * DAY if order["kind"] == "timed" else None
                self.db.execute("""
                    INSERT INTO panels (id, owner, username, kind, seats, quota, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    panel_id, owner, f"pg_{panel_id[:24]}", order["kind"],
                    order["seats"], order["quota"], expiry,
                ))
            else:
                panel = self.panel_for(owner, panel_id)
                expiry, quota = panel["expires_at"], panel["quota"]
                if panel["kind"] == "timed":
                    expiry = max(now, expiry) + order["days"] * DAY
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
            suspend = panel["expires_at"] is not None and panel["expires_at"] <= self.now()
            if panel["synced_revision"] == panel["revision"] and bool(panel["suspended"]) == suspend:
                return True
            try:
                remote_id = self.panel.apply(panel, suspend)["id"]
            except (RemoteError, ValueError, KeyError, TypeError) as error:
                message = str(error) if isinstance(error, RemoteError) else "PasarGuard could not apply panel state"
                self.db.execute("UPDATE panels SET last_error = ? WHERE id = ?", (message, panel_id))
                return False
            self.db.execute("""
                UPDATE panels SET remote_id = ?, synced_revision = revision, suspended = ?, last_error = NULL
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
            or (panel["expires_at"] is not None and panel["expires_at"] <= self.now())
        ):
            raise LookupError("این پنل فعلاً برای ورود فعال نیست.")
        return self.panel.issue_password(panel)
