import logging
from datetime import UTC, datetime, timedelta
from random import uniform
from uuid import UUID
from zoneinfo import ZoneInfo

from postgrest.exceptions import APIError
from retell import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

from app.config import Settings, resolve_retell_secret
from app.database import (
    ReminderJobError,
    _contact_phone,
    active_tenant,
    claim_reminder_jobs,
    dialing_reminder_job,
    insert_reminder_job,
    reminder_booking_details,
    reminder_job,
    reminder_job_by_id,
    stored_retell_call_id,
    update_reminder_job,
    workspace_for_tenant,
)
from app.models.retell import CallAnalyzedEvent, ChatAnalyzedEvent
from app.models.tenant import Tenant
from app.models.workspace import TenantWorkspace
from app.services.context import normalize_request_type
from app.services.signature import retell_client
from app.values import single_line

logger = logging.getLogger(__name__)

CLAIM_LIMIT = 10
CLAIM_SECONDS = 120
_CHANNELS = (
    ("call", "outbound_call_reminder"),
    ("chat", "outbound_sms_reminder"),
)
_DEFINITE = (
    BadRequestError,
    AuthenticationError,
    PermissionDeniedError,
    NotFoundError,
    UnprocessableEntityError,
    ConflictError,
)


def is_reminder_outcome(event: CallAnalyzedEvent | ChatAnalyzedEvent) -> bool:
    call = event.call
    if event.event == "call_analyzed":
        return call.direction == "outbound"
    if call.direction == "outbound":
        return True
    return call.chat_type == "sms_chat" and _metadata_job_id(call.metadata) is not None


def queues_receptionist_emails(event: CallAnalyzedEvent | ChatAnalyzedEvent) -> bool:
    if not is_reminder_outcome(event):
        return True
    analysis = event.call.call_analysis.custom_analysis_data
    request_type = normalize_request_type(analysis.request_type)
    return (
        (request_type == "rescheduling" and analysis.rescheduling_confirmed)
        or (request_type == "cancellation" and analysis.cancellation_confirmed)
    )


def schedule_reminders(
    settings: Settings,
    tenant: Tenant,
    workspace: TenantWorkspace,
    event: CallAnalyzedEvent | ChatAnalyzedEvent,
) -> None:
    analysis = event.call.call_analysis.custom_analysis_data
    booking_id = analysis.booking_id.strip()
    previous_booking_id = analysis.previous_booking_id.strip()
    if not booking_id or len(booking_id) > 128:
        return
    if previous_booking_id and len(previous_booking_id) > 128:
        previous_booking_id = ""
    request_type = normalize_request_type(analysis.request_type)
    reminder_outcome = is_reminder_outcome(event)
    if request_type == "cancellation" and analysis.cancellation_confirmed:
        _cancel_booking(settings, tenant.id, booking_id)
        if previous_booking_id and previous_booking_id != booking_id:
            _cancel_booking(settings, tenant.id, previous_booking_id)
        return
    confirmed = (
        (not reminder_outcome and request_type == "booking" and analysis.booking_confirmed)
        or (request_type == "rescheduling" and analysis.rescheduling_confirmed)
    )
    if not confirmed:
        return
    starts_at = parse_appointment_start(analysis.appointment_starts_at, tenant.timezone)
    phone = _contact_phone(analysis.caller_phone)
    now = datetime.now(UTC)
    match_id = previous_booking_id if request_type == "rescheduling" and previous_booking_id else booking_id
    for kind, preference in _CHANNELS:
        enabled = getattr(tenant.preferences, preference)
        _schedule_channel(
            settings, tenant, workspace, booking_id, match_id, kind, enabled, starts_at, phone, now,
        )


def apply_reminder_outcome(
    settings: Settings, tenant: Tenant, event: CallAnalyzedEvent | ChatAnalyzedEvent,
) -> None:
    job = _outcome_job(settings, tenant.id, event)
    if job is None:
        logger.warning(
            "reminder_outcome_unmatched tenant_id=%s call_id=%s", tenant.id, event.call.call_id,
        )
        return
    last_retell_call = stored_retell_call_id(settings, tenant.id, event)
    if last_retell_call is None:
        raise ReminderJobError("retell call lookup")
    if job["status"] == "cancelled" or not job["is_active"]:
        _link_retell_call(settings, tenant, job, last_retell_call)
        return
    if event.event == "chat_analyzed":
        if job["status"] == "dialing":
            _complete_job(settings, tenant, job, last_retell_call)
        else:
            _link_retell_call(settings, tenant, job, last_retell_call)
        return
    failed = event.call.call_status == "error"
    if failed:
        _link_retell_call(settings, tenant, job, last_retell_call)
        _retry_or_fail(settings, job, event.call.disconnection_reason or "call_error")
        return
    if job["status"] in ("placed", "dialing", "claimed"):
        _complete_job(settings, tenant, job, last_retell_call)
        return
    _link_retell_call(settings, tenant, job, last_retell_call)


def dispatch_due_reminders(settings: Settings) -> int:
    rows = claim_reminder_jobs(settings, CLAIM_LIMIT, CLAIM_SECONDS)
    processed = 0
    for row in rows:
        try:
            _dispatch_job(settings, row)
        except Exception:
            logger.exception("reminder_dispatch_failed job_id=%s", row.get("id"))
            _retry_or_fail(settings, row, "dispatch_error", uncertain=True)
        processed += 1
    return processed


def parse_appointment_start(value: str, timezone_name: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
        except Exception:
            return None
    return parsed.astimezone(UTC)


def reminder_variables(job: dict) -> dict[str, str] | None:
    booking_id = single_line(str(job.get("booking_id") or ""), 128)
    if not booking_id:
        return None
    return {"booking_id": booking_id}


def _schedule_channel(
    settings: Settings,
    tenant: Tenant,
    workspace: TenantWorkspace,
    booking_id: str,
    match_id: str,
    kind: str,
    enabled: bool,
    starts_at: datetime | None,
    phone: str | None,
    now: datetime,
) -> None:
    existing = reminder_job(settings, tenant.id, match_id, kind)
    if existing is None and match_id != booking_id:
        existing = reminder_job(settings, tenant.id, booking_id, kind)
    if not enabled:
        if existing and existing["status"] == "pending":
            _mark_terminal(settings, existing, "skipped", "preference_disabled")
        return
    if starts_at is None or starts_at <= now or phone is None:
        if existing and existing["status"] == "pending":
            reason = "appointment_started" if starts_at is not None and starts_at <= now else "missing_schedule_input"
            _mark_terminal(settings, existing, "skipped", reason)
        return
    scheduled_for = starts_at - timedelta(hours=tenant.preferences.reminder_timing_hours)
    next_attempt = now if scheduled_for <= now else scheduled_for
    snapshot = {
        "booking_id": booking_id,
        "workspace_id": str(workspace.id),
        "scheduled_for": scheduled_for.isoformat(),
        "updated_at": now.isoformat(),
    }
    if existing is None:
        try:
            insert_reminder_job(settings, {
                "tenant_id": str(tenant.id),
                "reminder_kind": kind,
                "status": "pending",
                "is_active": True,
                "attempt_count": 0,
                "next_attempt_at": next_attempt.isoformat(),
                **snapshot,
            })
            return
        except APIError as exc:
            if exc.code != "23505":
                raise
            existing = reminder_job(settings, tenant.id, booking_id, kind)
            if existing is None:
                raise
    same_booking = existing.get("booking_id") == booking_id
    same_schedule = _timestamp(existing.get("scheduled_for")) == scheduled_for
    if existing["status"] in ("claimed", "dialing") and same_booking and same_schedule:
        _update_matched_job(settings, tenant.id, existing, snapshot, status=existing["status"])
        return
    if existing["status"] == "completed" and same_booking and same_schedule:
        return
    if existing["status"] in ("cancelled", "failed"):
        return
    if existing["status"] not in ("pending", "skipped", "completed", "claimed", "dialing"):
        return
    _update_matched_job(settings, tenant.id, existing, {
        **snapshot,
        "status": "pending",
        "is_active": True,
        "attempt_count": 0,
        "next_attempt_at": next_attempt.isoformat(),
        "last_error": None,
    })


def _update_matched_job(
    settings: Settings, tenant_id: UUID, existing: dict, values: dict, *, status: str | None = None,
) -> None:
    try:
        update_reminder_job(settings, existing["id"], tenant_id, values, status=status)
    except APIError as exc:
        if exc.code != "23505":
            raise
        current = reminder_job(settings, tenant_id, values["booking_id"], existing["reminder_kind"])
        if current is None or current["id"] == existing["id"]:
            raise
        update_reminder_job(settings, existing["id"], tenant_id, {
            "status": "cancelled",
            "is_active": False,
            "next_attempt_at": None,
            "updated_at": values.get("updated_at"),
        })
        update_reminder_job(settings, current["id"], tenant_id, values)


def _cancel_booking(settings: Settings, tenant_id: UUID, booking_id: str) -> None:
    now = datetime.now(UTC).isoformat()
    for kind, _preference in _CHANNELS:
        existing = reminder_job(settings, tenant_id, booking_id, kind)
        if existing is None or existing["status"] == "cancelled":
            continue
        update_reminder_job(settings, existing["id"], tenant_id, {
            "status": "cancelled",
            "is_active": False,
            "next_attempt_at": None,
            "updated_at": now,
        })


def _dispatch_job(settings: Settings, job: dict) -> None:
    tenant_id = UUID(job["tenant_id"])
    lease_until = datetime.now(UTC) + timedelta(seconds=CLAIM_SECONDS)
    refreshed = update_reminder_job(settings, job["id"], tenant_id, {
        "next_attempt_at": lease_until.isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }, status="claimed")
    if not refreshed:
        return
    job = {**job, "next_attempt_at": lease_until.isoformat()}
    tenant = active_tenant(settings, tenant_id)
    if tenant is None:
        _mark_terminal(settings, job, "skipped", "inactive_tenant")
        return
    preference = "outbound_call_reminder" if job["reminder_kind"] == "call" else "outbound_sms_reminder"
    if not getattr(tenant.preferences, preference):
        _mark_terminal(settings, job, "skipped", "preference_disabled")
        return
    details = reminder_booking_details(
        settings, tenant_id, UUID(job["workspace_id"]), str(job.get("booking_id") or ""),
    )
    starts_at = (
        parse_appointment_start(details["appointment_starts_at"], tenant.timezone)
        if details is not None else None
    )
    if starts_at is None or starts_at <= datetime.now(UTC):
        reason = "appointment_started" if starts_at is not None else "missing_schedule_input"
        _mark_terminal(settings, job, "skipped", reason)
        return
    to_number = details["customer_phone"] if details is not None else None
    if to_number is None:
        _mark_terminal(settings, job, "skipped", "missing_schedule_input")
        return
    from_number = _contact_phone(tenant.outbound_phone_number or "")
    if from_number is None:
        _mark_terminal(settings, job, "skipped", "missing_from_number")
        return
    variables = reminder_variables(job)
    if variables is None:
        _mark_terminal(settings, job, "skipped", "missing_dynamic_variable")
        return
    workspace = workspace_for_tenant(settings, tenant_id, UUID(job["workspace_id"]))
    secret = resolve_retell_secret(workspace.secret_key_ref) if workspace else None
    if workspace is None or secret is None:
        _mark_terminal(settings, job, "skipped", "missing_signing_key")
        return
    if job.get("attempt_count", 0) > settings.reminder_max_attempts:
        _mark_terminal(settings, job, "failed", "attempts_exhausted")
        return
    moved = update_reminder_job(settings, job["id"], tenant_id, {
        "status": "dialing",
        "next_attempt_at": job.get("next_attempt_at"),
        "updated_at": datetime.now(UTC).isoformat(),
    }, status="claimed")
    if not moved:
        return
    job = {**job, "status": "dialing"}
    idempotency_key = f"reminder_{job['id']}_{job['attempt_count']}"
    try:
        _place_reminder(
            secret, job["reminder_kind"], from_number, to_number, job["id"],
            variables, idempotency_key,
        )
    except (APIConnectionError, APITimeoutError) as exc:
        _retry_or_fail(settings, job, type(exc).__name__, uncertain=True)
        return
    except (RateLimitError, InternalServerError) as exc:
        _retry_or_fail(settings, job, type(exc).__name__)
        return
    except _DEFINITE as exc:
        _mark_terminal(settings, job, "failed", type(exc).__name__)
        return
    except APIStatusError as exc:
        if exc.status_code == 429 or exc.status_code >= 500:
            _retry_or_fail(settings, job, f"http_{exc.status_code}", uncertain=exc.status_code >= 500)
        else:
            _mark_terminal(settings, job, "failed", f"http_{exc.status_code}")
        return
    if job["reminder_kind"] == "chat":
        _complete_job(settings, tenant, job, None)
        return
    update_reminder_job(settings, job["id"], tenant_id, {
        "status": "placed",
        "updated_at": datetime.now(UTC).isoformat(),
    }, status="dialing")


def _place_reminder(
    api_key: str,
    kind: str,
    from_number: str,
    to_number: str,
    job_id: str,
    variables: dict[str, str],
    idempotency_key: str,
) -> str:
    client = retell_client(api_key)
    metadata = {"reminder_job_id": job_id}
    if kind == "call":
        created = client.call.create_phone_call(
            from_number=from_number,
            to_number=to_number,
            metadata=metadata,
            retell_llm_dynamic_variables=variables,
            idempotency_key=idempotency_key,
            max_retries=0,
        )
        call_id = getattr(created, "call_id", None)
        if not isinstance(call_id, str) or not call_id:
            raise RuntimeError("missing_call_id")
        return call_id
    created = client.chat.create_sms_chat(
        from_number=from_number,
        to_number=to_number,
        metadata=metadata,
        retell_llm_dynamic_variables=variables,
        max_retries=0,
    )
    chat_id = getattr(created, "chat_id", None)
    if not isinstance(chat_id, str) or not chat_id:
        raise RuntimeError("missing_chat_id")
    return chat_id


def _complete_job(
    settings: Settings, tenant: Tenant, job: dict, last_retell_call: UUID | None,
) -> None:
    current = reminder_job_by_id(settings, tenant.id, UUID(job["id"]))
    if current is None:
        return
    values = {
        "updated_at": datetime.now(UTC).isoformat(),
    }
    if last_retell_call is not None:
        values["last_retell_call"] = str(last_retell_call)
    if current["status"] == "cancelled" or not current["is_active"]:
        update_reminder_job(settings, current["id"], tenant.id, values)
        return
    update_reminder_job(settings, current["id"], tenant.id, {
        **values,
        "status": "completed",
        "next_attempt_at": None,
        "last_error": None,
    })


def _link_retell_call(settings: Settings, tenant: Tenant, job: dict, last_retell_call: UUID) -> None:
    update_reminder_job(settings, job["id"], tenant.id, {
        "last_retell_call": str(last_retell_call),
        "updated_at": datetime.now(UTC).isoformat(),
    })


def _retry_or_fail(settings: Settings, job: dict, error: str, *, uncertain: bool = False) -> None:
    tenant_id = UUID(job["tenant_id"])
    attempt_count = int(job.get("attempt_count") or 0)
    now = datetime.now(UTC)
    if attempt_count >= settings.reminder_max_attempts:
        _mark_terminal(settings, job, "failed", error or "attempts_exhausted")
        return
    cap = min(900, 60 * 2 ** min(max(attempt_count - 1, 0), 4))
    delay = timedelta(seconds=uniform(cap / 2, cap))
    update_reminder_job(settings, job["id"], tenant_id, {
        "status": "dialing" if uncertain else "pending",
        "next_attempt_at": (now + delay).isoformat(),
        "last_error": error,
        "updated_at": now.isoformat(),
    })


def _mark_terminal(settings: Settings, job: dict, status: str, error: str) -> None:
    update_reminder_job(settings, job["id"], UUID(job["tenant_id"]), {
        "status": status,
        "next_attempt_at": None,
        "last_error": error,
        "updated_at": datetime.now(UTC).isoformat(),
    })


def _outcome_job(settings: Settings, tenant_id: UUID, event: CallAnalyzedEvent | ChatAnalyzedEvent) -> dict | None:
    job_id = _metadata_job_id(event.call.metadata)
    if job_id is not None:
        return reminder_job_by_id(settings, tenant_id, job_id)
    booking_id = (
        event.call.retell_llm_dynamic_variables.get("booking_id")
        or event.call.call_analysis.custom_analysis_data.booking_id
    ).strip()
    if not booking_id:
        return None
    kind = "chat" if event.event == "chat_analyzed" else "call"
    return dialing_reminder_job(settings, tenant_id, booking_id, kind)


def _metadata_job_id(metadata: dict[str, object]) -> UUID | None:
    value = metadata.get("reminder_job_id")
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
