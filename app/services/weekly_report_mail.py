import logging
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from postgrest.exceptions import APIError

from app.config import Settings
from app.services.dispatch import customer_email, weekly_report_email
from app.services.mailer import from_address
from app.services.weekly_report import (
    _every,
    _resolve_dates,
    format_business_hours,
    format_week,
    weekly_client_report,
)
from app.supabase_client import admin_database
from app.values import single_line

logger = logging.getLogger(__name__)

_CONFLICT = "workspace_id,period_start_date"


def queue_weekly_reports(settings: Settings, now: datetime) -> int:
    """Queue one owner email per workspace that had voice calls in the report-timezone week."""
    local = now.astimezone(ZoneInfo(settings.report_timezone))
    period_start, period_end = _resolve_dates(None, None, local.date())
    queued = 0
    database_error: Exception | None = None
    for tenant in _active_tenants(settings):
        try:
            queued += _queue_tenant(settings, tenant, period_start, period_end)
        except (APIError, httpx.RequestError) as exc:
            database_error = exc
            logger.error("weekly_report_tenant_failed error_class=%s", type(exc).__name__)
    if database_error is not None:
        raise database_error
    return queued


def _active_tenants(settings: Settings) -> list[dict]:
    # Active tenants are not a unique set, so read every page.
    return _every(lambda: (
        admin_database(settings).table("tenants")
        .select(
            "id,name,timezone,owner_email,"
            "tenant_workspaces(id,name,business_hours,sender_name,sender_email)"
        )
        .eq("is_active", "true")
        .order("id")
    ))


def _queue_tenant(settings: Settings, tenant: dict, period_start: date, period_end: date) -> int:
    tenant_id = _uuid(tenant.get("id"))
    if tenant_id is None:
        logger.error("weekly_report_skipped reason=invalid_tenant")
        return 0
    recipient = customer_email(tenant.get("owner_email") if isinstance(tenant.get("owner_email"), str) else None)
    if recipient is None:
        logger.warning("weekly_report_skipped tenant_id=%s reason=missing_recipient", tenant_id)
        return 0
    raw_name = tenant.get("name")
    tenant_name = " ".join(raw_name.split()) if isinstance(raw_name, str) else ""
    workspaces = tenant.get("tenant_workspaces")
    if not isinstance(workspaces, list):
        logger.warning("weekly_report_skipped tenant_id=%s reason=workspaces_missing", tenant_id)
        return 0
    queued = 0
    for workspace in workspaces:
        if isinstance(workspace, dict):
            queued += _queue_workspace(
                settings, tenant_id, tenant_name, recipient, workspace, period_start, period_end,
            )
    return queued


def _queue_workspace(
    settings: Settings,
    tenant_id: UUID,
    tenant_name: str,
    recipient: str,
    workspace: dict,
    period_start: date,
    period_end: date,
) -> int:
    workspace_id = _uuid(workspace.get("id"))
    if workspace_id is None:
        logger.error("weekly_report_skipped tenant_id=%s reason=invalid_workspace", tenant_id)
        return 0
    period = period_start.isoformat()
    if _already_queued(settings, workspace_id, period):
        logger.info(
            "weekly_report_skipped tenant_id=%s workspace_id=%s period_start=%s reason=already_queued",
            tenant_id, workspace_id, period,
        )
        return 0
    try:
        report = weekly_client_report(settings, tenant_id, workspace_id, period_start, period_end)
    except ValueError as exc:
        logger.warning(
            "weekly_report_skipped tenant_id=%s workspace_id=%s reason=%s",
            tenant_id, workspace_id, exc,
        )
        return 0
    except ZoneInfoNotFoundError:
        logger.warning(
            "weekly_report_skipped tenant_id=%s workspace_id=%s reason=invalid_timezone",
            tenant_id, workspace_id,
        )
        return 0
    if report is None:
        logger.warning(
            "weekly_report_skipped tenant_id=%s workspace_id=%s reason=not_found",
            tenant_id, workspace_id,
        )
        return 0
    if report.voice_calls == 0:
        logger.info(
            "weekly_report_skipped tenant_id=%s workspace_id=%s period_start=%s reason=no_voice_calls",
            tenant_id, workspace_id, period,
        )
        return 0
    raw_workspace = workspace.get("name")
    workspace_name = " ".join(raw_workspace.split()) if isinstance(raw_workspace, str) else ""
    raw_sender = workspace.get("sender_email")
    sender_email = customer_email(raw_sender) if isinstance(raw_sender, str) else None
    sender_name = workspace.get("sender_name") if isinstance(workspace.get("sender_name"), str) else ""
    sender = from_address(sender_name, sender_email, settings.host_email)
    # period_end is exclusive (next Monday 00:00). The subject names the last day included.
    last_day = (period_end - timedelta(days=1)).isoformat()
    subject = (
        f"Lumière Weekly Call Report – {single_line(workspace_name, 120)}"
        f" – From {period} to {last_day}"
    )
    counts = report.counts
    email = weekly_report_email(recipient, subject, {
        "business_name": single_line(tenant_name, 200),
        "tenant_name": single_line(tenant_name, 200),
        "workspace_name": single_line(workspace_name, 200),
        "week": _week_lines(format_week(report)),
        "business_hours": format_business_hours(report.business_hours),
        "answered": str(counts.answered),
        "after_hours": str(counts.after_hours),
        "bookings": str(counts.bookings),
        "transfers": str(counts.transfers),
    })
    inserted = _insert_delivery(settings, {
        "tenant_id": str(tenant_id),
        "retell_call_id": None,
        "email_kind": email.template_name,
        "recipient_role": email.recipient_role,
        "recipient_email": recipient,
        "status": "pending",
        "next_attempt_at": datetime.now(UTC).isoformat(),
        "idempotency_key": f"weekly/{workspace_id}/weekly/{period}",
        "send_payload": email.payload(sender),
        "workspace_id": str(workspace_id),
        "period_start_date": period,
    })
    if inserted:
        logger.info(
            "weekly_report_queued tenant_id=%s workspace_id=%s period_start=%s",
            tenant_id, workspace_id, period,
        )
        return 1
    logger.info(
        "weekly_report_skipped tenant_id=%s workspace_id=%s period_start=%s reason=already_queued",
        tenant_id, workspace_id, period,
    )
    return 0


def _week_lines(shown: str) -> str:
    """One timestamp per line so a narrow inbox does not split a time from its date."""
    pieces = shown.split(" ")
    if len(pieces) < 5:
        return shown
    lines = [f"{pieces[0]} {pieces[1]}", f"to {pieces[3]} {pieces[4]}"]
    zone = " ".join(pieces[5:])
    if zone:
        lines.append(zone)
    return "\n".join(lines)


def _already_queued(settings: Settings, workspace_id: UUID, period: str) -> bool:
    # (workspace_id, period_start_date) is unique, so this is the whole result.
    rows = (
        admin_database(settings).table("email_deliveries").select("id")
        .eq("workspace_id", str(workspace_id))
        .eq("period_start_date", period)
        .execute().data or []
    )
    if len(rows) > 1:
        logger.error(
            "weekly_report_duplicate workspace_id=%s period_start=%s",
            workspace_id, period,
        )
    return bool(rows)


def _insert_delivery(settings: Settings, row: dict) -> bool:
    try:
        inserted = (
            admin_database(settings).table("email_deliveries")
            .upsert(row, on_conflict=_CONFLICT, ignore_duplicates=True)
            .execute().data or []
        )
    except APIError as exc:
        if exc.code == "23505":
            return False
        raise
    return bool(inserted)


def _uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None
