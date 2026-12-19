from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from typing_extensions import Annotated


class Config(BaseSettings):
    """Values read from the environment (or .env). Values the admin changes inside the bot live in the DB."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str
    admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    database_url: str = "postgresql+asyncpg://bot:bot@localhost:5432/bot"
    redis_url: str | None = None

    brand_name: str = "پنل نمایندگی"

    pasarguard_url: str
    pasarguard_api_key: str
    pasarguard_role_id: int
    pasarguard_verify_tls: bool = True
    pasarguard_timeout: float = 20.0
    # Address shown to resellers for logging in to their panel; defaults to pasarguard_url.
    panel_public_url: str | None = None
    panel_username_prefix: str = "rs"

    # Background job tuning.
    provision_max_attempts: int = 5
    draft_ttl_hours: int = 24
    topup_ttl_hours: int = 24

    @field_validator("admin_ids", mode="before")
    @classmethod
    def _split_ids(cls, value):
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [int(part) for part in value.replace(" ", "").split(",") if part]
        return value

    @field_validator("pasarguard_url", "panel_public_url")
    @classmethod
    def _strip_slash(cls, value):
        return value.rstrip("/") if value else value

    @field_validator("panel_username_prefix")
    @classmethod
    def _check_prefix(cls, value: str):
        if not value.isascii() or not value.isalnum() or not value.islower() or len(value) > 10:
            raise ValueError("panel_username_prefix must be 1-10 lowercase ASCII letters or digits")
        return value

    @property
    def login_url(self) -> str:
        return self.panel_public_url or self.pasarguard_url

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids


@lru_cache
def get_config() -> Config:
    return Config()  # type: ignore[call-arg]
