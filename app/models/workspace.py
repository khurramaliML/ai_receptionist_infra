from uuid import UUID

from pydantic import BaseModel, EmailStr


class TenantWorkspace(BaseModel):
    id: UUID
    name: str
    secret_key_ref: str
    sender_name: str
    sender_email: EmailStr | None
