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

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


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
    try:
        queued = await run_in_threadpool(queue_weekly_reports, settings, now)
    except (APIError, httpx.RequestError) as exc:
        logger.error("weekly_report_queue_failed error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Weekly report queue failed") from None
    return WeeklyReportResponse(status="queued", queued=queued)


def _authorized(authorization: str | None, settings: Settings) -> bool:
    if authorization is None or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ")
    expected = settings.weekly_report_invoke_secret.get_secret_value()
    return hmac.compare_digest(token, expected)
