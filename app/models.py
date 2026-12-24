from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func

from .database import Base


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    domain = Column(String(120), unique=True, index=True, nullable=False)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    name = Column(String, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    role = Column(String, nullable=False)
    status = Column(String, default="active", nullable=False)
    password_hash = Column(String, nullable=True)
    disabled_reason = Column(String, nullable=True)
    token_version = Column(Integer, default=0, nullable=False)


class AuthToken(Base):
    __tablename__ = "auth_tokens"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    type = Column(String(20), nullable=False)
    token_hash = Column(String(64), index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserIdentity(Base):
    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint("provider", "provider_sub", name="uq_identity_provider_sub"),
        UniqueConstraint("user_id", "provider", name="uq_identity_user_provider"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    provider = Column(String, nullable=False)
    provider_sub = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OAuthState(Base):
    __tablename__ = "oauth_states"

    id = Column(Integer, primary_key=True)
    provider = Column(String, nullable=False)
    state_hash = Column(String, unique=True, index=True, nullable=False)
    nonce = Column(String, nullable=False)
    code_verifier = Column(String, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Workspace(Base):
    __tablename__ = "workspaces"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    name = Column(String(120), nullable=False)
    description = Column(String(500), default="", nullable=False)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_member"),
    )

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("workspaces.id"), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    added_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Link(Base):
    __tablename__ = "links"

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("workspaces.id"), index=True, nullable=False)
    created_by = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    code = Column(String(120), unique=True, index=True, nullable=False)
    name = Column(String(120), nullable=True)
    destination_url = Column(String, nullable=False)
    title = Column(String(200), nullable=True)
    rate_limit_per_link = Column(Integer, nullable=True)
    rate_limit_per_ip_per_link = Column(Integer, nullable=True)
    deleted_at = Column(DateTime(timezone=True), index=True, nullable=True)
    delete_version = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LinkShare(Base):
    __tablename__ = "link_shares"
    __table_args__ = (
        UniqueConstraint("link_id", "user_id", name="uq_link_share_user"),
    )

    id = Column(Integer, primary_key=True)
    link_id = Column(Integer, ForeignKey("links.id"), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Click(Base):
    __tablename__ = "clicks"

    id = Column(Integer, primary_key=True)
    event_id = Column(String(64), unique=True, nullable=True)
    link_id = Column(Integer, ForeignKey("links.id", ondelete="CASCADE"), index=True, nullable=False)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)
    referrer = Column(String, nullable=True)
    ip_hash = Column(String(64), nullable=False)


class Report(Base):
    __tablename__ = "reports"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    created_by = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    workspace_id = Column(Integer, ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True)
    link_id = Column(Integer, ForeignKey("links.id", ondelete="SET NULL"), nullable=True)
    format = Column(String(16), default="csv", nullable=False)
    status = Column(String(20), default="queued", index=True, nullable=False)
    attempts = Column(Integer, default=0, nullable=False)
    download_token = Column(String(64), nullable=False)
    storage_key = Column(String(255), nullable=True)
    error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    event_id = Column(String(64), unique=True, nullable=False)
    type = Column(String(50), nullable=False)
    link_id = Column(Integer, ForeignKey("links.id", ondelete="SET NULL"), nullable=True)
    title = Column(String(200), nullable=False)
    message = Column(String(500), nullable=False)
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    actor_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    target_user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=True)
    link_id = Column(Integer, ForeignKey("links.id", ondelete="SET NULL"), index=True, nullable=True)
    event_id = Column(String(64), unique=True, nullable=False)
    action = Column(String(64), nullable=False)
    details = Column(String(1000), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)


class EmailDelivery(Base):
    __tablename__ = "email_deliveries"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=True)
    event_id = Column(String(64), unique=True, nullable=False)
    template = Column(String(40), default="email", nullable=False)
    recipient_email = Column(String, nullable=False)
    subject = Column(String(300), nullable=False)
    priority = Column(Integer, default=5, nullable=False)
    attempts = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=4, nullable=False)
    last_smtp_response = Column(String(500), nullable=True)
    next_retry_at = Column(DateTime(timezone=True), nullable=True)
    payload_json = Column(Text, nullable=True)
    status = Column(String(20), default="sending", index=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
        UniqueConstraint("user_id", "scope", "key", name="uq_idempotency_user_scope_key"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    scope = Column(String(64), nullable=False)
    key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    link_id = Column(Integer, ForeignKey("links.id", ondelete="CASCADE"), nullable=True)
    report_id = Column(Integer, ForeignKey("reports.id", ondelete="CASCADE"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)