import logging

from pydantic import EmailStr, TypeAdapter, ValidationError

from app.models.retell import CallAnalyzedEvent, ChatAnalyzedEvent, CustomAnalysisData
from app.models.tenant import Tenant
from app.services.context import build_context, normalize_request_type
from app.services.mailer import OutboundEmail
from app.services.rendering import render_template
from app.values import single_line

logger = logging.getLogger(__name__)

_email_adapter = TypeAdapter(EmailStr)

_SUMMARY = "owner-call-summary.html"
_SUMMARY_FAILED = "owner-call-summary-failed.html"
_OWNER_BOOKING = "owner-notification.html"
_OWNER_BOOKING_FAILED = "owner-notification-failed.html"
_CUSTOMER_BOOKING = "customer-confirmation.html"
_OWNER_RESCHEDULE = "owner-reschedule.html"
_CUSTOMER_RESCHEDULE = "customer-reschedule.html"
_OWNER_CANCELLATION = "owner-cancellation.html"
_CUSTOMER_CANCELLATION = "customer-cancellation.html"
_WEEKLY_REPORT = "weekly-report.html"


def weekly_report_email(recipient: str, subject: str, context: dict[str, str]) -> OutboundEmail:
    return _email("owner", recipient, _WEEKLY_REPORT, subject, context)


def emails_for_event(
    event: CallAnalyzedEvent | ChatAnalyzedEvent,
    tenant: Tenant,
    *,
    saved_email: str | None = None,
    include_summary: bool = True,
) -> list[OutboundEmail]:
    analysis = event.call.call_analysis.custom_analysis_data
    recipient = customer_email(analysis.caller_email)
    context = build_context(event.call, analysis, tenant)
    channel = "chat" if event.event == "chat_analyzed" else "call"
    context["channel"] = channel
    caller = single_line(analysis.caller_name, 120) or ("Unknown visitor" if channel == "chat" else "Unknown caller")
    request_label = single_line(analysis.request_type or "", 64) or channel
    preferred = single_line(analysis.preferred_time, 120)

    request_type = normalize_request_type(analysis.request_type)
    failed = _request_failed(request_type, analysis)
    summary_subject = f"{channel.capitalize()} summary: {caller} — {request_label}"
    emails: list[OutboundEmail] = []
    if include_summary:
        emails.append(
            _email(
                "owner",
                tenant.owner_email,
                _SUMMARY_FAILED if failed else _SUMMARY,
                f"[Action Required] Summary: {caller} — {request_label} not confirmed" if failed else summary_subject,
                context,
            )
        )

    if request_type == "booking" and analysis.booking_confirmed:
        emails.append(
            _email(
                "owner",
                tenant.owner_email,
                _OWNER_BOOKING,
                f"New booking: {caller} — {preferred}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            recipient,
            _CUSTOMER_BOOKING,
            f"Your appointment at {tenant.name} is confirmed",
            context,
        )
    elif request_type == "booking" and analysis.booking_failed:
        emails.append(
            _email(
                "owner",
                tenant.owner_email,
                _OWNER_BOOKING_FAILED,
                f"[Booking Request] New booking: {caller} — {preferred}",
                context,
            )
        )
    elif request_type == "rescheduling" and analysis.rescheduling_confirmed:
        emails.append(
            _email(
                "owner",
                tenant.owner_email,
                _OWNER_RESCHEDULE,
                f"Appointment rescheduled — {caller}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            recipient or customer_email(saved_email),
            _CUSTOMER_RESCHEDULE,
            f"Your {tenant.name} appointment has been rescheduled",
            context,
        )
    elif request_type == "cancellation" and analysis.cancellation_confirmed:
        emails.append(
            _email(
                "owner",
                tenant.owner_email,
                _OWNER_CANCELLATION,
                f"Appointment cancelled — {caller}",
                context,
            )
        )
        _append_customer(
            emails,
            event,
            recipient or customer_email(saved_email),
            _CUSTOMER_CANCELLATION,
            f"Your {tenant.name} appointment has been cancelled",
            context,
        )
    return emails


def _request_failed(request_type: str | None, analysis: CustomAnalysisData) -> bool:
    if request_type == "booking":
        return analysis.booking_failed and not analysis.booking_confirmed
    return False


def _append_customer(
    emails: list[OutboundEmail],
    event: CallAnalyzedEvent | ChatAnalyzedEvent,
    recipient: str | None,
    template_name: str,
    subject: str,
    context: dict[str, str],
) -> None:
    if recipient is None:
        logger.info(
            "customer_email_missing call_id=%s template=%s",
            event.call.call_id,
            template_name,
        )
    emails.append(_email("customer", recipient, template_name, subject, context))


def customer_email(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(_email_adapter.validate_python(value))
    except ValidationError:
        return None


def _email(
    recipient_role: str,
    recipient: str | None,
    template_name: str,
    subject: str,
    context: dict[str, str],
) -> OutboundEmail:
    return OutboundEmail(
        recipient_role=recipient_role,
        template_name=template_name,
        to=recipient,
        subject=single_line(subject, 200),
        html=render_template(template_name, context),
    )
