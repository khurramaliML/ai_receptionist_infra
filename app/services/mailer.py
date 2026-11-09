import logging
from dataclasses import dataclass

import resend

from app.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OutboundEmail:
    call_id: str
    template_name: str
    to: str
    subject: str
    html: str

    @property
    def idempotency_key(self) -> str:
        return f"{self.call_id}/{self.template_name}"[:256]


def send_html(email: OutboundEmail, settings: Settings) -> None:
    resend.api_key = settings.resend_api_key.get_secret_value()
    params: resend.Emails.SendParams = {
        "from": settings.host_email,
        "to": [email.to],
        "subject": email.subject,
        "html": email.html,
    }
    options: resend.Emails.SendOptions = {"idempotency_key": email.idempotency_key}
    resend.Emails.send(params, options)


def deliver(emails: list[OutboundEmail], settings: Settings) -> None:
    for email in emails:
        try:
            send_html(email, settings)
        except Exception as exc:
            logger.error(
                "email_failed call_id=%s template=%s error_class=%s",
                email.call_id,
                email.template_name,
                type(exc).__name__,
            )
            continue
        logger.info("email_sent call_id=%s template=%s", email.call_id, email.template_name)
