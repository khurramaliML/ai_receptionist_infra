from uuid import UUID

from app.config import Settings
from app.services.rendering import render_template
from app.values import single_line

EMAIL_KIND = "webhook-unauthorized"
TEMPLATE = "webhook-unauthorized.html"
REASON_DESCRIPTIONS = {
    "missing_signature": "No x-retell-signature header was sent.",
    "invalid_signature": "The signature does not match the workspace signing key.",
    "missing_agent_id": "The agent id is missing or unusable.",
    "unknown_tenant": "The tenant id is not an active tenant.",
    "unknown_agent": "The agent id is not registered for this tenant.",
    "missing_signing_key": "The workspace signing key is not set on the server.",
}


def webhook_unauthorized_email_job(
    settings: Settings,
    tenant_id: UUID,
    reason: str,
    agent_id: str | None,
    workspace_id: UUID | None,
) -> dict:
    receivers = [str(address) for address in settings.alerts_email_receivers]
    context = _context(tenant_id, reason, agent_id, workspace_id)
    subject = single_line(
        "[Webhook unauthorized] "
        f"{context['reason']} tenant {context['tenant_id']} "
        f"agent {context['agent_id']} workspace {context['workspace_id']}",
        200,
    )
    payload = {
        "from": str(settings.host_email),
        "to": receivers,
        "subject": subject,
        "html": render_template(TEMPLATE, context),
    }
    return {
        "email_kind": EMAIL_KIND,
        "recipient_role": "ops",
        "recipient_email": receivers[0],
        "send_payload": payload,
    }


def slack_message(
    reason: str, tenant_id: UUID, agent_id: str | None, workspace_id: UUID | None,
) -> dict:
    context = _context(tenant_id, reason, agent_id, workspace_id)
    text = (
        f"Webhook unauthorized: {context['reason']} — {context['reason_description']} "
        f"Tenant {context['tenant_id']}."
    )
    return {
        "text": text,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "Webhook unauthorized"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": _mrkdwn(
                f"Retell rejected a webhook for tenant {context['tenant_id']}. "
                f"{context['reason']}: {context['reason_description']}"
            )}},
            {"type": "section", "fields": [
                _field("Reason", f"{context['reason']} — {context['reason_description']}"),
                _field("Tenant", context["tenant_id"]),
                _field("Agent", context["agent_id"]),
                _field("Workspace", context["workspace_id"]),
            ]},
        ],
    }


def _context(
    tenant_id: UUID, reason: str, agent_id: str | None, workspace_id: UUID | None,
) -> dict[str, str]:
    return {
        "reason": reason,
        "reason_description": REASON_DESCRIPTIONS.get(reason, ""),
        "tenant_id": str(tenant_id),
        "agent_id": agent_id or "-",
        "workspace_id": str(workspace_id) if workspace_id is not None else "-",
    }


def _field(label: str, value: str) -> dict:
    return {"type": "mrkdwn", "text": f"*{_mrkdwn(label)}*\n{_mrkdwn(value)}"}


def _mrkdwn(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
