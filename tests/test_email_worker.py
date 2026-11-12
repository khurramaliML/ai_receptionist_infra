import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.config import get_settings
from app.email_outbox_monitor import alert_reasons
from app.worker import SendResult, finish_delivery, send_email


@pytest.fixture
def row():
    now = datetime.now(UTC)
    return {
        "id": "delivery", "attempt_count": 1, "first_attempt_at": now,
        "lease_until": now + timedelta(minutes=2), "idempotency_key": "retell/tenant/call/kind/owner",
        "send_payload": {"to": ["owner@example.com"]}, "outcome_uncertain": False,
    }


@pytest.mark.parametrize(("code", "name", "retryable", "uncertain", "review"), [
    (401, None, False, False, False),
    (403, None, False, False, False),
    (422, None, False, False, False),
    (500, None, True, True, False),
    (408, None, True, True, False),
    (200, None, True, True, False),
    (429, "rate_limit_exceeded", True, False, False),
    (429, "daily_quota_exceeded", True, False, False),
    (429, "monthly_quota_exceeded", False, False, True),
    (409, "invalid_idempotent_request", False, True, True),
    (409, "concurrent_idempotent_requests", True, True, False),
])
def test_provider_classification(row, code, name, retryable, uncertain, review):
    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(code, json={"name": name}, headers={"Retry-After": "3"})
        )) as client:
            return await send_email(client, get_settings(), row)

    result = asyncio.run(request())
    assert (result.retryable, result.uncertain, result.review) == (retryable, uncertain, review)
    if name == "daily_quota_exceeded":
        assert result.retry_after >= timedelta(seconds=3)


def test_total_provider_timeout_is_uncertain(row, monkeypatch):
    monkeypatch.setattr("app.worker.PROVIDER_TIMEOUT", 0.01)

    async def provider(_):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"id": "too-late"})

    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            return await send_email(client, get_settings(), row)

    result = asyncio.run(request())
    assert result.retryable and result.uncertain


def test_daily_quota_waits_for_utc_midnight(row, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 13, 23, 30, tzinfo=tz)

    monkeypatch.setattr("app.worker.datetime", FixedDateTime)
    now = FixedDateTime.now(UTC)
    row.update(first_attempt_at=now, lease_until=now + timedelta(minutes=2))

    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(429, json={"name": "daily_quota_exceeded"})
        )) as client:
            return await send_email(client, get_settings(), row)

    assert asyncio.run(request()).retry_after == timedelta(minutes=30)


def test_expired_replay_window_never_calls_provider(row):
    row["first_attempt_at"] -= timedelta(hours=24)
    assert asyncio.run(send_email(None, get_settings(), row)).error == "replay_deadline"


@pytest.fixture
def delivery_update(monkeypatch):
    db = Mock()
    builder = db.table.return_value.update.return_value
    builder.eq.return_value = builder
    builder.select.return_value = builder
    builder.execute.return_value = SimpleNamespace(data=[{"id": "delivery"}])
    monkeypatch.setattr("app.worker.admin_database", lambda _: db)
    return db.table.return_value.update, builder


@pytest.mark.parametrize(("attempt", "bounds"), [(1, (30, 60)), (2, (60, 120)), (5, (450, 900))])
def test_retry_uses_equal_jitter(row, delivery_update, attempt, bounds):
    row["attempt_count"] = attempt
    update, _ = delivery_update
    finish_delivery(SimpleNamespace(email_max_retries=6), row, SendResult(retryable=True, error="http_429"))
    values = update.call_args.args[0]
    delay = datetime.fromisoformat(values["next_attempt_at"]) - datetime.fromisoformat(values["updated_at"])
    assert bounds[0] <= delay.total_seconds() <= bounds[1]


@pytest.mark.parametrize(("uncertain", "expected"), [(False, "failed"), (True, "needs_review")])
def test_permanent_failure_preserves_previous_uncertainty(row, delivery_update, uncertain, expected):
    row["outcome_uncertain"] = uncertain
    update, _ = delivery_update
    finish_delivery(get_settings(), row, SendResult(error="http_422"))
    values = update.call_args.args[0]
    assert values["status"] == expected
    assert values["next_attempt_at"] is None


def test_acceptance_retries_database_write(row, delivery_update, monkeypatch):
    update, builder = delivery_update
    builder.execute.side_effect = [httpx.ReadTimeout("ambiguous DB write"), SimpleNamespace(data=[{}])]
    monkeypatch.setattr("app.worker.sleep", lambda _: None)
    finish_delivery(get_settings(), row, SendResult(message_id="accepted-id"))
    assert builder.execute.call_count == 2
    assert update.call_args.args[0]["provider_message_id"] == "accepted-id"


def test_monitor_reports_stale_backlog_and_unacknowledged_terminal_rows():
    assert alert_reasons({
        "oldest_due_seconds": 301, "unacknowledged_failed": 1, "unacknowledged_review": 2,
    }) == [
        "backlog_stale", "unacknowledged_failed", "unacknowledged_review",
    ]


@pytest.mark.parametrize("uncertain", [False, True])
def test_quota_reset_past_replay_window_preserves_send_safety(row, delivery_update, uncertain):
    row["outcome_uncertain"] = uncertain
    update, _ = delivery_update
    finish_delivery(get_settings(), row, SendResult(
        error="daily_quota_exceeded", retryable=True, retry_after=timedelta(hours=24),
    ))

    values = update.call_args.args[0]
    assert values["last_error"] == "daily_quota_exceeded"
    if uncertain:
        assert values["status"] == "needs_review"
        assert values["next_attempt_at"] is None
        assert "first_attempt_at" not in values
    else:
        assert values["status"] == "retry"
        assert values["first_attempt_at"] is None
        assert datetime.fromisoformat(values["next_attempt_at"]) - datetime.fromisoformat(
            values["updated_at"]
        ) == timedelta(hours=24)
