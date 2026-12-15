import hmac
import logging
from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from postgrest.exceptions import APIError
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings
from app.services.weekly_report import REPORT_TIMEZONE
from app.services.weekly_report_mail import queue_weekly_reports
from app.worker import drain

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])
SettingsDep = Annotated[Settings, Depends(get_settings)]
# pg_net allows 300 seconds for this cron POST. Drain stops when the outbox is idle.
WEEKLY_REPORT_DRAIN_SECONDS = 240


class WeeklyReportResponse(BaseModel):
    status: str
    queued: int | None = None


@router.post("/weekly-reports", response_model=WeeklyReportResponse, response_model_exclude_none=True)
async def weekly_reports(request: Request, settings: SettingsDep) -> WeeklyReportResponse:
    if not _authorized(request.headers.get("authorization"), settings):
        raise HTTPException(status_code=401, detail="Unauthorized")
    now = datetime.now(ZoneInfo(REPORT_TIMEZONE))
    if now.hour not in (8, 9):
        return WeeklyReportResponse(status="skipped")
    queued = 0
    queue_error: Exception | None = None
    try:
        queued = await run_in_threadpool(queue_weekly_reports, settings, now)
    except (APIError, httpx.RequestError) as exc:
        queue_error = exc
        logger.error("weekly_report_queue_failed error_class=%s", type(exc).__name__)
    try:
        await drain(max_seconds=WEEKLY_REPORT_DRAIN_SECONDS, settings=settings)
    except Exception:
        logger.exception("email_drain_failed")
    if queue_error is not None:
        raise HTTPException(status_code=503, detail="Weekly report queue failed")
    return WeeklyReportResponse(status="accepted", queued=queued)


def _authorized(authorization: str | None, settings: Settings) -> bool:
    if authorization is None or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ")
    expected = settings.weekly_report_invoke_secret.get_secret_value()
    return hmac.compare_digest(token, expected)
