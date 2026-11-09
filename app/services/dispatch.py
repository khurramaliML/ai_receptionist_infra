import logging

from pydantic import EmailStr, TypeAdapter, ValidationError

from app.config import Settings
from app.models.retell import CallAnalyzedEvent, CustomAnalysisData
from app.services.context import build_context, normalize_request_type
from app.services.mailer import OutboundEmail, deliver
from app.services.rendering import render_template
from app.values import single_line

logger = logging.getLogger(__name__)

_email_adapter = TypeAdapter(EmailStr)

_SUMMARY = "owner-call-summary.html"
_OWNER_BOOKING = "owner-notification.html"
_CUSTOMER_BOOKING = "customer-confirmation.html"
_OWNER_RESCHEDULE = "owner-reschedule.html"
_CUSTOMER_RESCHEDULE = "customer-reschedule.html"
_OWNER_CANCELLATION = "owner-cancellation.html"
_CUSTOMER_CANCELLATION = "customer-cancellation.html"


def deliver_call_analyzed(event: CallAnalyzedEvent, settings: Settings) -> None:
    call_id = event.call.call_id
    try:
        emails = emails_for_event(event, settings)
    except Exception as exc:
        logger.error("email_dispatch_failed call_id=%s error_class=%s", call_id, type(exc).__name__)
        return
    deliver(emails, settings)


def emails_for_event(event: CallAnalyzedEvent, settings: Settings) -> list[OutboundEmail]:
    analysis = event.call.call_analysis.custom_analysis_data
    context = build_context(event.call, analysis, settings)
    caller = single_line(analysis.caller_name, 120) or "Unknown caller"
    request_label = single_line(analysis.request_type or "", 64) or "call"
    preferred = single_line(analysis.preferred_time, 120)

    emails = [
        _email(
            event,
            settings.owner_email,
            _SUMMARY,
            f"Call summary: {caller} — {request_label}",
            context,
        )
    ]

    request_type = normalize_request_type(analysis.request_type)
    if request_type == "booking" and analysis.booking_confirmed:
        emails.append(
            _email(
                event,
                settings.owner_email,
                _OWNER_BOOKING,
                f"New booking: {caller} — {preferred}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            analysis,
            _CUSTOMER_BOOKING,
            "Your appointment at Lumière is confirmed",
            context,
        )
    elif request_type == "rescheduling":
        emails.append(
            _email(
                event,
                settings.owner_email,
                _OWNER_RESCHEDULE,
                f"Appointment rescheduled — {caller}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            analysis,
            _CUSTOMER_RESCHEDULE,
            "Your Lumière appointment has been rescheduled",
            context,
        )
    elif request_type == "cancellation":
        emails.append(
            _email(
                event,
                settings.owner_email,
                _OWNER_CANCELLATION,
                f"Appointment cancelled — {caller}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            analysis,
            _CUSTOMER_CANCELLATION,
            "Your Lumière appointment has been cancelled",
            context,
        )
    return emails


def _append_customer(
    emails: list[OutboundEmail],
    event: CallAnalyzedEvent,
    analysis: CustomAnalysisData,
    template_name: str,
    subject: str,
    context: dict[str, str],
) -> None:
    recipient = customer_email(analysis.caller_email)
    if recipient is None:
        logger.info(
            "customer_email_missing call_id=%s template=%s",
            event.call.call_id,
            template_name,
        )
        return
    emails.append(_email(event, recipient, template_name, subject, context))


def customer_email(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(_email_adapter.validate_python(value))
    except ValidationError:
        return None


def _email(
    event: CallAnalyzedEvent,
    recipient: str,
    template_name: str,
    subject: str,
    context: dict[str, str],
) -> OutboundEmail:
    return OutboundEmail(
        call_id=event.call.call_id,
        template_name=template_name,
        to=recipient,
        subject=single_line(subject, 200),
        html=render_template(template_name, context),
    )
