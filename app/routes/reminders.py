import hmac
import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from postgrest.exceptions import APIError
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings
from app.database import ReminderJobError
from app.services.reminders import dispatch_due_reminders

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


class ReminderDispatchResponse(BaseModel):
    status: str
    processed: int


@router.post("/reminders", response_model=ReminderDispatchResponse)
async def reminders(request: Request, settings: SettingsDep) -> ReminderDispatchResponse:
    if not _authorized(request.headers.get("authorization"), settings):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        processed = await run_in_threadpool(dispatch_due_reminders, settings)
    except (APIError, httpx.RequestError, ReminderJobError) as exc:
        logger.error("reminder_dispatch_failed error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Reminder dispatch failed") from None
    return ReminderDispatchResponse(status="accepted", processed=processed)


def _authorized(authorization: str | None, settings: Settings) -> bool:
    if authorization is None or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ")
    expected = settings.reminder_invoke_secret.get_secret_value()
    return hmac.compare_digest(token, expected)
