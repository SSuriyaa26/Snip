import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, EmailStr, Field, field_validator

Role = Literal["admin", "coordinator", "member", "viewer"]
NewUserRole = Literal["coordinator", "member", "viewer"]


class SignupIn(BaseModel):
    name: str = Field(min_length=1)
    email: EmailStr
    workspace_name: str = Field(min_length=1)
    password: str
    accept_terms: bool


class SignupOut(BaseModel):
    message: str = "Verification code sent to your email."
    email: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    must_change_password: bool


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


class UserPageOut(BaseModel):
    items: list[UserOut]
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
    user_ids: list[int] = Field(min_length=1)


class WorkspaceOut(BaseModel):
    id: int
    name: str
    description: str
    link_count: int
    role: Role


class WorkspaceDetailOut(WorkspaceOut):
    members: list[UserOut]


LINK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
RESERVED_LINK_NAMES = {"auth", "users", "workspaces", "links", "docs", "redoc", "openapi.json"}


class LinkCreateIn(BaseModel):
    destination_url: str
    workspace_id: int
    name: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=200)
    tags: list[str] = Field(default_factory=list)

    @field_validator("destination_url")
    @classmethod
    def validate_destination_url(cls, value: str) -> str:
        url = value.strip()
        if not url or any(c.isspace() for c in url):
            raise ValueError("Invalid destination URL")
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            raise ValueError("Destination URL must use http or https with a valid host")
        return url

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

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))


class LinkOut(BaseModel):
    id: int
    workspace_id: int
    code: str
    name: str | None = None
    short_url: str
    destination_url: str
    title: str | None = None
    tags: list[str]
    created_by: int
    created_at: datetime
