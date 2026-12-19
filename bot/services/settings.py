"""Settings the admin changes inside the bot, stored in the `settings` table with code defaults."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import select

from bot.db import SessionMaker
from bot.db.models import Setting
from bot.utils import InvalidNumber, parse_positive_int


@dataclass(frozen=True, slots=True)
class SettingSpec:
    key: str
    label: str
    default: Any
    parse: Callable[[str], Any]
    help: str


def _text(max_len: int) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        value = raw.strip()
        if not value or len(value) > max_len:
            raise ValueError(f"متن باید بین ۱ تا {max_len} نویسه باشد.")
        return value

    return parse


def _card_number(raw: str) -> str:
    digits = "".join(ch for ch in raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")) if ch.isdigit())
    if len(digits) != 16:
        raise ValueError("شماره کارت باید ۱۶ رقم باشد.")
    return digits


def _amount(raw: str) -> int:
    try:
        return parse_positive_int(raw)
    except InvalidNumber:
        raise ValueError("یک عدد صحیح مثبت به تومان بفرستید.") from None


def _amount_list(raw: str) -> list[int]:
    parts = [part for part in raw.replace("،", " ").replace("\n", " ").split(" ") if part.strip()]
    try:
        values = [parse_positive_int(part) for part in parts]
    except InvalidNumber:
        raise ValueError("مبالغ را با فاصله جدا کنید، مثلاً: 250000 500000 1000000") from None
    if not 1 <= len(values) <= 8:
        raise ValueError("بین ۱ تا ۸ مبلغ بفرستید.")
    return values


def _channels(raw: str) -> list[str]:
    value = raw.strip()
    if value in ("-", "0", "خالی"):
        return []
    channels = []
    for part in value.replace(",", " ").split():
        part = part.strip()
        if part.startswith("https://t.me/"):
            part = "@" + part.removeprefix("https://t.me/").strip("/")
        if not (part.startswith("@") or part.lstrip("-").isdigit()):
            raise ValueError("هر کانال را به شکل @username یا آیدی عددی بفرستید. برای حذف همه، - بفرستید.")
        channels.append(part)
    return channels


SPECS: dict[str, SettingSpec] = {
    spec.key: spec
    for spec in (
        SettingSpec("card_number", "شماره کارت", "", _card_number, "۱۶ رقم شماره کارت مقصد"),
        SettingSpec("card_holder", "نام صاحب کارت", "", _text(64), "نامی که کاربر هنگام واریز می‌بیند"),
        SettingSpec("card_bank", "نام بانک", "", _text(32), "مثلاً ملت"),
        SettingSpec(
            "required_channels",
            "کانال‌های عضویت اجباری",
            [],
            _channels,
            "با فاصله جدا کنید؛ مثلاً @mychannel. برای غیرفعال کردن، - بفرستید. ربات باید در کانال ادمین باشد.",
        ),
        SettingSpec(
            "topup_presets",
            "مبالغ آماده شارژ",
            [250_000, 500_000, 1_000_000, 2_000_000],
            _amount_list,
            "به تومان و با فاصله جدا",
        ),
        SettingSpec("topup_min", "حداقل شارژ", 250_000, _amount, "به تومان"),
        SettingSpec("topup_max", "حداکثر شارژ", 50_000_000, _amount, "به تومان"),
        SettingSpec(
            "guide_text",
            "متن راهنما",
            "راهنمای استفاده هنوز تنظیم نشده است.",
            _text(3500),
            "متنی که با دکمه راهنما نمایش داده می‌شود",
        ),
    )
}


class SettingsService:
    def __init__(self, sm: SessionMaker):
        self._sm = sm
        self._cache: dict[str, Any] | None = None

    async def _load(self) -> dict[str, Any]:
        if self._cache is None:
            async with self._sm() as session:
                rows = await session.scalars(select(Setting))
                self._cache = {row.key: row.value for row in rows}
        return self._cache

    async def get(self, key: str) -> Any:
        spec = SPECS[key]
        values = await self._load()
        return values.get(key, spec.default)

    async def set_raw(self, key: str, raw: str) -> Any:
        """Parse an admin's input for `key` and store it. Raises ValueError with a Persian message."""
        value = SPECS[key].parse(raw)
        await self.set(key, value)
        return value

    async def set(self, key: str, value: Any) -> None:
        async with self._sm.begin() as session:
            await session.merge(Setting(key=key, value=value))
        self._cache = None

    async def card_ready(self) -> bool:
        return bool(await self.get("card_number")) and bool(await self.get("card_holder"))
