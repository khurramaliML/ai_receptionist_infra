from dataclasses import dataclass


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
