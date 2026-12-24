from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy.orm import Session

from . import tokens
from .config import settings
from .email import build_invite_link_email, build_otp_email, build_temp_password_email
from .email_worker import dispatch_email_event, enqueue_email
from .models import User
from .schemas import ResetLinkIn, TokenOut, UserOut
from .security import create_token, generate_temp_password, hash_password, password_problems

GENERIC_CODE_SENT = {"message": "If that account exists, a code has been sent."}

STATUS_MAP = {
    "disabled": "disabled",
    "invited": "waiting_for_first_sign_in",
    "invite_revoked": "invite_revoked",
    "pending": "pending_verification",
}

BLOCKED_SIGNIN_MESSAGES = {
    "disabled": "Your account is disabled. Contact your workspace admin.",
    "pending": "Verify your email before signing in.",
    "invite_revoked": "Your invite has been revoked. Contact your workspace admin.",
}

LINK_ERRORS = {
    "expired": ("has expired.", "Ask your admin to resend a new link."),
    "revoked": ("has been revoked.", "Ask your admin to resend a new link."),
    "replaced": ("was already replaced.", "Open the latest email or ask your admin to resend a new link."),
    "used": ("has already been used.", "Ask your admin to resend a new link."),
    "invalid": ("is invalid.", "Ask your admin to resend a new link."),
}


def to_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        name=user.name,
        email=user.email,
        role=user.role,
        status=STATUS_MAP.get(user.status, "active"),
        disabled_reason=user.disabled_reason,
    )


def user_by_email(db: Session, email: str) -> User | None:
    return db.query(User).filter(User.email == email.lower()).first()


def active_user(db: Session, email: str, require_password: bool = True) -> User | None:
    user = user_by_email(db, email)
    if user and user.status == "active" and (not require_password or user.password_hash):
        return user
    return None


def ensure_can_sign_in(user: User) -> None:
    msg = BLOCKED_SIGNIN_MESSAGES.get(user.status)
    if msg:
        raise HTTPException(status.HTTP_403_FORBIDDEN, msg)


def issue_session(db: Session, user: User) -> TokenOut:
    user_id = user.id
    token_version = user.token_version or 0
    must_change = user.status == "invited"
    if db.new or db.dirty or db.deleted:
        db.commit()
    return TokenOut(
        access_token=create_token(user_id, token_version=token_version),
        must_change_password=must_change,
    )


def send_otp(
    db: Session,
    background: BackgroundTasks,
    user: User,
    token_type: str,
    purpose: str,
) -> None:
    code = tokens.create_otp(db, user, token_type)
    subject, body = build_otp_email(code, purpose)
    event, routing_key = enqueue_email(
        db,
        tenant_id=user.tenant_id,
        template="otp",
        to=user.email,
        subject=subject,
        body=body,
        priority=9,
        routing_key="email.security.otp",
    )
    db.commit()
    background.add_task(dispatch_email_event, event, routing_key)


def verify_otp_or_raise(
    db: Session,
    user: User,
    token_type: str,
    code: str,
    error_status: int = 400,
) -> None:
    if tokens.verify_otp(db, user, token_type, code.strip()):
        return
    db.commit()
    if tokens.otp_exhausted(db, user, token_type):
        raise HTTPException(error_status, "Too many failed attempts. Please request a new code.")
    raise HTTPException(error_status, "Code is incorrect or expired")


def check_passwords_match(new_password: str, confirm_password: str) -> None:
    if new_password != confirm_password:
        raise HTTPException(400, "Passwords do not match")


def validate_password(new_password: str, name: str, email: str) -> None:
    problems = password_problems(new_password, name, email)
    if problems:
        raise HTTPException(422, {"password_problems": problems})


def apply_new_password(db: Session, user: User, new_password: str) -> None:
    user.password_hash = hash_password(new_password)
    user.token_version = (user.token_version or 0) + 1
    if user.status == "invited":
        tokens.revoke_live(db, user, "invite_link")
        user.status = "active"


def mint_invite_email(
    db: Session,
    target: User,
    inviter_name: str,
    workspace_name: str,
    *,
    include_temp_password: bool = True,
    include_link: bool = True,
) -> tuple[str, str, str | None]:
    """Mint fresh invite credentials/link on target and return (subject, body, temp_password)."""
    invite_url = None
    if include_link:
        raw = tokens.create_link(db, target, "invite_link", minutes=tokens.INVITE_LINK_MINUTES)
        invite_url = f"{settings.base_url.rstrip('/')}/auth/invite/accept?token={raw}"

    if include_temp_password:
        temp = generate_temp_password()
        target.password_hash = hash_password(temp)
        subject, body = build_temp_password_email(target.name, inviter_name, workspace_name, temp, invite_url)
        return subject, body, temp

    assert invite_url is not None
    subject, body = build_invite_link_email(target.name, inviter_name, workspace_name, invite_url)
    return subject, body, None


def raise_link_error(status_code: int, reason: str, message: str, action: str) -> None:
    raise HTTPException(status_code, {"reason": reason, "message": message, "action": action})


def get_link_target(
    db: Session,
    token_type: str,
    raw_token: str,
    label: str,
    require_status: str | None = None,
    invalid_status: int = 400,
):
    row, reason = tokens.inspect_link(db, token_type, raw_token)
    user = db.get(User, row.user_id) if row else None
    if user is not None and user.status == "disabled":
        raise_link_error(
            status.HTTP_403_FORBIDDEN,
            "disabled",
            "Your account is disabled.",
            "Ask your admin to enable your account and resend a new link.",
        )
    if reason is not None:
        desc, action = LINK_ERRORS[reason]
        raise_link_error(invalid_status, reason, f"{label} {desc}", action)
    if user is None:
        raise_link_error(invalid_status, "invalid", f"{label} is invalid.", LINK_ERRORS["invalid"][1])
    ensure_can_sign_in(user)
    if require_status and user.status != require_status:
        fallback = "used" if user.status == "active" else "invalid"
        desc, action = LINK_ERRORS[fallback]
        raise_link_error(invalid_status, fallback, f"{label} {desc}", action)
    return row, user


def consume_password_link(
    db: Session,
    token_type: str,
    data: ResetLinkIn,
    label: str,
    require_status: str | None = None,
) -> User:
    check_passwords_match(data.new_password, data.confirm_password)
    row, user = get_link_target(db, token_type, data.token, label, require_status=require_status)
    validate_password(data.new_password, user.name, user.email)
    tokens.consume_link(row)
    apply_new_password(db, user, data.new_password)
    return user
