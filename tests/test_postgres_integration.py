import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from app.config import get_settings
from app.main import app
from app.supabase_client import admin_database
from app.worker import SendResult, claim_delivery, finish_delivery, send_email
from test_webhook import _payload, signed


@pytest.fixture(scope="module")
def dsn():
    url = os.environ.get("TEST_DATABASE_URL")
    api = os.environ.get("TEST_SUPABASE_URL")
    key = os.environ.get("TEST_SUPABASE_SECRET_KEY")
    if not (url and api and key):
        pytest.skip("A disposable local Supabase stack is required")
    loopback = {"127.0.0.1", "localhost", "::1"}
    if urlsplit(api).hostname not in loopback or conninfo_to_dict(url).get("host") not in loopback:
        pytest.fail("Integration tests require loopback API and database endpoints")
    return url


@pytest.fixture(scope="module")
def settings(dsn):
    with psycopg.connect(dsn) as db:
        empty = db.execute("SELECT NOT EXISTS (SELECT 1 FROM public.tenants)").fetchone()[0]
        if not empty:
            pytest.fail("Integration tests require an empty disposable Supabase stack")
    config = get_settings()
    return type(config)(**(config.model_dump() | {
        "supabase_url": os.environ["TEST_SUPABASE_URL"],
        "supabase_secret_key": os.environ["TEST_SUPABASE_SECRET_KEY"],
    }))


@pytest.fixture
def tenants(settings, dsn, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setenv("RETELL_SECOND_API_KEY", "second-key")
    ids = (uuid4(), uuid4())
    with psycopg.connect(dsn) as db:
        for tenant, name, agent, ref, email in (
            (ids[0], "Lumière", "agent_test", "RETELL_TEST_API_KEY", "owner@example.com"),
            (ids[1], "Another Business", "agent_second", "RETELL_SECOND_API_KEY", "other@example.com"),
        ):
            db.execute(
                """
                INSERT INTO public.tenants (
                    id, name, address, business_phone, timezone, owner_email, email_from_name,
                    retell_agent_id, retell_secret_ref
                ) VALUES (%s, %s, '', '+12125550100', 'UTC', %s, %s, %s, %s)
                """,
                (tenant, name, email, name, agent, ref),
            )
    try:
        yield ids
    finally:
        with psycopg.connect(dsn) as db:
            db.execute("DELETE FROM public.email_deliveries WHERE tenant_id = ANY(%s)", (list(ids),))
            db.execute("DELETE FROM public.retell_calls WHERE tenant_id = ANY(%s)", (list(ids),))
            db.execute("DELETE FROM public.clients WHERE tenant_id = ANY(%s)", (list(ids),))
            db.execute("DELETE FROM public.tenants WHERE id = ANY(%s)", (list(ids),))


def post_call(tenant, call_id, agent="agent_test", secret="test-retell-key", **details):
    payload = _payload(**details)
    payload["call"].update(call_id=call_id, agent_id=agent)
    body = json.dumps(payload).encode()
    return TestClient(app).post(
        f"/webhooks/retell/{tenant}", content=body,
        headers={"X-Retell-Signature": signed(body, secret)},
    )


def book(tenant, call_id, phone, email, **details):
    return post_call(tenant, call_id, request_type="BoOkInG", booking_confirmed=True,
                     caller_phone=phone, caller_email=email, **details)


def rows(dsn, query, params=()):
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        return db.execute(query, params).fetchall()


@pytest.mark.parametrize(("phone", "email", "expected", "deliveries"), [
    ("+1 (213) 777-1234", None, None, 3),
    ("2137771234", "case@example.com", None, 3),
    ("+12137771234", "case@example.com", ("+12137771234", "case@example.com"), 3),
    ("+123", "invalid", None, 3),
])
def test_contacts_and_owner_notifications(settings, tenants, dsn, phone, email, expected, deliveries):
    assert book(tenants[0], "call_contact", phone, email).status_code == 200
    contacts = rows(dsn, "SELECT phone_number, email FROM public.clients")
    assert [tuple(row.values()) for row in contacts] == ([] if expected is None else [expected])
    assert len(rows(dsn, "SELECT id FROM public.retell_calls")) == 1
    queued = rows(dsn, "SELECT recipient_role, status FROM public.email_deliveries")
    assert len(queued) == deliveries
    assert sum(row["recipient_role"] == "owner" for row in queued) == 2
    assert [row["status"] for row in queued if row["recipient_role"] == "customer"] == [
        "needs_review" if email in (None, "invalid") else "pending"
    ]
    with pytest.raises(psycopg.errors.NotNullViolation), psycopg.connect(dsn) as db:
        db.execute("INSERT INTO public.clients (tenant_id) VALUES (%s)", (tenants[0],))


def test_queue_insert_failure_rolls_back_call_and_contact(settings, tenants, dsn):
    with pytest.raises(APIError) as failure:
        admin_database(settings).rpc("record_receptionist_call", {
            "p_call": {
                "tenant_id": str(tenants[0]),
                "retell_call_id": "call_rollback",
                "call_status": "ended",
                "booking_confirmed": True,
                "notification_data": {
                    "request_type": "booking",
                    "caller_phone_e164": "+12137771234",
                    "caller_email": "rollback@example.com",
                },
            },
            "p_jobs": [{"email_kind": "owner-call-summary.html"}],
            "p_saved_email": None,
        }).execute()
    assert failure.value.code == "23502"
    assert rows(dsn, "SELECT id FROM public.retell_calls") == []
    assert rows(dsn, "SELECT id FROM public.clients") == []
    assert rows(dsn, "SELECT id FROM public.email_deliveries") == []


def test_duplicate_enqueue_preserves_one_logical_email(settings, tenants, dsn):
    tenant = tenants[0]
    for _ in range(2):
        assert post_call(tenant, "call_replay").status_code == 200
    assert rows(dsn, "SELECT idempotency_key FROM public.email_deliveries") == [
        {"idempotency_key": f"retell/{tenant}/call_replay/owner-call-summary.html/owner"}
    ]
    with pytest.raises(psycopg.errors.UniqueViolation), psycopg.connect(dsn) as db:
        db.execute("""
            INSERT INTO public.email_deliveries
                (tenant_id, retell_call_id, email_kind, recipient_role, status, idempotency_key, next_attempt_at)
            SELECT tenant_id, retell_call_id, email_kind, recipient_role, 'pending', 'different-key', now()
            FROM public.email_deliveries
        """)


def test_invalid_event_queues_nothing_and_can_be_reprocessed(settings, tenants, dsn):
    tenant = tenants[0]
    payload = _payload()
    payload["call"].update(call_id="call_repair", call_status="x" * 70)
    body = json.dumps(payload).encode()
    client = TestClient(app)
    assert client.post(f"/webhooks/retell/{tenant}", content=body,
                       headers={"X-Retell-Signature": signed(body)}).status_code == 400
    assert rows(dsn, "SELECT id FROM public.retell_calls") == []
    assert rows(dsn, "SELECT id FROM public.email_deliveries") == []
    assert post_call(tenant, "call_repair").status_code == 200
    assert len(rows(dsn, "SELECT id FROM public.email_deliveries")) == 1


def test_returning_contact_concurrency_and_tenant_isolation(settings, tenants, dsn):
    first, second = tenants

    def overlapping(call):
        return book(first, call, "+12137771234", "Family@example.com",
                    caller_name="Daughter" if call == "call_2" else "Wife").status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(overlapping, ["call_1", "call_1", "call_2", "call_2"])) == [200] * 4

    assert book(first, "call_3", None, "family@example.com").status_code == 200
    assert book(second, "call_second_tenant", "+12137771234", "family@example.com",
                agent="agent_second", secret="second-key").status_code == 200
    assert book(second, "call_1", "+12137771234", "family@example.com",
                agent="agent_second", secret="second-key").status_code == 200
    assert post_call(second, "wrong_agent", secret="second-key").status_code == 401
    assert post_call(second, "wrong_secret", agent="agent_second").status_code == 401

    assert len(rows(dsn, "SELECT id FROM public.clients")) == 2
    assert rows(dsn, "SELECT phone_number FROM public.clients WHERE tenant_id = %s", (first,)) == [
        {"phone_number": "+12137771234"}
    ]
    calls = rows(dsn, """
        SELECT notification_data->>'caller_name' AS name FROM public.retell_calls
        WHERE tenant_id = %s AND retell_call_id IN ('call_1', 'call_2') ORDER BY retell_call_id
    """, (first,))
    assert calls == [{"name": "Wife"}, {"name": "Daughter"}]
    deliveries = rows(dsn, """
        SELECT tenant_id, recipient_role, notification_data -> 'email_payloads' -> email_kind AS send_payload
        FROM public.email_deliveries JOIN public.retell_calls USING (tenant_id, retell_call_id)
    """)
    assert len(deliveries) == 12
    assert any(row["tenant_id"] == second and row["recipient_role"] == "owner"
               and row["send_payload"]["to"] == ["other@example.com"]
               and "Another Business" in row["send_payload"]["html"] for row in deliveries)


def test_contact_conflict_keeps_clients(settings, tenants, dsn):
    tenant = tenants[0]
    assert book(tenant, "call_phone", "+12137771234", "phone@example.com").status_code == 200
    assert book(tenant, "call_email", "+12137771235", "another@example.com").status_code == 200
    assert book(tenant, "call_conflict", "+12137771234", "another@example.com").status_code == 200
    assert len(rows(dsn, "SELECT id FROM public.clients")) == 2
    assert rows(dsn, "SELECT retell_call_id FROM public.retell_calls WHERE notification_data->>'contact_conflict' = 'true'") == [
        {"retell_call_id": "call_conflict"}
    ]
    assert len(rows(dsn, "SELECT id FROM public.email_deliveries WHERE retell_call_id = 'call_conflict'")) == 3


@pytest.mark.parametrize(("initial_phone", "initial_email"), [
    ("+12137771234", None),
    (None, "case@example.com"),
])
def test_booking_requires_complete_contact_and_preserves_existing_values(settings, tenants, dsn, initial_phone, initial_email):
    tenant = tenants[0]
    assert book(tenant, "call_partial", initial_phone, initial_email).status_code == 200
    assert rows(dsn, "SELECT id FROM public.clients") == []

    assert book(tenant, "call_complete", "+1 (213) 777-1234", "case@example.com").status_code == 200
    client_id = rows(dsn, "SELECT id FROM public.clients")[0]["id"]
    assert book(tenant, "call_same", "+12137771234", "CASE@example.com").status_code == 200
    assert book(tenant, "call_new_email", "+12137771234", "different@example.com").status_code == 200
    assert book(tenant, "call_new_phone", "+12137771235", "case@example.com").status_code == 200

    assert rows(dsn, "SELECT id, phone_number, email FROM public.clients") == [
        {"id": client_id, "phone_number": "+12137771234", "email": "case@example.com"}
    ]
    assert rows(dsn, """
        SELECT retell_call_id FROM public.retell_calls WHERE notification_data->>'contact_conflict' = 'true' ORDER BY retell_call_id
    """) == [{"retell_call_id": "call_new_email"}, {"retell_call_id": "call_new_phone"}]


@pytest.mark.parametrize("request_type", ["rescheduling", "cancellation"])
def test_contact_email_fallback_is_tenant_scoped(settings, tenants, dsn, request_type):
    first, second = tenants
    assert book(first, "call_saved", "+12137771234", "saved@example.com").status_code == 200
    assert book(first, "call_partial", "+12137771235", None).status_code == 200

    for call_id, phone, email in (
        ("call_fallback", "+1 (213) 777-1234", None),
        ("call_supplied", "+12137771234", "supplied@example.com"),
        ("call_no_email", "+12137771235", None),
    ):
        assert post_call(first, call_id, request_type=request_type,
                         caller_phone=phone, caller_email=email).status_code == 200
    assert post_call(second, "call_other_tenant", agent="agent_second", secret="second-key",
                     request_type=request_type, caller_phone="+12137771234", caller_email=None).status_code == 200

    assert rows(dsn, """
        SELECT retell_call_id, recipient_email FROM public.email_deliveries
        WHERE recipient_role = 'customer' AND retell_call_id <> 'call_saved' ORDER BY retell_call_id
    """) == [
        {"retell_call_id": "call_fallback", "recipient_email": "saved@example.com"},
        {"retell_call_id": "call_no_email", "recipient_email": None},
        {"retell_call_id": "call_other_tenant", "recipient_email": None},
        {"retell_call_id": "call_partial", "recipient_email": None},
        {"retell_call_id": "call_supplied", "recipient_email": "supplied@example.com"},
    ]


def send_with_stub(provider, settings, row):
    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            return await send_email(client, settings, row)

    return asyncio.run(request())


@pytest.mark.parametrize("timeout_after_acceptance", [False, True])
def test_claim_recovery_reuses_payload_and_idempotency_key(settings, tenants, dsn, timeout_after_acceptance):
    assert post_call(tenants[0], "call_worker").status_code == 200
    rows(dsn, "UPDATE public.email_deliveries SET created_at = now() - interval '24 hours' RETURNING id")
    requests = []
    provider_acceptances = {}

    def provider(request):
        key = request.headers["Idempotency-Key"]
        requests.append((key, json.loads(request.content)))
        if key not in provider_acceptances:
            provider_acceptances[key] = "provider_id"
            if timeout_after_acceptance:
                raise httpx.ReadTimeout("response lost")
        return httpx.Response(200, json={"id": provider_acceptances[key]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: claim_delivery(settings), range(2)))
    assert sum(claim is not None for claim in claims) == 1
    initial = next(claim for claim in claims if claim)
    result = send_with_stub(provider, settings, initial)
    if timeout_after_acceptance:
        assert result.uncertain
        finish_delivery(settings, initial, result)
    else:
        assert result.message_id == "provider_id"
    rows(dsn, "UPDATE public.email_deliveries SET next_attempt_at = now() - interval '1 second' RETURNING id")
    recovered = claim_delivery(settings)
    assert recovered["first_attempt_at"] == initial["first_attempt_at"]
    finish_delivery(settings, initial, SendResult(error="http_400"))
    assert rows(dsn, "SELECT status FROM public.email_deliveries") == [{"status": "sending"}]
    finish_delivery(settings, recovered, send_with_stub(provider, settings, recovered))
    assert requests[0] == requests[1]
    assert len(provider_acceptances) == 1
    assert claim_delivery(settings) is None
    assert rows(dsn, """
        SELECT status, provider_message_id, attempt_count FROM public.email_deliveries
    """) == [{"status": "accepted", "provider_message_id": "provider_id", "attempt_count": 2}]


def test_retry_exhaustion_and_replay_deadline(settings, tenants, dsn):
    assert post_call(tenants[0], "call_retry").status_code == 200
    for attempt in range(1, 4):
        row = claim_delivery(settings)
        assert row["attempt_count"] == attempt
        result = send_with_stub(lambda request: httpx.Response(429, headers={"Retry-After": "120"}), settings, row)
        finish_delivery(settings, row, result)
        if attempt < 3:
            scheduled = rows(dsn, """
                SELECT extract(epoch FROM next_attempt_at - updated_at) AS seconds
                FROM public.email_deliveries
            """)
            assert scheduled[0]["seconds"] == 120
            rows(dsn, "UPDATE public.email_deliveries SET next_attempt_at = now() RETURNING id")
    assert claim_delivery(settings) is None
    assert rows(dsn, "SELECT status, attempt_count FROM public.email_deliveries") == [
        {"status": "failed", "attempt_count": 3}
    ]

    assert post_call(tenants[0], "call_expired").status_code == 200
    expired = claim_delivery(settings)
    rows(dsn, """
        UPDATE public.email_deliveries SET next_attempt_at = now(), first_attempt_at = now() - interval '24 hours'
        WHERE id = %s RETURNING id
    """, (expired["id"],))
    assert claim_delivery(settings) is None
    assert rows(dsn, "SELECT status FROM public.email_deliveries WHERE id = %s", (expired["id"],)) == [
        {"status": "needs_review"}
    ]


def test_final_claim_crash_is_parked_for_review(settings, tenants, dsn):
    settings = settings.model_copy(update={"email_max_retries": 0})
    assert post_call(tenants[0], "call_final_attempt").status_code == 200
    row = claim_delivery(settings)
    assert send_with_stub(lambda _: httpx.Response(200, json={"id": "accepted"}), settings, row).message_id
    rows(dsn, "UPDATE public.email_deliveries SET next_attempt_at = now() RETURNING id")
    assert claim_delivery(settings) is None
    assert rows(dsn, "SELECT status, last_error FROM public.email_deliveries") == [
        {"status": "needs_review", "last_error": "attempts_exhausted"}
    ]


def test_monitor_reads_backlog_and_unacknowledged_failures(settings, tenants, dsn):
    assert post_call(tenants[0], "call_monitor").status_code == 200
    rows(dsn, "UPDATE public.email_deliveries SET next_attempt_at = now() - interval '6 minutes' RETURNING id")
    health = admin_database(settings).rpc("email_outbox_health", {}).execute().data
    assert health["due_count"] == 1
    assert health["oldest_due_seconds"] >= 360
    delivery = claim_delivery(settings)
    finish_delivery(settings, delivery, SendResult(error="http_422"))
    rows(dsn, """
        UPDATE public.email_deliveries SET updated_at = now() - interval '1 day' RETURNING id
    """)
    assert admin_database(settings).rpc("email_outbox_health", {}).execute().data["unacknowledged_failed"] == 1
    rows(dsn, "UPDATE public.email_deliveries SET alert_acknowledged_at = now() RETURNING id")
    assert admin_database(settings).rpc("email_outbox_health", {}).execute().data["unacknowledged_failed"] == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege), psycopg.connect(dsn) as db:
        db.execute("SET LOCAL ROLE anon")
        db.execute("SELECT public.email_outbox_health()")


def test_quota_deferral_reclaims_with_a_fresh_replay_window(settings, tenants, dsn):
    assert post_call(tenants[0], "call_quota_reset").status_code == 200
    first = claim_delivery(settings)
    finish_delivery(settings, first, SendResult(
        error="daily_quota_exceeded", retryable=True, retry_after=timedelta(hours=24),
    ))
    assert claim_delivery(settings) is None
    rows(dsn, "UPDATE public.email_deliveries SET next_attempt_at = now() RETURNING id")
    second = claim_delivery(settings)
    assert second["first_attempt_at"] > first["first_attempt_at"]
    assert second["attempt_count"] == 2
    assert second["idempotency_key"] == first["idempotency_key"]


@pytest.mark.parametrize(("assignment", "error"), [
    ("status = 'typo'", psycopg.errors.CheckViolation),
    ("next_attempt_at = null", psycopg.errors.CheckViolation),
    ("tenant_id = %s", psycopg.errors.ForeignKeyViolation),
])
def test_delivery_rejects_unclaimable_rows(tenants, dsn, assignment, error):
    assert post_call(tenants[0], "call_delivery_constraints").status_code == 200
    with pytest.raises(error), psycopg.connect(dsn) as db:
        params = (tenants[1],) if "%s" in assignment else ()
        db.execute("UPDATE public.email_deliveries SET " + assignment, params)
