import os
import re
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values
from pydantic import EmailStr, Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    supabase_url: HttpUrl
    supabase_publishable_key: SecretStr
    supabase_secret_key: SecretStr
    resend_api_key: SecretStr
    weekly_report_invoke_secret: SecretStr
    reminder_invoke_secret: SecretStr
    reminder_max_attempts: int = Field(default=3, ge=1, le=10)
    host_email: EmailStr
    email_max_retries: int = Field(default=2, ge=0)
    email_worker_requests_per_second: float = Field(default=5, gt=0, le=100)
    email_webhook_drain_seconds: float = Field(default=8, gt=0, le=120)
    weekly_report_drain_seconds: float = Field(default=240, gt=0, le=300)
    report_timezone: str = "America/New_York"
    email_worker_drain_seconds: float = Field(default=3600, gt=0, le=86_400)
    max_body_bytes: int = Field(default=1_048_576, ge=1, le=5_000_000)
    after_hours_buffer_minutes: int = Field(default=5, ge=0)
    alerts_email_receivers: Annotated[list[EmailStr], NoDecode] = Field(default_factory=list)
    slack_retell_alert_webhook_url: HttpUrl | None = None
    credit_alert_cooldown_minutes: int = Field(default=60, ge=1, le=1440)
    webhook_alert_cooldown_minutes: int = Field(default=30, ge=1, le=1440)

    @field_validator("report_timezone")
    @classmethod
    def known_report_timezone(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("required")
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return name

    @field_validator("alerts_email_receivers", mode="before")
    @classmethod
    def split_alert_receivers(cls, value: object) -> object:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("alerts_email_receivers")
    @classmethod
    def unique_alert_receivers(cls, value: list[EmailStr]) -> list[EmailStr]:
        if len({str(address).casefold() for address in value}) != len(value):
            raise ValueError("duplicate alert receiver")
        return value

    @field_validator("slack_retell_alert_webhook_url", mode="before")
    @classmethod
    def blank_slack_webhook(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @field_validator("slack_retell_alert_webhook_url")
    @classmethod
    def slack_incoming_webhook(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is None:
            return None
        parsed = urlsplit(str(value))
        host_ok = parsed.scheme == "https" and (parsed.hostname or "").lower() == "hooks.slack.com"
        if not host_ok or not parsed.path.startswith("/services/"):
            raise ValueError("must be an https://hooks.slack.com/services/ webhook")
        return value

    @field_validator(
        "supabase_publishable_key", "supabase_secret_key", "resend_api_key",
        "weekly_report_invoke_secret", "reminder_invoke_secret",
    )
    @classmethod
    def secret_present(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("required")
        return value


def resolve_retell_secret(reference: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", reference):
        return None
    value = os.environ.get(reference)
    if value is None:
        value = dotenv_values(".env", interpolate=False).get(reference)
    return value if value and value.strip() else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
