from pydantic import BaseModel, EmailStr


class TenantWorkspace(BaseModel):
    secret_key_ref: str
    sender_name: str
    sender_email: EmailStr | None
