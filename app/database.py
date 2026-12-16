import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.headerregistry import Address
from uuid import UUID

import httpx
import phonenumbers
from postgrest.exceptions import APIError

from app.config import Settings
from app.models.retell import CallAnalyzedEvent, ChatAnalyzedEvent, CreditExhaustedCall
from app.models.tenant import Tenant
from app.models.workspace import TenantWorkspace
from app.services.context import normalize_request_type
from app.services.credit_alert import CREDIT_SLACK_KIND, build_credit_context, credit_email_job
from app.services.dispatch import customer_email, emails_for_event
from app.services.mailer import from_address
from app.services.webhook_alert import EMAIL_KIND as WEBHOOK_UNAUTHORIZED_KIND
from app.services.webhook_alert import webhook_unauthorized_email_job
from app.supabase_client import admin_database
from app.values import e164_phone, single_line

logger = logging.getLogger(__name__)


class CreditAlertResultError(Exception):
    """A credit-alert read or write did not return the expected row."""


@dataclass(frozen=True)
class CreditAlertOutcome:
    notify: bool
    post_slack: bool
    context: dict[str, str]


def client_contacts_by_phone(
    settings: Settings, tenant_id: UUID, phone_number: str,
) -> list[dict[str, str | None]]:
    return (
        admin_database(settings).table("clients").select("name,email")
        .eq("tenant_id", str(tenant_id)).eq("phone_number", phone_number).execute().data
    )


def active_agent_signing_key_ref(settings: Settings, agent_id: str) -> tuple[UUID, str] | None:
    rows = (
        admin_database(settings).table("tenant_agents")
        .select("tenant_id,tenants!inner(is_active),tenant_workspaces!inner(secret_key_ref)")
        .eq("id", agent_id).eq("tenants.is_active", "true").execute().data
    )
    if not rows:
        return None
    row = rows[0]
    return UUID(row["tenant_id"]), row["tenant_workspaces"]["secret_key_ref"]


def active_tenant(settings: Settings, tenant_id: UUID) -> Tenant | None:
    rows = (admin_database(settings).table("tenants").select("*")
            .eq("id", str(tenant_id)).eq("is_active", "true").execute().data)
    return Tenant.model_validate(rows[0]) if rows else None


def agent_workspace(settings: Settings, tenant_id: UUID, agent_id: str) -> TenantWorkspace | None:
    rows = (admin_database(settings).table("tenant_agents")
            .select("tenant_workspaces!inner(id,name,secret_key_ref,sender_name,sender_email)")
            .eq("id", agent_id).eq("tenant_id", str(tenant_id)).execute().data)
    return TenantWorkspace.model_validate(rows[0]["tenant_workspaces"]) if rows else None


def record_call(
    settings: Settings, tenant: Tenant, workspace: TenantWorkspace, event: CallAnalyzedEvent | ChatAnalyzedEvent,
) -> None:
    call = event.call
    # A colon cannot occur in a validated voice call ID.
    record_id = f"chat:{call.call_id}" if event.event == "chat_analyzed" else call.call_id
    analysis = call.call_analysis.custom_analysis_data
    ended_at = (
        datetime.fromtimestamp(call.end_timestamp / 1000, UTC)
        if call.end_timestamp is not None else None
    )
    request_type = normalize_request_type(analysis.request_type)
    phone = _contact_phone(analysis.caller_phone)
    email = customer_email(analysis.caller_email)
    name = single_line(analysis.caller_name, 200)
    notification_data = analysis.model_dump()
    notification_data.update(
        request_type=request_type,
        caller_name=name,
        caller_email=email,
        caller_phone_e164=phone,
        start_timestamp=call.start_timestamp,
        recording_url=call.recording_url,
    )

    db = admin_database(settings)
    saved_email = None
    if request_type in ("rescheduling", "cancellation") and email is None and phone:
        contacts = (db.table("clients").select("email").eq("tenant_id", str(tenant.id))
                    .eq("phone_number", phone).execute().data)
        if contacts:
            saved_email = contacts[0]["email"]

    sender = from_address(workspace.sender_name, workspace.sender_email, settings.host_email)
    jobs = emails_for_event(event, tenant, saved_email=saved_email)
    # Retries reuse the original send_payload even if tenant settings or templates change.
    db.rpc("record_receptionist_call", {
        "p_call": {
            "tenant_id": str(tenant.id),
            "retell_call_id": record_id,
            "booking_confirmed": analysis.booking_confirmed,
            "call_summary": call.call_analysis.call_summary,
            "call_status": call.call_status,
            "ended_at": ended_at.isoformat() if ended_at is not None else None,
            "notification_data": notification_data,
            "disconnection_reason": call.disconnection_reason,
            "workspace_id": str(workspace.id),
        },
        "p_jobs": [
            {
                "email_kind": job.template_name,
                "recipient_role": job.recipient_role,
                "recipient_email": job.to,
                "send_payload": job.payload(sender),
            }
            for job in jobs
        ],
        "p_saved_email": saved_email,
    }).execute()


def record_credit_exhausted_call(
    settings: Settings, tenant: Tenant, workspace: TenantWorkspace, call: CreditExhaustedCall,
) -> CreditAlertOutcome:
    context = build_credit_context(call, tenant, workspace)
    job, notification_data = credit_email_job(settings, workspace, context)
    ended_at = (
        datetime.fromtimestamp(call.end_timestamp / 1000, UTC)
        if call.end_timestamp is not None else None
    )
    db = admin_database(settings)
    inserted_at = _insert_credit_call(db, tenant, workspace, call, ended_at, notification_data)
    created_at = inserted_at or _stored_credit_call_time(db, tenant.id, call.call_id)
    alert = _first_credit_call_in_window(
        db, tenant.id, workspace.id, call.call_id, created_at, settings.credit_alert_cooldown_minutes,
    )
    if alert and job is not None:
        _queue_credit_email(db, tenant.id, call.call_id, job)
    # A repeated call id still queues a missing ops email. Slack is posted again until one post succeeds.
    post_slack = (
        alert
        and settings.slack_retell_alert_webhook_url is not None
        and not _credit_slack_sent(db, tenant.id, call.call_id)
    )
    return CreditAlertOutcome(
        notify=inserted_at is not None and alert, post_slack=post_slack, context=context,
    )


def claim_alert(
    settings: Settings,
    tenant_id: UUID,
    reason: str,
    agent_id: str | None,
    workspace_id: UUID | None,
) -> datetime | None:
    # The unique key is the slot. Insert claims it. A duplicate updates that row
    # only when updated_at is older than the cooldown, so one caller wins.
    now = datetime.now(UTC)
    slot = {
        "tenant_id": str(tenant_id),
        "type": "webhook_error",
        "reason": reason,
        "agent_id": agent_id,
        "workspace_id": None if workspace_id is None else str(workspace_id),
        "updated_at": now.isoformat(),
    }
    db = admin_database(settings)
    try:
        inserted = db.table("alerts").insert(slot).execute().data
    except APIError as exc:
        if exc.code != "23505":
            _log_alert_claim_failure(tenant_id, reason, exc)
            return None
        inserted = None
    except httpx.RequestError as exc:
        _log_alert_claim_failure(tenant_id, reason, exc)
        return None
    if inserted is not None:
        return _alert_claimed_at(inserted, tenant_id, reason)

    cutoff = (now - timedelta(minutes=settings.webhook_alert_cooldown_minutes)).isoformat()
    try:
        updated = (
            db.table("alerts").update({
                "agent_id": slot["agent_id"],
                "workspace_id": slot["workspace_id"],
                "updated_at": slot["updated_at"],
            })
            .eq("tenant_id", slot["tenant_id"]).eq("type", slot["type"]).eq("reason", reason)
            .lt("updated_at", cutoff).execute().data
        )
    except (APIError, httpx.RequestError) as exc:
        _log_alert_claim_failure(tenant_id, reason, exc)
        return None
    if not updated:
        return None
    return _alert_claimed_at(updated, tenant_id, reason)


def _log_alert_claim_failure(tenant_id: UUID, reason: str, error: object) -> None:
    logger.error(
        "webhook_alert_claim_failed tenant_id=%s reason=%s error_class=%s",
        tenant_id, reason, type(error).__name__,
    )


def _alert_claimed_at(data: object, tenant_id: UUID, reason: str) -> datetime | None:
    # (tenant_id, type, reason) is unique, so a claim is one row.
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        _log_alert_claim_failure(tenant_id, reason, data)
        return None
    value = data[0].get("updated_at")
    if not isinstance(value, str):
        _log_alert_claim_failure(tenant_id, reason, value)
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        _log_alert_claim_failure(tenant_id, reason, exc)
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def queue_webhook_unauthorized_email(
    settings: Settings,
    tenant_id: UUID,
    reason: str,
    agent_id: str | None,
    workspace_id: UUID | None,
    claimed_at: datetime,
) -> None:
    job = webhook_unauthorized_email_job(settings, tenant_id, reason, agent_id, workspace_id)
    admin_database(settings).table("email_deliveries").insert({
        "tenant_id": str(tenant_id),
        "retell_call_id": None,
        "email_kind": job["email_kind"],
        "recipient_role": job["recipient_role"],
        "recipient_email": job["recipient_email"],
        "status": "pending",
        "next_attempt_at": datetime.now(UTC).isoformat(),
        "idempotency_key": (
            f"{WEBHOOK_UNAUTHORIZED_KIND}/{tenant_id}/{reason}/{claimed_at.isoformat()}"
        ),
        "send_payload": job["send_payload"],
    }).execute()


def record_credit_slack_sent(settings: Settings, tenant_id: UUID, call_id: str) -> None:
    # Accepted rows are outside the worker claim. This row only records a successful Slack post.
    admin_database(settings).table("email_deliveries").upsert({
        "tenant_id": str(tenant_id),
        "retell_call_id": call_id,
        "email_kind": CREDIT_SLACK_KIND,
        "recipient_role": "ops",
        "recipient_email": None,
        "status": "accepted",
        "next_attempt_at": None,
        "idempotency_key": f"retell/{tenant_id}/{call_id}/{CREDIT_SLACK_KIND}/ops",
    }, on_conflict="tenant_id,retell_call_id,email_kind,recipient_role", ignore_duplicates=True).execute()


def _insert_credit_call(db, tenant: Tenant, workspace: TenantWorkspace, call: CreditExhaustedCall,
                        ended_at: datetime | None, notification_data: dict) -> datetime | None:
    rows = _rows(db.table("retell_calls").upsert({
        "tenant_id": str(tenant.id),
        "retell_call_id": call.call_id,
        "booking_confirmed": False,
        "call_summary": "",
        "call_status": "error",
        "ended_at": ended_at.isoformat() if ended_at is not None else None,
        "notification_data": notification_data,
        "disconnection_reason": "credit_exhausted",
        "workspace_id": str(workspace.id),
    }, on_conflict="retell_call_id", ignore_duplicates=True).execute())
    if not rows:
        return None
    if len(rows) != 1:
        raise CreditAlertResultError("credit alert result")
    return _timestamp(rows[0].get("created_at"))


def _stored_credit_call_time(db, tenant_id: UUID, call_id: str) -> datetime:
    rows = _rows(
        db.table("retell_calls").select("created_at")
        .eq("tenant_id", str(tenant_id)).eq("retell_call_id", call_id).execute()
    )
    if len(rows) != 1:
        raise CreditAlertResultError("credit alert result")
    return _timestamp(rows[0].get("created_at"))


def _first_credit_call_in_window(db, tenant_id: UUID, workspace_id: UUID, call_id: str,
                                 created_at: datetime, cooldown_minutes: int) -> bool:
    cutoff = (created_at - timedelta(minutes=cooldown_minutes)).isoformat()
    rows = _rows(
        db.table("retell_calls").select("retell_call_id,created_at")
        .eq("tenant_id", str(tenant_id)).eq("workspace_id", str(workspace_id))
        .eq("disconnection_reason", "credit_exhausted").gt("created_at", cutoff).execute()
    )
    for row in rows:
        if not isinstance(row, dict):
            raise CreditAlertResultError("credit alert result")
        other_id = row.get("retell_call_id")
        if other_id == call_id:
            continue
        other_at = _timestamp(row.get("created_at"))
        if other_at < created_at or (other_at == created_at and str(other_id) < call_id):
            return False
    return True


def _credit_slack_sent(db, tenant_id: UUID, call_id: str) -> bool:
    rows = _rows(
        db.table("email_deliveries").select("email_kind")
        .eq("tenant_id", str(tenant_id)).eq("retell_call_id", call_id)
        .eq("email_kind", CREDIT_SLACK_KIND).eq("recipient_role", "ops").execute()
    )
    if len(rows) > 1:
        raise CreditAlertResultError("credit alert result")
    return bool(rows)


def _queue_credit_email(db, tenant_id: UUID, call_id: str, job: dict) -> None:
    db.table("email_deliveries").upsert({
        "tenant_id": str(tenant_id),
        "retell_call_id": call_id,
        "email_kind": job["email_kind"],
        "recipient_role": job["recipient_role"],
        "recipient_email": job["recipient_email"],
        "status": "pending",
        "next_attempt_at": datetime.now(UTC).isoformat(),
        "idempotency_key": (
            f"retell/{tenant_id}/{call_id}/{job['email_kind']}/{job['recipient_role']}"
        ),
        "send_payload": job["send_payload"],
    }, on_conflict="tenant_id,retell_call_id,email_kind,recipient_role", ignore_duplicates=True).execute()


def _rows(result) -> list:
    data = result.data
    if not isinstance(data, list):
        raise CreditAlertResultError("credit alert result")
    return data


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise CreditAlertResultError("credit alert result")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise CreditAlertResultError("credit alert result") from None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _contact_phone(value: str) -> str | None:
    normalized = e164_phone(value)
    if not normalized:
        return None
    try:
        number = phonenumbers.parse(normalized)
    except phonenumbers.NumberParseException:
        return None
    if phonenumbers.is_valid_number(number):
        return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    return None
