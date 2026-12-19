from datetime import UTC, datetime

import pytest

from bot.pasarguard import generate_password
from bot.utils import (
    InvalidNumber,
    bytes_text,
    fa_int,
    gregorian_to_jalali,
    jalali_date,
    parse_positive_int,
    toman,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("100", 100),
        ("۱۰۰", 100),
        ("١٠٠", 100),
        ("250,000", 250_000),
        ("۲۵۰٬۰۰۰", 250_000),
        ("250 000", 250_000),
        ("۲۵۰٬۰۰۰ تومان", 250_000),
        ("150 گیگ", 150),
        (" 42 ", 42),
    ],
)
def test_parse_positive_int_accepts(raw, expected):
    assert parse_positive_int(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "-5", "100.5", "۱۰۰٫۵", "abc", "1e3", "۱۰۰ لیتر", None, "99999999999999"])
def test_parse_positive_int_rejects(raw):
    with pytest.raises(InvalidNumber):
        parse_positive_int(raw)


def test_persian_formatting():
    assert fa_int(250_000) == "۲۵۰٬۰۰۰"
    assert toman(1_000_000) == "۱٬۰۰۰٬۰۰۰ تومان"
    assert bytes_text(None) == "نامحدود"
    assert bytes_text(100 * 1024**3) == "۱۰۰ گیگابایت"
    assert bytes_text(int(1.5 * 1024**3)) == "۱٫۵ گیگابایت"


@pytest.mark.parametrize(
    ("gregorian", "jalali"),
    [
        ((2026, 12, 17), (1405, 9, 26)),
        ((2026, 3, 21), (1405, 1, 1)),
        ((2025, 3, 20), (1403, 12, 30)),  # 1403 is a leap year
        ((2024, 3, 20), (1403, 1, 1)),
    ],
)
def test_gregorian_to_jalali(gregorian, jalali):
    assert gregorian_to_jalali(*gregorian) == jalali


def test_jalali_date_uses_tehran_time():
    # 22:00 UTC on 20 Dec is already 21 Dec (30 Azar) in Tehran.
    assert jalali_date(datetime(2026, 12, 20, 22, 0, tzinfo=UTC)) == "۳۰ آذر ۱۴۰۵"


def test_generated_password_meets_pasarguard_rules():
    import re

    for _ in range(200):
        pw = generate_password()
        assert len(pw) >= 12
        assert len(re.findall(r"\d", pw)) >= 2
        assert len(re.findall(r"[A-Z]", pw)) >= 2
        assert len(re.findall(r"[a-z]", pw)) >= 2
        assert re.search(r"[!@#$%^&*()\-_=+\[\]{}|;:,.<>?/~`]", pw)
        assert '"' not in pw and "<" not in pw and "&" not in pw
