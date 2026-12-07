import json
import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import Settings, get_settings, resolve_retell_secret
from app.database import active_agent_signing_key_ref, client_contacts_by_phone
from app.routes.webhook import read_limited_body
from app.services.signature import verify_retell_signature
from app.values import e164_phone

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tools", tags=["tools"])
SettingsDep = Annotated[Settings, Depends(get_settings)]
CLIENT_LOOKUP_TOOL = "client_details_lookup"


class ClientLookupArgs(BaseModel):
    phone_number: str = Field(min_length=1, max_length=64)


class ClientLookupResponse(BaseModel):
    found: bool
    email: str | None = None
    name: str | None = None


@router.post("/clients/lookup", operation_id=CLIENT_LOOKUP_TOOL)
async def client_details_lookup(
    request: Request,
    response: Response,
    settings: SettingsDep,
) -> ClientLookupResponse:
    signature = request.headers.get("x-retell-signature")
    if not signature or len(signature) > 256:
        raise HTTPException(status_code=401, detail="Unauthorized")

    body = await read_limited_body(request, settings.max_body_bytes)
    try:
        raw_body = body.decode("utf-8")
        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="Invalid request") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid request")

    # Use the unverified agent ID only to select the signing key.
    call = payload.get("call")
    agent_id = call.get("agent_id") if isinstance(call, dict) else None
    if not isinstance(agent_id, str) or not 1 <= len(agent_id) <= 255 or "\x00" in agent_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        credentials = await run_in_threadpool(active_agent_signing_key_ref, settings, agent_id)
        if credentials is None:
            raise HTTPException(status_code=401, detail="Unauthorized")
        tenant_id, secret_ref = credentials
        secret = await run_in_threadpool(resolve_retell_secret, secret_ref)
    except (APIError, httpx.RequestError, OSError, ValueError) as exc:
        raise _lookup_unavailable(exc) from None

    if secret is None or not verify_retell_signature(raw_body, signature, secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if payload.get("name") != CLIENT_LOOKUP_TOOL:
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        args = ClientLookupArgs.model_validate(payload.get("args"))
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid tool arguments") from None

    phone_number = e164_phone(args.phone_number)
    if not phone_number:
        raise HTTPException(status_code=422, detail="Use an international phone number with a country code")

    try:
        contacts = await run_in_threadpool(client_contacts_by_phone, settings, tenant_id, phone_number)
    except APIError as exc:
        raise _client_not_returned(exc) from None
    except httpx.RequestError as exc:
        raise _lookup_unavailable(exc) from None

    response.headers["Cache-Control"] = "no-store"
    if not contacts:
        return ClientLookupResponse(found=False)
    if len(contacts) > 1:
        raise HTTPException(status_code=409, detail="Phone number matches multiple client records")

    stored_name = contacts[0].get("name")
    name = stored_name.strip() if isinstance(stored_name, str) and stored_name.strip() else None
    return ClientLookupResponse(found=True, email=contacts[0]["email"], name=name)


def _client_not_returned(exc: APIError) -> HTTPException:
    logger.error("client_lookup_not_returned error_class=%s error_code=%s", type(exc).__name__, exc.code)
    return HTTPException(status_code=404, detail="Client not returned")


def _lookup_unavailable(exc: Exception) -> HTTPException:
    logger.error("client_lookup_unavailable error_class=%s", type(exc).__name__)
    return HTTPException(status_code=503, detail="Client lookup temporarily unavailable")
