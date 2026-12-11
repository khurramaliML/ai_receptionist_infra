from dataclasses import dataclass
from email.headerregistry import Address

from app.values import single_line


def from_address(sender_name: str, sender_email: str | None, host_email: str) -> str:
    """Same From header the call summaries use: workspace sender, or HOST_EMAIL."""
    return str(Address(
        display_name=single_line(sender_name, 200),
        addr_spec=sender_email or host_email,
    ))


@dataclass(frozen=True)
class OutboundEmail:
    template_name: str
    recipient_role: str
    to: str | None
    subject: str
    html: str

    def payload(self, sender: str) -> dict:
        return {"from": sender, "to": [self.to] if self.to else [],
                "subject": self.subject, "html": self.html}
