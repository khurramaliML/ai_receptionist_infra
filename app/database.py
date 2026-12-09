from datetime import UTC, datetime
from email.headerregistry import Address
from uuid import UUID

import phonenumbers

from app.config import Settings
from app.models.retell import CallAnalyzedEvent, ChatAnalyzedEvent
from app.models.tenant import Tenant
from app.models.workspace import TenantWorkspace
from app.services.context import normalize_request_type
from app.services.dispatch import customer_email, emails_for_event
from app.supabase_client import admin_database
from app.values import e164_phone, single_line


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
            .select("tenant_workspaces!inner(id,secret_key_ref,sender_name,sender_email)")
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

    sender = str(Address(display_name=single_line(workspace.sender_name, 200),
                         addr_spec=workspace.sender_email or settings.host_email))
    jobs = emails_for_event(event, tenant, saved_email=saved_email)
    # Retries reuse the original payload even if tenant settings or templates change.
    notification_data["email_payloads"] = {job.template_name: job.payload(sender) for job in jobs}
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
            {"email_kind": job.template_name, "recipient_role": job.recipient_role,
             "recipient_email": job.to}
            for job in jobs
        ],
        "p_saved_email": saved_email,
    }).execute()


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
