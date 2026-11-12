from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.values import https_url


class Tenant(BaseModel):
    id: UUID
    name: str = Field(min_length=1, max_length=200)
    address: str
    business_phone: str
    timezone: str
    owner_email: EmailStr
    email_from_name: str = Field(min_length=1, max_length=200)
    retell_agent_id: str
    retell_secret_ref: str
    booking_url: str = ""
    reschedule_url: str = ""
    cancellation_url: str = ""
    booking_details_url: str = ""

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
