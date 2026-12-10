import logging
from datetime import UTC, datetime, timedelta
from email.headerregistry import Address

import httpx

from app.config import Settings
from app.models.retell import CreditExhaustedCall
from app.models.tenant import Tenant
from app.models.workspace import TenantWorkspace
from app.services.context import format_call_datetime
from app.services.rendering import render_template
from app.values import single_line

logger = logging.getLogger(__name__)

CREDIT_EMAIL_KIND = "credits-exhausted"
CREDIT_SLACK_KIND = "credits-exhausted-slack"
CREDIT_TEMPLATE = "credits-exhausted.html"
SLACK_TIMEOUT_SECONDS = 3.0


def is_credit_exhausted(payload: dict) -> bool:
    if payload.get("event") not in ("call_ended", "call_analyzed"):
        return False
    call = payload.get("call")
    if not isinstance(call, dict):
        return False
    return call.get("call_status") == "error" and call.get("disconnection_reason") == "credit_exhausted"


def build_credit_context(
    call: CreditExhaustedCall, tenant: Tenant, workspace: TenantWorkspace, cooldown_minutes: int,
) -> dict[str, str]:
    started = call.start_timestamp if call.start_timestamp is not None else call.end_timestamp
    return {
        "business_name": tenant.name,
        "workspace_name": workspace.name,
        "summary": (
            f"An inbound caller to {tenant.name} was not connected. "
            f"The Retell workspace {workspace.name} has no credits left."
        ),
        "call_datetime": format_call_datetime(started, tenant.timezone),
        "cooldown_until": _cooldown_until(cooldown_minutes, tenant.timezone),
    }


def credit_email_job(
    settings: Settings, workspace: TenantWorkspace, context: dict[str, str],
) -> tuple[dict | None, dict]:
    receivers = [str(address) for address in settings.alerts_email_receivers]
    if not receivers:
        return None, {}
    sender = str(Address(
        display_name=single_line(workspace.sender_name, 200),
        addr_spec=workspace.sender_email or settings.host_email,
    ))
    subject = single_line(
        f"[Credits exhausted] {context['business_name']} receptionist is not answering",
        200,
    )
    payload = {
        "from": sender,
        "to": receivers,
        "subject": subject,
        "html": render_template(CREDIT_TEMPLATE, context),
    }
    return (
        {"email_kind": CREDIT_EMAIL_KIND, "recipient_role": "ops", "recipient_email": receivers[0]},
        {"email_payloads": {CREDIT_EMAIL_KIND: payload}},
    )


def slack_message(context: dict[str, str]) -> dict:
    return {
        "text": (
            f"Credits exhausted: {context['business_name']} ({context['workspace_name']}) "
            "is rejecting calls."
        ),
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "Credits exhausted"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": (
                f"{_mrkdwn(context['summary'])}\n\n"
                "Buy credits for this workspace, or confirm auto-recharge succeeded."
            )}},
            {"type": "section", "fields": [
                _field("Business", context["business_name"]),
                _field("Workspace", context["workspace_name"]),
                _field("Time", context["call_datetime"]),
            ]},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": (
                "Reason: credit balance is zero. No further alerts for this workspace "
                f"until {_mrkdwn(context['cooldown_until'])}."
            )}]},
        ],
    }


def post_credit_slack(url: str, message: dict) -> bool:
    try:
        response = httpx.post(
            url, json=message, headers={"Content-Type": "application/json"}, timeout=SLACK_TIMEOUT_SECONDS,
        )
        if response.status_code == 200 and response.text.strip() == "ok":
            return True
        logger.error("credit_alert_slack_failed status=%s", response.status_code)
    except Exception as exc:
        logger.error("credit_alert_slack_failed error_class=%s", type(exc).__name__)
    return False


def _cooldown_until(minutes: int, timezone_name: str) -> str:
    deadline = datetime.now(UTC) + timedelta(minutes=minutes)
    return format_call_datetime(int(deadline.timestamp() * 1000), timezone_name)


def _field(label: str, value: str) -> dict:
    return {"type": "mrkdwn", "text": f"*{_mrkdwn(label)}*\n{_mrkdwn(value)}"}


def _mrkdwn(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
