from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_TEXT_LIMITS = {
    "caller_name": 200,
    "caller_phone": 40,
    "requested_service": 200,
    "preferred_time": 200,
    "appointment_date": 120,
    "appointment_time": 120,
    "appointment_timezone": 80,
    "confirmed_appointment_date": 120,
    "confirmed_appointment_time": 120,
    "previous_appointment_date": 120,
    "previous_appointment_time": 120,
    "previous_appointment_timezone": 80,
    "cancelled_appointment_date": 120,
    "cancelled_appointment_time": 120,
    "next_step": 2000,
    "call_score": 32,
    "call_flag": 64,
}

CALL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"


class CustomAnalysisData(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    request_type: Annotated[str, Field(max_length=64)] | None = None
    booking_confirmed: bool = False
    rescheduling_confirmed: bool = False
    cancellation_confirmed: bool = False
    booking_failed: bool = False
    caller_name: str = ""
    caller_phone: str = ""
    caller_email: Annotated[str, Field(max_length=320)] | None = None
    requested_service: str = ""
    preferred_time: str = ""
    appointment_date: str = ""
    appointment_time: str = ""
    appointment_timezone: str = ""
    confirmed_appointment_date: str = ""
    confirmed_appointment_time: str = ""
    previous_appointment_date: str = ""
    previous_appointment_time: str = ""
    previous_appointment_timezone: str = ""
    cancelled_appointment_date: str = ""
    cancelled_appointment_time: str = ""
    next_step: str = ""
    call_score: str = ""
    call_flag: str = ""

    @field_validator("request_type", mode="before")
    @classmethod
    def request_type_text(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        return stripped[:64] if stripped else None

    @field_validator(
        "booking_confirmed",
        "rescheduling_confirmed",
        "cancellation_confirmed",
        "booking_failed",
        mode="before",
    )
    @classmethod
    def confirmed_flag(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().casefold() == "true":
            return True
        return False

    @field_validator("caller_email", mode="before")
    @classmethod
    def email_text(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return stripped if len(stripped) <= 320 else None

    @field_validator(*_TEXT_LIMITS.keys(), mode="before")
    @classmethod
    def text_field(cls, value: object, info) -> str:
        if not isinstance(value, str):
            if isinstance(value, bool) or value is None:
                return ""
            if isinstance(value, int | float):
                value = str(value)
            else:
                return ""
        return value.strip()[: _TEXT_LIMITS[info.field_name]]


class CallAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    call_summary: Annotated[str, Field(max_length=20_000)] = ""
    custom_analysis_data: CustomAnalysisData = Field(default_factory=CustomAnalysisData)

    @field_validator("call_summary", mode="before")
    @classmethod
    def summary_text(cls, value: object) -> str:
        if not isinstance(value, str):
            return ""
        return value.strip()[:20_000]

    @field_validator("custom_analysis_data", mode="before")
    @classmethod
    def analysis_object(cls, value: object) -> object:
        if value is None:
            return {}
        return value


class RetellCall(BaseModel):
    model_config = ConfigDict(extra="ignore")

    call_id: Annotated[str, Field(pattern=CALL_ID_PATTERN)]
    agent_id: Annotated[str, Field(min_length=1, max_length=255)]
    call_status: Annotated[str, Field(max_length=64)] = "unknown"
    end_timestamp: Annotated[int, Field(ge=0, le=9_999_999_999_999)] | None = None
    start_timestamp: Annotated[int, Field(ge=0, le=9_999_999_999_999)] | None = None
    recording_url: Annotated[str, Field(max_length=2000)] | None = None
    disconnection_reason: Annotated[str, Field(max_length=64)] | None = None
    call_analysis: CallAnalysis

    @field_validator("start_timestamp", "end_timestamp", mode="before")
    @classmethod
    def timestamp_or_none(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return value

    @field_validator("recording_url", mode="before")
    @classmethod
    def recording_text(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        return stripped[:2000] if stripped else None

    @field_validator("disconnection_reason", mode="before")
    @classmethod
    def disconnection_text(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        return stripped[:64] if stripped else None


class CreditExhaustedCall(BaseModel):
    model_config = ConfigDict(extra="ignore")

    call_id: Annotated[str, Field(pattern=CALL_ID_PATTERN)]
    agent_id: Annotated[str, Field(min_length=1, max_length=255)]
    call_status: Literal["error"]
    disconnection_reason: Literal["credit_exhausted"]
    end_timestamp: Annotated[int, Field(ge=0, le=9_999_999_999_999)] | None = None
    start_timestamp: Annotated[int, Field(ge=0, le=9_999_999_999_999)] | None = None

    @field_validator("start_timestamp", "end_timestamp", mode="before")
    @classmethod
    def timestamp_or_none(cls, value: object) -> object:
        return None if value is None or value == "" else value


class CallAnalyzedEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event: Literal["call_analyzed"]
    call: RetellCall


class ChatAnalysis(CallAnalysis):
    call_summary: Annotated[str, Field(validation_alias="chat_summary", max_length=20_000)] = ""


class RetellChat(RetellCall):
    call_id: Annotated[str, Field(validation_alias="chat_id", pattern=CALL_ID_PATTERN)]
    call_status: Annotated[str, Field(validation_alias="chat_status", max_length=64)] = "unknown"
    call_analysis: ChatAnalysis = Field(validation_alias="chat_analysis")
    recording_url: Literal[None] = None


class ChatAnalyzedEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")
    event: Literal["chat_analyzed"]
    # Normalize chat fields for the existing email and persistence workflow.
    call: RetellChat = Field(validation_alias="chat")


class WebhookAccepted(BaseModel):
    status: Literal["accepted"]


class HealthResponse(BaseModel):
    status: Literal["ok"]
