from datetime import datetime, timezone
from decimal import Decimal

from .service import GB, plan_label, plan_limits


PAGE_SIZE = 8


def button(text, callback):
    return {"text": text, "callback_data": callback}


def home():
    return [button("منوی اصلی", "home")]


def page_row(page, has_next, prefix):
    row = []
    if page:
        row.append(button("صفحهٔ قبل", f"{prefix}{page - 1}"))
    if has_next:
        row.append(button("صفحهٔ بعد", f"{prefix}{page + 1}"))
    return [row] if row else []


def traffic_size(amount):
    text = f"{Decimal(amount) / GB:,.2f}".rstrip("0").rstrip(".")
    return f"{text} گیگ"


def order_amount(order):
    currency = "ریال" if order["currency"] == "IRR" else order["currency"]
    return f"{order['price']:,} {currency}"


def order_title(order):
    limits = plan_limits(
        order["kind"], order["days"], order["seats"], (order["quota"] or 0) // GB,
    )
    return plan_label(order["title"], limits)


def panel_summary(panel, account, now):
    status_by_code = {"active": "فعال", "disabled": "تعلیق‌شده", "limited": "حجم تمام شده"}
    status = status_by_code.get(account["status"], "نامشخص") if account else "وضعیت در دسترس نیست"
    if panel["remote_id"] is None:
        status = "در انتظار ساخت"
    if panel["manual_hold"]:
        status = "تعلیق مدیریتی"
    elif panel["expires_at"] is not None and panel["expires_at"] <= now:
        status = "دوره تمام شده"
    if panel["revision"] != panel["synced_revision"] or (
        panel["expires_at"] is not None and panel["expires_at"] <= now and not panel["suspended"]
    ):
        status += " · در انتظار همگام‌سازی"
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
    return lines
