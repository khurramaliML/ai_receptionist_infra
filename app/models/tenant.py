from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.values import https_url


class TenantPreferences(BaseModel):
    model_config = ConfigDict(extra="ignore")

    outbound_call_reminder: bool = False
    outbound_sms_reminder: bool = False
    reminder_timing_hours: int = Field(default=24, ge=1, le=168)

    @field_validator("outbound_call_reminder", "outbound_sms_reminder", mode="before")
    @classmethod
    def preference_flag(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        raise ValueError("must be a boolean")

    @field_validator("reminder_timing_hours", mode="before")
    @classmethod
    def timing_hours(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("must be an integer")
        return value


class Tenant(BaseModel):
    id: UUID
    name: str = Field(min_length=1, max_length=200)
    address: str
    business_phone: str
    timezone: str
    owner_email: EmailStr
    email_from_name: str = Field(min_length=1, max_length=200)
    booking_url: str = ""
    reschedule_url: str = ""
    cancellation_url: str = ""
    booking_details_url: str = ""
    outbound_phone_number: str | None = None
    preferences: TenantPreferences = Field(default_factory=TenantPreferences)

    @field_validator("preferences", mode="before")
    @classmethod
    def preference_object(cls, value: object) -> object:
        if value is None:
            return {}
        return value

    @field_validator("outbound_phone_number", mode="before")
    @classmethod
    def outbound_number(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("must be text")
        stripped = value.strip()
        return stripped or None

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return value

    @field_validator("booking_url", "reschedule_url", "cancellation_url", "booking_details_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        normalized = https_url(value)
        if value and not normalized:
            raise ValueError("must be an https URL")
        return normalized
