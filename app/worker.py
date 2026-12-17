import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from random import uniform
from time import monotonic, sleep

import httpx
from postgrest.exceptions import APIError

from app.config import Settings, get_settings
from app.supabase_client import admin_database

logger = logging.getLogger(__name__)
REPLAY_WINDOW = timedelta(hours=23)
CLAIM_DURATION = timedelta(minutes=2)
PROVIDER_TIMEOUT = 30
DATABASE_TIMEOUT = timedelta(seconds=5)


@dataclass(frozen=True)
class SendResult:
    message_id: str | None = None
    error: str | None = None
    retryable: bool = False
    uncertain: bool = False
    retry_after: timedelta = timedelta()
    review: bool = False


def claim_delivery(settings: Settings) -> dict | None:
    rows = admin_database(settings).rpc("claim_receptionist_delivery", {
        "p_max_attempts": settings.email_max_retries + 1,
        "p_replay_seconds": int(REPLAY_WINDOW.total_seconds()),
        "p_claim_seconds": int(CLAIM_DURATION.total_seconds()),
    }).execute().data
    if not rows:
        return None
    row = rows[0]
    for field in ("first_attempt_at", "lease_until"):
        row[field] = datetime.fromisoformat(row[field])
    return row


async def send_email(client: httpx.AsyncClient, settings: Settings, row: dict) -> SendResult:
    now = datetime.now(UTC)
    if now >= row["first_attempt_at"] + REPLAY_WINDOW:
        return SendResult(error="replay_deadline")
    remaining = (row["lease_until"] - now - DATABASE_TIMEOUT).total_seconds()
    if remaining <= 0:
        return SendResult(error="claim_expired", retryable=True)
    try:
        async with asyncio.timeout(min(PROVIDER_TIMEOUT, remaining)):
            response = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}",
                    "Idempotency-Key": row["idempotency_key"],
                },
                json=row["send_payload"],
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return SendResult(error="connection_error", retryable=True)
    except (TimeoutError, httpx.RequestError):
        return SendResult(error="transport_error", retryable=True, uncertain=True)

    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    body = body if isinstance(body, dict) else {}
    code = response.status_code
    if response.is_success:
        message_id = body.get("id")
        if isinstance(message_id, str) and 0 < len(message_id) <= 255 and "\0" not in message_id:
            return SendResult(message_id=message_id)
        return SendResult(error="missing_provider_id", retryable=True, uncertain=True)

    name = body.get("name")
    retry_after = _retry_after(response.headers.get("Retry-After"))
    if code == 429 and name == "daily_quota_exceeded":
        now = datetime.now(UTC)
        reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return SendResult(error=name, retryable=True, retry_after=max(retry_after, reset - now))
    if code == 429 and name == "monthly_quota_exceeded":
        return SendResult(error=name, review=True)
    if code == 409 and name == "invalid_idempotent_request":
        return SendResult(error=name, uncertain=True, review=True)
    concurrent = code == 409 and name == "concurrent_idempotent_requests"
    uncertain = concurrent or code >= 500 or code == 408
    return SendResult(
        error="concurrent_idempotent_requests" if concurrent else f"http_{code}",
        retryable=uncertain or code == 429,
        uncertain=uncertain,
        retry_after=retry_after,
    )


def _retry_after(value: str | None) -> timedelta:
    if not value:
        return timedelta()
    try:
        if value.isascii() and value.isdecimal():
            return timedelta(seconds=int(value))
        date = parsedate_to_datetime(value)
        return max(date - datetime.now(UTC), timedelta())
    except (ValueError, TypeError, OverflowError):
        return timedelta()


def finish_delivery(settings: Settings, row: dict, result: SendResult) -> None:
    now = datetime.now(UTC)
    uncertain = not result.message_id and (row["outcome_uncertain"] or result.uncertain)
    next_attempt = None
    reset_replay_window = False
    reason = result.error
    if result.message_id:
        status = "accepted"
    else:
        status = "needs_review" if uncertain or result.review else "failed"
        if result.retryable:
            cap = min(900, 60 * 2 ** min(row["attempt_count"] - 1, 4))
            delay = max(timedelta(seconds=uniform(cap / 2, cap)), result.retry_after)
            past_replay_window = delay >= row["first_attempt_at"] + REPLAY_WINDOW - now
            if row["attempt_count"] > settings.email_max_retries:
                if result.error != "daily_quota_exceeded":
                    reason = "attempts_exhausted"
            elif past_replay_window and (uncertain or result.error != "daily_quota_exceeded"):
                if result.error != "daily_quota_exceeded":
                    reason = "replay_deadline"
            else:
                next_attempt = now + delay
                status = "retry_uncertain" if uncertain else "retry"
                # A definite quota rejection with no earlier ambiguity can start a new window.
                reset_replay_window = past_replay_window

    values = {
        "status": status,
        "next_attempt_at": next_attempt.isoformat() if next_attempt else None,
        "last_error": reason,
        "provider_message_id": result.message_id,
        "sent_at": now.isoformat() if result.message_id else None,
        "updated_at": now.isoformat(),
    }
    if reset_replay_window:
        values["first_attempt_at"] = None
    while True:
        try:
            updated = (admin_database(settings).table("email_deliveries").update(values)
                       .eq("id", row["id"]).eq("status", "sending")
                       .eq("attempt_count", row["attempt_count"])
                       .eq("next_attempt_at", row["lease_until"].isoformat())
                       .select("id").execute().data)
            break
        except (APIError, httpx.RequestError) as exc:
            if not result.message_id or datetime.now(UTC) + DATABASE_TIMEOUT >= row["lease_until"]:
                raise
            logger.warning("email_acceptance_write_retry delivery_id=%s error_class=%s",
                           row["id"], type(exc).__name__)
            sleep(1)
    if not updated:
        return
    level = logging.ERROR if status in {"failed", "needs_review"} else logging.INFO
    logger.log(level, "email_attempt_finished delivery_id=%s attempt=%s status=%s error=%s provider_error=%s",
               row["id"], row["attempt_count"], status, reason, result.error)


CLAIM_BUDGET_FLOOR = 1.0


async def drain(max_seconds: float, *, settings: Settings | None = None) -> int:
    settings = settings or get_settings()
    deadline = monotonic() + max_seconds
    processed = 0
    transient_errors: deque[float] = deque(maxlen=3)
    last_provider_alert = float("-inf")
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            if deadline - monotonic() < CLAIM_BUDGET_FLOOR:
                break
            try:
                row = claim_delivery(settings)
                if not row:
                    break
                result = await send_email(client, settings, row)
                if result.error in {"http_401", "http_403", "daily_quota_exceeded", "monthly_quota_exceeded"}:
                    logger.error("email_provider_alert delivery_id=%s error=%s", row["id"], result.error)
                if result.retryable and result.error != "claim_expired":
                    now = monotonic()
                    transient_errors.append(now)
                    if len(transient_errors) == 3 and now - transient_errors[0] < 300 and now - last_provider_alert >= 300:
                        logger.error("email_provider_alert error=repeated_transient_failures")
                        last_provider_alert = now
                finish_delivery(settings, row, result)
                processed += 1
                rate_delay = 1 / settings.email_worker_requests_per_second
                if deadline - monotonic() <= rate_delay:
                    break
                await asyncio.sleep(rate_delay)
            except (APIError, httpx.RequestError) as exc:
                logger.error("email_worker_database_error error_class=%s", type(exc).__name__)
                break
    return processed


async def run_worker() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    settings = get_settings()
    while True:
        # Local/daemon loop: drain in long slices, then idle-poll like the old worker.
        processed = await drain(max_seconds=settings.email_worker_drain_seconds, settings=settings)
        if processed == 0:
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(run_worker())
