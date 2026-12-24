import re
from datetime import datetime
from typing import Generic, Literal, TypeVar
from urllib.parse import urlsplit
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

T = TypeVar("T")
Role = Literal["admin", "coordinator", "member", "viewer"]
NewUserRole = Literal["coordinator", "member", "viewer"]


class SignupIn(BaseModel):
    name: str = Field(min_length=1)
    email: EmailStr
    company_name: str = Field(min_length=1)
    password: str
    accept_terms: bool


class SignupOut(BaseModel):
    message: str = "Verification code sent to your email."
    email: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    must_change_password: bool


class LoginChallengeOut(BaseModel):
    mfa_required: bool = True
    challenge_token: str
    email: str
    message: str = "Verification code sent to your email."


class LoginVerifyIn(BaseModel):
    challenge_token: str
    code: str


class ChallengeIn(BaseModel):
    challenge_token: str


class SetPasswordIn(BaseModel):
    new_password: str
    confirm_password: str


class UserCreateIn(BaseModel):
    name: str = Field(min_length=1)
    email: EmailStr
    role: NewUserRole


class DisableIn(BaseModel):
    reason: str = Field(min_length=1)


class UserOut(BaseModel):
    id: int
    name: str
    email: str
    role: Role
    status: str
    disabled_reason: str | None = None


class PageOut(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int
    pages: int


class UserWithTempPasswordOut(BaseModel):
    user: UserOut
    temporary_password: str
    note: str = "Shown only once. It is stored as a hash and cannot be retrieved again."


class MeOut(UserOut):
    tenant_name: str
    tenant_domain: str


class EmailIn(BaseModel):
    email: EmailStr


class CodeIn(BaseModel):
    email: EmailStr
    code: str


class ResetIn(CodeIn):
    new_password: str
    confirm_password: str


class MagicLinkVerifyIn(BaseModel):
    token: str


class ResetLinkIn(MagicLinkVerifyIn):
    new_password: str
    confirm_password: str


class WorkspaceCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    member_ids: list[int] = Field(default_factory=list)


class WorkspaceMembersIn(BaseModel):
    user_ids: list[int] = Field(default_factory=list)
    email: EmailStr | None = None

    @model_validator(mode="after")
    def require_target(self):
        if not self.user_ids and self.email is None:
            raise ValueError("Provide user_ids or email")
        return self


class WorkspaceOut(BaseModel):
    id: int
    name: str
    description: str
    link_count: int = 0
    member_count: int = 0
    role: Role


class WorkspaceDetailOut(WorkspaceOut):
    members: list[UserOut]


LINK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
RESERVED_LINK_NAMES = {
    "auth",
    "users",
    "workspaces",
    "links",
    "reports",
    "notifications",
    "audit",
    "emails",
    "docs",
    "redoc",
    "openapi.json",
}


def validate_http_url(value: str) -> str:
    url = value.strip()
    if not url or any(c.isspace() for c in url):
        raise ValueError("Invalid destination URL")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("Destination URL must use http or https with a valid host")
    return url


class LinkCreateIn(BaseModel):
    destination_url: str
    workspace_id: int
    name: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=200)
    rate_limit_per_link: int | None = Field(default=None, ge=1)
    rate_limit_per_ip_per_link: int | None = Field(default=None, ge=1)

    @field_validator("destination_url")
    @classmethod
    def validate_destination_url(cls, value: str) -> str:
        return validate_http_url(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not LINK_NAME_RE.fullmatch(cleaned):
            raise ValueError("Link name may only contain letters, numbers, hyphens, and underscores")
        if cleaned.lower() in RESERVED_LINK_NAMES:
            raise ValueError("This link name is reserved")
        return cleaned


class LinkUpdateIn(BaseModel):
    destination_url: str | None = None
    title: str | None = Field(default=None, max_length=200)
    rate_limit_per_link: int | None = Field(default=None, ge=1)
    rate_limit_per_ip_per_link: int | None = Field(default=None, ge=1)

    @field_validator("destination_url")
    @classmethod
    def validate_destination_url(cls, value: str | None) -> str | None:
        return validate_http_url(value) if value is not None else None


class LinkShareIn(BaseModel):
    user_id: int
    expires_at: datetime | None = None


class LinkShareOut(BaseModel):
    user_id: int
    name: str
    email: str
    expires_at: datetime | None = None


class LinkOut(BaseModel):
    id: int
    workspace_id: int
    workspace_name: str = ""
    code: str
    name: str | None = None
    short_url: str
    destination_url: str
    title: str | None = None
    rate_limit_per_link: int | None = None
    rate_limit_per_ip_per_link: int | None = None
    owner_id: int
    owner: str = ""
    owner_status: str = "active"
    click_count: int = 0
    deleted_at: datetime | None = None
    days_left: int | None = None
    expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ClickOut(BaseModel):
    id: int
    link_id: int
    timestamp: datetime
    referrer: str | None = None
    ip_hash: str


class ClickPageOut(PageOut[ClickOut]):
    link_id: int
    code: str
    click_count: int


class LinkClickSummaryOut(BaseModel):
    link_id: int
    code: str
    title: str | None = None
    short_url: str
    destination_url: str
    workspace_id: int
    click_count: int = 0


ReportFormat = Literal["csv", "json"]
ReportStatus = Literal["queued", "running", "ready", "failed"]


class ReportCreateIn(BaseModel):
    workspace_id: int | None = None
    link_id: int | None = None
    format: ReportFormat = "csv"


class ReportOut(BaseModel):
    id: int
    workspace_id: int | None = None
    link_id: int | None = None
    format: ReportFormat
    status: ReportStatus
    attempts: int = 0
    download_url: str | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    expires_at: datetime | None = None


class NotificationOut(BaseModel):
    id: int
    type: str
    link_id: int | None = None
    title: str
    message: str
    read_at: datetime | None = None
    created_at: datetime


class NotificationPageOut(PageOut[NotificationOut]):
    unread_count: int = 0


class AuditLogOut(BaseModel):
    id: int
    actor_id: int
    target_user_id: int | None = None
    link_id: int | None = None
    event_id: str
    action: str
    details: str | None = None
    created_at: datetime


class EmailDeliveryOut(BaseModel):
    id: int
    event_id: str
    template: str
    recipient_email: str
    subject: str
    priority: int
    attempts: int
    max_attempts: int
    last_smtp_response: str | None = None
    next_retry_at: datetime | None = None
    status: str
    created_at: datetime
    sent_at: datetime | None = None


class EmailLogPageOut(PageOut[EmailDeliveryOut]):
    sent_24h: int = 0
    retrying_count: int = 0
    failed_count: int = 0
