import json
import logging
from typing import Annotated, NoReturn
from uuid import UUID

import httpx
from postgrest.exceptions import APIError
from fastapi import APIRouter, Depends, HTTPException, Request
from jinja2 import TemplateError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings, resolve_retell_secret
from app.database import (
    CreditAlertResultError, ReminderJobError, active_tenant, agent_workspace, claim_alert,
    queue_webhook_unauthorized_email, record_call, record_credit_exhausted_call, record_credit_slack_sent,
)
from app.models.retell import CallAnalyzedEvent, ChatAnalyzedEvent, CreditExhaustedCall, WebhookAccepted
from app.models.tenant import Tenant
from app.models.workspace import TenantWorkspace
from app.services.credit_alert import is_credit_exhausted, post_credit_slack, slack_message
from app.services.reminders import (
    apply_reminder_outcome, is_reminder_outcome, queues_receptionist_emails, schedule_reminders,
)
from app.services.signature import verify_retell_signature
from app.services.webhook_alert import slack_message as webhook_slack_message
from app.worker import drain

# Retell's webhook budget is 10 seconds. Slack uses its own 3 second timeout.
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post("/retell/{tenant_id}", response_model=WebhookAccepted)
async def retell_webhook(tenant_id: UUID, request: Request, settings: SettingsDep) -> WebhookAccepted:
    body = await read_limited_body(request, settings.max_body_bytes)
    print(request)
    try:
        decoded = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Invalid request") from None

    signature = request.headers.get("x-retell-signature")
    if not signature:
        await _reject_unauthorized(settings, tenant_id, "missing_signature", None, None)

    # Use the payload to select the signing key, then verify the original body.
    try:
        payload = json.loads(decoded)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="Invalid request") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid request")
    event_type = payload.get("event")
    is_chat = isinstance(event_type, str) and event_type.startswith("chat_")
    activity_key = "chat" if is_chat or (event_type == "transcript_updated" and "call" not in payload) else "call"
    activity = payload.get(activity_key)
    raw_agent_id = activity.get("agent_id") if isinstance(activity, dict) else None
    agent_id = _usable_agent_id(raw_agent_id)
    if agent_id is None:
        await _reject_unauthorized(settings, tenant_id, "missing_agent_id", None, None)
    try:
        tenant = await run_in_threadpool(active_tenant, settings, tenant_id)
        workspace = await run_in_threadpool(agent_workspace, settings, tenant_id, agent_id) if tenant else None
        secret = await run_in_threadpool(resolve_retell_secret, workspace.secret_key_ref) if workspace else None
    except (APIError, httpx.RequestError, ValidationError, OSError) as exc:
        raise _unavailable(exc) from None
    if tenant is None:
        await _reject_unauthorized(settings, tenant_id, "unknown_tenant", agent_id, None)
    if workspace is None:
        await _reject_unauthorized(settings, tenant_id, "unknown_agent", agent_id, None)
    if secret is None:
        await _reject_unauthorized(settings, tenant_id, "missing_signing_key", agent_id, workspace.id)
    if not verify_retell_signature(decoded, signature, secret):
        await _reject_unauthorized(settings, tenant_id, "invalid_signature", agent_id, workspace.id)
    if is_credit_exhausted(payload):
        accepted = await accept_credit_exhausted(tenant_id, settings, tenant, workspace, payload)
        if event_type == "call_analyzed":
            await _apply_credit_reminder_outcome(settings, tenant, payload)
        return accepted
    if event_type not in ("call_analyzed", "chat_analyzed"):
        return WebhookAccepted(status="accepted")

    try:
        event_model = ChatAnalyzedEvent if is_chat else CallAnalyzedEvent
        event = event_model.model_validate(payload)
    except ValidationError as exc:
        logger.warning("retell_event_invalid tenant_id=%s error_count=%s", tenant_id, exc.error_count())
        detail = "Invalid chat report" if is_chat else "Invalid call report"
        raise HTTPException(status_code=400, detail=detail) from None

    reminder_outcome = is_reminder_outcome(event)
    try:
        await run_in_threadpool(
            record_call, settings, tenant, workspace, event,
            queue_emails=queues_receptionist_emails(event),
            include_summary=not reminder_outcome,
        )
        if reminder_outcome:
            await run_in_threadpool(apply_reminder_outcome, settings, tenant, event)
        await run_in_threadpool(schedule_reminders, settings, tenant, workspace, event)
    except TemplateError as exc:
        logger.error("retell_email_render_failed tenant_id=%s call_id=%s error_class=%s",
                     tenant_id, event.call.call_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Webhook temporarily unavailable") from None
    except (APIError, httpx.RequestError, ReminderJobError) as exc:
        raise _unavailable(exc) from None
    try:
        await drain(max_seconds=settings.email_webhook_drain_seconds, settings=settings)
    except Exception:
        logger.exception("email_drain_failed tenant_id=%s", tenant_id)
    return WebhookAccepted(status="accepted")


async def accept_credit_exhausted(
    tenant_id: UUID, settings: Settings, tenant: Tenant, workspace: TenantWorkspace, payload: dict,
) -> WebhookAccepted:
    try:
        call = CreditExhaustedCall.model_validate(payload["call"])
    except ValidationError as exc:
        logger.warning("retell_event_invalid tenant_id=%s error_count=%s", tenant_id, exc.error_count())
        raise HTTPException(status_code=400, detail="Invalid call report") from None

    try:
        outcome = await run_in_threadpool(record_credit_exhausted_call, settings, tenant, workspace, call)
    except TemplateError as exc:
        logger.error("retell_email_render_failed tenant_id=%s call_id=%s error_class=%s",
                     tenant_id, call.call_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Webhook temporarily unavailable") from None
    except (APIError, httpx.RequestError, CreditAlertResultError) as exc:
        raise _unavailable(exc) from None

    if outcome.post_slack and settings.slack_retell_alert_webhook_url is not None:
        posted = await run_in_threadpool(
            post_credit_slack, str(settings.slack_retell_alert_webhook_url), slack_message(outcome.context),
        )
        if posted:
            try:
                await run_in_threadpool(record_credit_slack_sent, settings, tenant.id, call.call_id)
            except (APIError, httpx.RequestError, CreditAlertResultError) as exc:
                # shortcut: Slack already succeeded. The next delivery of this call can post once more.
                logger.error("credit_slack_marker_failed tenant_id=%s error_class=%s",
                             tenant_id, type(exc).__name__)
    if outcome.notify and settings.alerts_email_receivers:
        try:
            await drain(max_seconds=settings.email_webhook_drain_seconds, settings=settings)
        except Exception:
            logger.exception("email_drain_failed tenant_id=%s", tenant_id)
    return WebhookAccepted(status="accepted")


async def _apply_credit_reminder_outcome(settings: Settings, tenant: Tenant, payload: dict) -> None:
    try:
        event = CallAnalyzedEvent.model_validate(payload)
    except ValidationError:
        return
    if not is_reminder_outcome(event):
        return
    try:
        await run_in_threadpool(apply_reminder_outcome, settings, tenant, event)
    except (APIError, httpx.RequestError, ReminderJobError) as exc:
        raise _unavailable(exc) from None


def _usable_agent_id(value: object) -> str | None:
    if isinstance(value, str) and 1 <= len(value) <= 255 and "\x00" not in value:
        return value
    return None


async def _reject_unauthorized(
    settings: Settings,
    tenant_id: UUID,
    reason: str,
    agent_id: str | None,
    workspace_id: UUID | None,
) -> NoReturn:
    channels_configured = (
        settings.slack_retell_alert_webhook_url is not None or bool(settings.alerts_email_receivers)
    )
    if channels_configured:
        try:
            claimed = await run_in_threadpool(
                claim_alert, settings, tenant_id, reason, agent_id, workspace_id,
                "webhook_error", settings.webhook_alert_cooldown_minutes,
            )
            if claimed is not None:
                if settings.alerts_email_receivers:
                    try:
                        await run_in_threadpool(
                            queue_webhook_unauthorized_email,
                            settings, tenant_id, reason, agent_id, workspace_id, claimed,
                        )
                    except Exception as exc:
                        logger.error(
                            "webhook_alert_email_failed tenant_id=%s reason=%s error_class=%s",
                            tenant_id, reason, type(exc).__name__,
                        )
                if settings.slack_retell_alert_webhook_url is not None:
                    await run_in_threadpool(
                        post_credit_slack,
                        str(settings.slack_retell_alert_webhook_url),
                        webhook_slack_message(reason, tenant_id, agent_id, workspace_id),
                    )
                if settings.alerts_email_receivers:
                    try:
                        await drain(max_seconds=settings.email_webhook_drain_seconds, settings=settings)
                    except Exception:
                        logger.exception("email_drain_failed tenant_id=%s", tenant_id)
        except Exception:
            logger.exception(
                "webhook_unauthorized_alert_failed tenant_id=%s reason=%s", tenant_id, reason,
            )
    raise HTTPException(status_code=401, detail="Unauthorized")


def _unavailable(exc: Exception) -> HTTPException:
    logger.error("webhook_backend_unavailable error_class=%s", type(exc).__name__)
    return HTTPException(status_code=503, detail="Webhook temporarily unavailable")


async def read_limited_body(request: Request, limit: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isascii() and content_length.isdecimal():
        digits = content_length.lstrip("0")
        if len(digits) > len(str(limit)) or int(digits or "0") > limit:
            raise HTTPException(status_code=413, detail="Payload too large")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(status_code=413, detail="Payload too large")
        body.extend(chunk)
    return bytes(body)
