from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.models.tenant import Tenant
from app.models.retell import CustomAnalysisData, RetellCall
from app.values import e164_phone, https_url

_REQUEST_TYPES = {
    "booking": "booking",
    "rescheduling": "rescheduling",
    "cancellation": "cancellation",
}


def normalize_request_type(value: str | None) -> str | None:
    if value is None:
        return None
    return _REQUEST_TYPES.get(value.strip().casefold())


def display_call_flag(value: str) -> str:
    if value.casefold() == "none":
        return "Not Available"
    return value


def build_context(call: RetellCall, analysis: CustomAnalysisData, tenant: Tenant) -> dict[str, str]:
    return {
        "caller_name": analysis.caller_name,
        "caller_phone": analysis.caller_phone,
        "caller_phone_e164": e164_phone(analysis.caller_phone),
        "call_summary": call.call_analysis.call_summary,
        "call_score": analysis.call_score,
        "call_flag": display_call_flag(analysis.call_flag),
        "call_datetime": format_call_datetime(call.start_timestamp, tenant.timezone),
        "request_type": analysis.request_type or "",
        "requested_service": analysis.requested_service,
        "preferred_time": analysis.preferred_time,
        "Booking_Confirmed": "Yes" if analysis.booking_confirmed else "No",
        "next_step": analysis.next_step,
        "call_details_url": https_url(call.recording_url),
        "appointment_date": analysis.appointment_date,
        "appointment_time": analysis.appointment_time,
        "appointment_timezone": analysis.appointment_timezone,
        "confirmed_appointment_date": analysis.confirmed_appointment_date,
        "confirmed_appointment_time": analysis.confirmed_appointment_time,
        "previous_appointment_date": analysis.previous_appointment_date,
        "previous_appointment_time": analysis.previous_appointment_time,
        "previous_appointment_timezone": analysis.previous_appointment_timezone,
        "cancelled_appointment_date": analysis.cancelled_appointment_date,
        "cancelled_appointment_time": analysis.cancelled_appointment_time,
        "booking_details_url": tenant.booking_details_url,
        "reschedule_url": tenant.reschedule_url,
        "cancellation_url": tenant.cancellation_url,
        "booking_url": tenant.booking_url,
        "business_name": tenant.name,
        "business_address": tenant.address,
        "spa_phone": tenant.business_phone,
        "spa_phone_e164": e164_phone(tenant.business_phone),
    }


def format_call_datetime(timestamp_ms: int | None, timezone_name: str) -> str:
    if timestamp_ms is None:
        return ""
    try:
        moment = datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).astimezone(ZoneInfo(timezone_name))
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.strftime("%b %d, %Y, %I:%M %p %Z")
