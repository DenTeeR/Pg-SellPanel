"""Input parsing and display formatting: Persian digits, Toman amounts, sizes and Jalali dates."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
GIB = 1024**3

_TO_ASCII = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_TO_PERSIAN = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
# Thousands separators people type: comma, Persian thousands separator, Arabic comma, dots-as-groups are NOT
# accepted (ambiguous with decimals), spaces, underscores and zero-width non-joiners.
_SEPARATORS = re.compile(r"[,\u066c\u060c\s_\u200c]")

JALALI_MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)


class InvalidNumber(ValueError):
    pass


def parse_positive_int(text: str | None, *, max_value: int = 10**12) -> int:
    """Parse a whole positive number typed by a user, in Persian, Arabic or Latin digits.

    Accepts thousands separators; rejects decimals, signs, zero and anything else.
    """
    if text is None:
        raise InvalidNumber("empty")
    cleaned = _SEPARATORS.sub("", text.translate(_TO_ASCII))
    for suffix in ("تومان", "گیگابایت", "گیگ", "gb", "GB", "Gb"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    if not cleaned.isascii() or not cleaned.isdigit():
        raise InvalidNumber(text)
    value = int(cleaned)
    if value <= 0 or value > max_value:
        raise InvalidNumber(text)
    return value


def fa_digits(value: object) -> str:
    return str(value).translate(_TO_PERSIAN)


def fa_int(value: int) -> str:
    """12345 -> '۱۲٬۳۴۵'."""
    return fa_digits(f"{value:,}").replace(",", "٬")


def toman(value: int) -> str:
    return f"{fa_int(value)} تومان"


def gb_text(gb: int | None) -> str:
    return "نامحدود" if gb is None else f"{fa_int(gb)} گیگابایت"


def bytes_text(value: int | None) -> str:
    if value is None:
        return "نامحدود"
    gb = value / GIB
    if gb >= 100 or gb == int(gb):
        return f"{fa_int(round(gb))} گیگابایت"
    return f"{fa_digits(f'{gb:.2f}'.rstrip('0').rstrip('.')).replace('.', '٫')} گیگابایت"


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian date to Jalali (algorithm from jalaali-js)."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + g_d_m[gm - 1]
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return jy, jm, jd


def jalali_date(moment: datetime, *, with_time: bool = False) -> str:
    local = moment.astimezone(TEHRAN)
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    text = f"{fa_digits(jd)} {JALALI_MONTHS[jm - 1]} {fa_digits(jy)}"
    if with_time:
        text += f"، ساعت {fa_digits(local.strftime('%H:%M'))}"
    return text


def utcnow() -> datetime:
    return datetime.now(UTC)


def esc(value: object) -> str:
    """Escape user-supplied text for Telegram HTML parse mode."""
    return html.escape(str(value), quote=False)
