import asyncio
import json
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.models.retell import CallAnalyzedEvent, WebhookAccepted
from app.services.dispatch import deliver_call_analyzed
from app.services.signature import verify_retell_signature

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post(
    "/retell",
    response_model=WebhookAccepted,
    responses={
        400: {"description": "Malformed JSON"},
        401: {"description": "Unauthorized"},
        413: {"description": "Payload too large"},
    },
)
async def retell_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: SettingsDep,
) -> WebhookAccepted:
    raw_body = await _read_body(request, settings.max_body_bytes)
    try:
        decoded = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Invalid request") from None

    signature = request.headers.get("x-retell-signature")
    if not verify_retell_signature(decoded, signature, settings.retell_api_key.get_secret_value()):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        payload = json.loads(decoded)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid request") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid request")

    if payload.get("event") != "call_analyzed":
        return WebhookAccepted(status="accepted")

    try:
        event = CallAnalyzedEvent.model_validate(payload)
    except ValidationError as exc:
        logger.warning("webhook_payload_invalid fields=%s", _safe_fields(exc))
        return WebhookAccepted(status="accepted")

    background_tasks.add_task(_deliver_later, event, settings)
    return WebhookAccepted(status="accepted")


async def _deliver_later(event: CallAnalyzedEvent, settings: Settings) -> None:
    await asyncio.to_thread(deliver_call_analyzed, event, settings)


async def _read_body(request: Request, limit: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            announced = int(content_length)
        except ValueError:
            announced = None
        if announced is not None and announced > limit:
            raise HTTPException(status_code=413, detail="Payload too large")

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Payload too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _safe_fields(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:20]:
        location = ".".join(str(item) for item in error.get("loc", ()))
        parts.append(f"{location}:{error.get('type', 'error')}")
    return ",".join(parts)
