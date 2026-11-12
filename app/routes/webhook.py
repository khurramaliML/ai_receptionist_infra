import json
import logging
from typing import Annotated
from uuid import UUID

import httpx
from postgrest.exceptions import APIError
from fastapi import APIRouter, Depends, HTTPException, Request
from jinja2 import TemplateError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings, resolve_retell_secret
from app.database import active_tenant, record_call
from app.models.retell import CallAnalyzedEvent, WebhookAccepted
from app.services.signature import verify_retell_signature

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post("/retell/{tenant_id}", response_model=WebhookAccepted)
async def retell_webhook(tenant_id: UUID, request: Request, settings: SettingsDep) -> WebhookAccepted:
    body = await _read_body(request, settings.max_body_bytes)
    try:
        decoded = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Invalid request") from None

    signature = request.headers.get("x-retell-signature")
    if not signature:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        tenant = await run_in_threadpool(active_tenant, settings, tenant_id)
        secret = await run_in_threadpool(resolve_retell_secret, tenant.retell_secret_ref) if tenant else None
    except (APIError, httpx.RequestError, ValidationError, OSError) as exc:
        raise _unavailable(exc) from None
    if tenant is None or secret is None or not verify_retell_signature(decoded, signature, secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        payload = json.loads(decoded)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="Invalid request") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid request")
    if payload.get("event") != "call_analyzed":
        return WebhookAccepted(status="accepted")

    call = payload.get("call")
    if not isinstance(call, dict) or call.get("agent_id") != tenant.retell_agent_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        event = CallAnalyzedEvent.model_validate(payload)
    except ValidationError as exc:
        logger.warning("retell_event_invalid tenant_id=%s error_count=%s", tenant_id, exc.error_count())
        raise HTTPException(status_code=400, detail="Invalid call report") from None

    try:
        await run_in_threadpool(record_call, settings, tenant, event)
    except TemplateError as exc:
        logger.error("retell_email_render_failed tenant_id=%s call_id=%s error_class=%s",
                     tenant_id, event.call.call_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Webhook temporarily unavailable") from None
    except (APIError, httpx.RequestError) as exc:
        raise _unavailable(exc) from None
    return WebhookAccepted(status="accepted")


def _unavailable(exc: Exception) -> HTTPException:
    logger.error("webhook_backend_unavailable error_class=%s", type(exc).__name__)
    return HTTPException(status_code=503, detail="Webhook temporarily unavailable")


async def _read_body(request: Request, limit: int) -> bytes:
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
