from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import EmailStr, Field, SecretStr, TypeAdapter, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.values import e164_phone, https_url

_email_adapter = TypeAdapter(EmailStr)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    retell_api_key: SecretStr
    resend_api_key: SecretStr
    host_email: str = Field(min_length=3, max_length=320)
    owner_email: EmailStr
    spa_phone: str = Field(default="", max_length=40)
    spa_phone_e164: str = ""
    spa_timezone: str = "America/New_York"
    booking_url: str = ""
    reschedule_url: str = ""
    cancellation_url: str = ""
    booking_details_url: str = ""
    max_body_bytes: int = Field(default=1_048_576, ge=1, le=5_000_000)

    @field_validator("retell_api_key", "resend_api_key")
    @classmethod
    def secret_present(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("required")
        return value

    @field_validator("host_email")
    @classmethod
    def host_email_address(cls, value: str) -> str:
        address = _address_from_from_header(value)
        _email_adapter.validate_python(address)
        return value.strip()

    @field_validator("spa_timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return value

    @field_validator("spa_phone_e164")
    @classmethod
    def phone_is_e164(cls, value: str) -> str:
        if not value:
            return ""
        normalized = e164_phone(value)
        if not normalized:
            raise ValueError("must be E.164")
        return normalized

    @field_validator(
        "booking_url",
        "reschedule_url",
        "cancellation_url",
        "booking_details_url",
    )
    @classmethod
    def https_setting(cls, value: str) -> str:
        if not value:
            return ""
        normalized = https_url(value)
        if not normalized:
            raise ValueError("must be an https URL")
        return normalized


def _address_from_from_header(value: str) -> str:
    text = value.strip()
    if "<" in text and text.endswith(">"):
        start = text.rfind("<")
        return text[start + 1 : -1].strip()
    return text


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        names = []
        for error in exc.errors():
            location = error.get("loc", ())
            if location:
                names.append(str(location[0]))
        fields = ", ".join(names) if names else "configuration"
        raise SystemExit(f"Invalid configuration: {fields}") from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()
