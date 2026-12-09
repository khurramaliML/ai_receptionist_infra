import os
import re
from functools import lru_cache

from dotenv import dotenv_values
from pydantic import EmailStr, Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    supabase_url: HttpUrl
    supabase_publishable_key: SecretStr
    supabase_secret_key: SecretStr
    resend_api_key: SecretStr
    host_email: EmailStr
    email_max_retries: int = Field(default=2, ge=0)
    email_worker_requests_per_second: float = Field(default=5, gt=0, le=100)
    max_body_bytes: int = Field(default=1_048_576, ge=1, le=5_000_000)
    after_hours_buffer_minutes: int = Field(default=5, ge=0)

    @field_validator("supabase_publishable_key", "supabase_secret_key", "resend_api_key")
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
