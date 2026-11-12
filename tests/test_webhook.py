import hashlib
import hmac
import json
import logging
import time
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from jinja2 import TemplateNotFound

from app.config import get_settings
from app.main import app
from app.models.retell import CallAnalyzedEvent
from app.models.tenant import Tenant
from app.services.dispatch import emails_for_event
from app.services.signature import verify_retell_signature

_TENANT = Tenant(
    id=UUID("7f2c1ce0-b8b2-44a2-b113-670bd1dac735"),
    name="Lumière",
    address="1 Test Street",
    owner_email="owner@example.com",
    business_phone="+1 (212) 555-0100",
    timezone="America/New_York",
    email_from_name="Lumiere",
    retell_agent_id="agent_test",
    retell_secret_ref="RETELL_TEST_API_KEY",
    reschedule_url="https://spa.example/reschedule",
)
_DEFAULT_SIGNATURE = object()


@pytest.mark.parametrize(("request_type", "supplied_email", "expected"), [
    ("rescheduling", None, ["saved@example.com"]),
    ("cancellation", "invalid", ["saved@example.com"]),
    ("cancellation", "current@example.com", ["current@example.com"]),
    ("booking", None, [None]),
])
def test_saved_email_is_only_a_fallback_for_appointment_changes(request_type, supplied_email, expected):
    event = CallAnalyzedEvent.model_validate(_payload(
        request_type=request_type, booking_confirmed=True, caller_email=supplied_email,
    ))
    emails = emails_for_event(event, _TENANT, saved_email="saved@example.com")
    assert [email.to for email in emails if email.recipient_role == "customer"] == expected


def signed(body: bytes, secret: str = "test-retell-key") -> str:
    timestamp = str(int(time.time() * 1000))
    digest = hmac.new(secret.encode(), body + timestamp.encode(), hashlib.sha256).hexdigest()
    return f"v={timestamp},d={digest}"


@pytest.fixture
def sent(monkeypatch):
    messages: list[dict] = []

    def capture(_settings, tenant, event):
        for email in emails_for_event(event, tenant):
            messages.append({"params": email.payload("Lumiere <notifications@example.com>"),
                             "template": email.template_name})

    monkeypatch.setattr("app.routes.webhook.record_call", capture)
    return messages


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.routes.webhook.active_tenant", lambda *_: _TENANT)
    return TestClient(app)


def _payload(**analysis):
    data = {
        "request_type": "inquiry",
        "booking_confirmed": False,
        "caller_name": "Alex",
        "caller_phone": "+1 (213) 777-1234",
        "caller_email": "alex@example.com",
        "requested_service": "Facial",
        "preferred_time": "Thursday afternoon",
        "appointment_date": "May 2, 2024",
        "appointment_time": "10:00 AM",
        "appointment_timezone": "ET",
        "confirmed_appointment_date": "May 3, 2024",
        "confirmed_appointment_time": "2:00 PM",
        "call_score": "8",
        "call_flag": "follow_up",
    }
    data.update(analysis)
    return {
        "event": "call_analyzed",
        "role": "ignored-envelope",
        "call": {
            "call_id": "call_123",
            "agent_id": "agent_test",
            "start_timestamp": 1714608475945,
            "recording_url": "https://cdn.example/recording",
            "transcript": "not used",
            "call_analysis": {
                "call_summary": "Alex asked about a facial.",
                "custom_analysis_data": data,
            },
        },
    }


def _post(client, body, signature=_DEFAULT_SIGNATURE):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    elif isinstance(body, str):
        body = body.encode()
    if signature is _DEFAULT_SIGNATURE:
        signature = signed(body)
    headers = {"x-retell-signature": signature} if signature else {}
    return client.post(f"/webhooks/retell/{_TENANT.id}", content=body, headers=headers)


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_missing_or_bad_signature_sends_nothing(client, monkeypatch):
    monkeypatch.setattr("app.routes.webhook.record_call", lambda *_: pytest.fail("Unexpected write"))

    missing = _post(client, _payload(), signature=None)
    forged = _post(client, _payload(), signature="v=1,d=not-a-real-signature")

    assert missing.status_code == 401
    assert forged.status_code == 401
    assert missing.json()["detail"] == "Unauthorized"
    assert verify_retell_signature("{}", None, "test-retell-key") is False
    assert verify_retell_signature("{}", "v=1,d=nope", "test-retell-key") is False


def test_other_events_are_acknowledged(client, sent):
    response = _post(client, {"event": "call_ended", "call": {"call_id": "call_123"}})
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}
    assert sent == []


def test_call_analyzed_always_sends_owner_summary(client, sent):
    response = _post(client, _payload())
    assert response.status_code == 200
    assert len(sent) == 1
    params = sent[0]["params"]
    assert params["to"] == ["owner@example.com"]
    assert params["from"] == "Lumiere <notifications@example.com>"
    assert params["subject"] == "Call summary: Alex — inquiry"
    assert "Alex asked about a facial." in params["html"]
    assert "Call QA" in params["html"]
    assert 'bgcolor="#eef3f0"' in params["html"]
    assert "Call summary" in params["html"]
    assert "Call score" in params["html"]
    assert ">8<" in params["html"]
    assert "Call flag" in params["html"]
    assert "follow_up" in params["html"]
    assert sent[0]["template"] == "owner-call-summary.html"


def test_confirmed_booking_emails_owner_and_customer(client, sent):
    response = _post(
        client,
        _payload(request_type="Booking", booking_confirmed="true"),
    )
    assert response.status_code == 200
    assert [item["params"]["subject"] for item in sent] == [
        "Call summary: Alex — Booking",
        "New booking: Alex — Thursday afternoon",
        "Your appointment at Lumière is confirmed",
    ]
    assert sent[1]["params"]["to"] == ["owner@example.com"]
    assert sent[2]["params"]["to"] == ["alex@example.com"]
    assert "https://spa.example/reschedule" in sent[2]["params"]["html"]
    assert "+12125550100" in sent[2]["params"]["html"]
    assert "Booking Date &amp; Time" in sent[1]["params"]["html"]
    assert "May 3, 2024 at 2:00 PM" in sent[1]["params"]["html"]
    assert "May 2, 2024" not in sent[1]["params"]["html"]
    assert "Booking Date &amp; Time" in sent[2]["params"]["html"]
    assert "May 3, 2024 at 2:00 PM" in sent[2]["params"]["html"]
    assert sent[2]["template"] == "customer-confirmation.html"


def test_call_flag_none_displays_not_available(client, sent):
    response = _post(client, _payload(call_flag="none"))
    assert response.status_code == 200
    html = sent[0]["params"]["html"]
    assert "Not Available" in html
    assert ">none<" not in html


def test_unconfirmed_booking_sends_summary_only(client, sent):
    response = _post(client, _payload(request_type="booking", booking_confirmed="false"))
    assert response.status_code == 200
    assert len(sent) == 1
    assert sent[0]["params"]["subject"].startswith("Call summary:")


@pytest.mark.parametrize(
    ("request_type", "customer_subject", "template"),
    [
        ("rescheduling", "Your Lumière appointment has been rescheduled", "customer-reschedule.html"),
        ("cancellation", "Your Lumière appointment has been cancelled", "customer-cancellation.html"),
    ],
)
def test_reschedule_and_cancellation(client, sent, request_type, customer_subject, template):
    response = _post(client, _payload(request_type=request_type, booking_confirmed=False))
    assert response.status_code == 200
    assert len(sent) == 3
    assert sent[0]["params"]["to"] == ["owner@example.com"]
    assert sent[1]["params"]["to"] == ["owner@example.com"]
    assert sent[2]["params"]["to"] == ["alex@example.com"]
    assert sent[2]["params"]["subject"] == customer_subject
    assert sent[2]["template"] == template


def test_extra_properties_are_ignored(client, sent):
    body = _payload()
    body["call"]["call_analysis"]["custom_analysis_data"]["role"] = "admin"
    response = _post(client, body)
    assert response.status_code == 200
    assert len(sent) == 1
    assert "admin" not in sent[0]["params"]["html"]


def test_caller_name_is_escaped(client, sent):
    response = _post(client, _payload(caller_name="<script>alert(1)</script>"))
    assert response.status_code == 200
    html = sent[0]["params"]["html"]
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_non_https_recording_url_is_not_linked(client, sent):
    body = _payload()
    body["call"]["recording_url"] = "javascript:alert(1)"
    response = _post(client, body)
    assert response.status_code == 200
    html = sent[0]["params"]["html"]
    assert "javascript:" not in html

    sent.clear()
    body["call"]["recording_url"] = "http://evil.example/recording"
    response = _post(client, body)
    assert response.status_code == 200
    assert "http://evil.example" not in sent[0]["params"]["html"]
    assert "View call details" not in sent[0]["params"]["html"]


def test_invalid_call_analyzed_is_rejected_and_logged(client, sent, caplog):
    with caplog.at_level(logging.WARNING):
        response = _post(
            client,
            {"event": "call_analyzed", "call": {"agent_id": "agent_test", "caller_email": "secret@example.com"}},
        )
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid call report"}
    assert sent == []
    assert "retell_event_invalid" in caplog.text
    assert "secret@example.com" not in caplog.text


def test_invalid_json_is_rejected(client, sent):
    response = _post(client, "{")
    assert response.status_code == 400
    assert sent == []


def test_oversized_body_is_rejected(client, sent):
    response = _post(client, b"{" + b"x" * 1_048_576)
    assert response.status_code == 413
    assert sent == []


def test_invalid_customer_email_keeps_blocked_intent(client, sent, caplog):
    with caplog.at_level(logging.INFO):
        response = _post(
            client,
            _payload(request_type="booking", booking_confirmed=True, caller_email="not-an-email"),
        )
    assert response.status_code == 200
    assert [item["params"]["to"] for item in sent] == [["owner@example.com"], ["owner@example.com"], []]
    assert "customer_email_missing" in caplog.text
    assert "not-an-email" not in caplog.text


def test_agent_mismatch_saves_nothing(client, sent):
    body = _payload()
    body["call"]["agent_id"] = "agent_other"
    assert _post(client, body).status_code == 401
    assert sent == []


def test_database_failure_requests_retry(client, monkeypatch):
    def unavailable(*_):
        raise httpx.ConnectError("sensitive database error")

    monkeypatch.setattr("app.routes.webhook.record_call", unavailable)
    response = _post(client, _payload())
    assert response.status_code == 503
    assert "sensitive" not in response.text


def test_render_failure_requests_retry(client, monkeypatch, caplog):
    def missing_template(*_):
        raise TemplateNotFound("test.html")

    monkeypatch.setattr("app.routes.webhook.record_call", missing_template)
    assert _post(client, _payload()).status_code == 503
    assert "retell_email_render_failed" in caplog.text
    assert "test.html" not in caplog.text
