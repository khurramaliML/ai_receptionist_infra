import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.database import client_emails_by_phone
from app.values import e164_phone

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tools", tags=["tools"])


class EmailLookupResponse(BaseModel):
    email: str


@router.get("/email", operation_id="fetch_email_by_phone_number")
def fetch_email_by_phone_number(
    phone_number: Annotated[str, Query(min_length=1, max_length=64)],
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> EmailLookupResponse:
    phone_number = e164_phone(phone_number)
    if not phone_number:
        raise HTTPException(status_code=422, detail="Use an international phone number with a country code")

    try:
        emails = client_emails_by_phone(settings, phone_number)
    except (APIError, httpx.RequestError) as exc:
        logger.error("email_lookup_unavailable error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email lookup temporarily unavailable") from None
    if not emails:
        raise HTTPException(status_code=404, detail="Email not found")
    if len(emails) > 1:
        raise HTTPException(status_code=409, detail="Phone number matches multiple client records")

    response.headers["Cache-Control"] = "no-store"
    return EmailLookupResponse(email=emails[0])
