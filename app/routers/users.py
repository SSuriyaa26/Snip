from dataclasses import dataclass
from typing import Callable

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import tokens
from ..auth_helpers import to_out
from ..config import settings
from ..database import get_db, paginate
from ..deps import get_active_user, require_admin_or_coordinator
from ..email import build_invite_link_email, build_reset_link_email, build_temp_password_email
from ..email_worker import dispatch_email_event, enqueue_email
from ..models import Tenant, User
from ..schemas import DisableIn, PageOut, Role, UserCreateIn, UserOut, UserWithTempPasswordOut
from ..security import generate_temp_password, hash_password

router = APIRouter(prefix="/users", tags=["users"])


@dataclass(frozen=True)
class LinkSpec:
    token_type: str
    minutes: int
    path: str
    label: str
    template: str
    priority: int
    routing_key: str
    builder: Callable[..., tuple[str, str]]
    revoked_only_limit: bool = False


INVITE_LINK = LinkSpec(
    token_type="invite_link",
    minutes=tokens.INVITE_LINK_MINUTES,
    path="/auth/invite/accept",
    label="Invite link",
    template="invite_link",
    priority=5,
    routing_key="user.invited",
    builder=build_invite_link_email,
    revoked_only_limit=True,
)

RESET_LINK = LinkSpec(
    token_type="reset_link",
    minutes=30,
    path="/auth/reset-password/link",
    label="Password reset link",
    template="reset_link",
    priority=9,
    routing_key="email.security.reset_link",
    builder=build_reset_link_email,
)

BLOCKED_STATUS_ERRORS = {
    "disabled": "Enable this user first",
    "invite_revoked": "Invite was revoked. Invite this user again first",
}


def assert_can_manage(actor: User, target_role: str) -> None:
    if actor.role == "admin":
        return
    if target_role not in ("member", "viewer"):
        raise HTTPException(403, "Coordinators can only manage Members and Viewers")


def get_target(db: Session, actor: User, user_id: int) -> User:
    target = db.get(User, user_id)
    if target is None or target.tenant_id != actor.tenant_id:
        raise HTTPException(404, "User not found")
    if target.id == actor.id:
        raise HTTPException(400, "You can't do this to your own account")
    assert_can_manage(actor, target.role)
    return target


def get_manageable_target(
    db: Session,
    actor: User,
    user_id: int,
    extra_blocked: dict[str, str] | None = None,
) -> User:
    target = get_target(db, actor, user_id)
    errors = BLOCKED_STATUS_ERRORS if extra_blocked is None else {**BLOCKED_STATUS_ERRORS, **extra_blocked}
    if msg := errors.get(target.status):
        raise HTTPException(400, msg)
    return target


def start_invite(
    db: Session,
    background: BackgroundTasks,
    actor: User,
    target: User,
    tenant: Tenant | None = None,
    *,
    include_link: bool = True,
) -> UserWithTempPasswordOut:
    tenant = tenant or db.get(Tenant, actor.tenant_id)
    temp = generate_temp_password()
    target.password_hash = hash_password(temp)
    target.status = "invited"
    db.flush()

    invite_url = None
    if include_link:
        raw = tokens.create_link(db, target, "invite_link", minutes=tokens.INVITE_LINK_MINUTES)
        invite_url = f"{settings.base_url.rstrip('/')}/auth/invite/accept?token={raw}"

    out = to_out(target)
    target_email, target_name = target.email, target.name
    actor_name, tenant_name = actor.name, tenant.name
    subject, body = build_temp_password_email(target_name, actor_name, tenant_name, temp, invite_url)
    event, routing_key = enqueue_email(
        db,
        tenant_id=actor.tenant_id,
        template="invite",
        to=target_email,
        subject=subject,
        body=body,
        priority=5,
        routing_key="user.invited",
    )
    db.commit()

    background.add_task(dispatch_email_event, event, routing_key)
    return UserWithTempPasswordOut(user=out, temporary_password=temp)


def send_user_link(
    db: Session,
    background: BackgroundTasks,
    actor: User,
    target: User,
    spec: LinkSpec,
) -> dict[str, str]:
    recent = tokens.count_recent(db, target, spec.token_type, 24 * 60, revoked_only=spec.revoked_only_limit)
    if recent >= tokens.MAX_LINKS_PER_DAY:
        raise HTTPException(429, f"Too many {spec.label.lower()}s sent to this user today. Try again tomorrow.")
    tenant = db.get(Tenant, actor.tenant_id)
    raw = tokens.create_link(db, target, spec.token_type, minutes=spec.minutes)
    target_email, target_name = target.email, target.name
    actor_name, tenant_name = actor.name, tenant.name
    url = f"{settings.base_url.rstrip('/')}{spec.path}?token={raw}"
    subject, body = spec.builder(target_name, actor_name, tenant_name, url)
    event, routing_key = enqueue_email(
        db,
        tenant_id=actor.tenant_id,
        template=spec.template,
        to=target_email,
        subject=subject,
        body=body,
        priority=spec.priority,
        routing_key=spec.routing_key,
    )
    db.commit()

    background.add_task(dispatch_email_event, event, routing_key)
    return {"message": f"{spec.label} sent to {target_email}."}


@router.get("", response_model=PageOut[UserOut])
def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    role: Role | None = None,
    actor: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    can_list_all = actor.role in ("admin", "coordinator")
    can_list_viewers = actor.role == "member" and role == "viewer"
    if not (can_list_all or can_list_viewers):
        raise HTTPException(403, "Admins and coordinators only")
    query = db.query(User).filter(User.tenant_id == actor.tenant_id)
    if role is not None:
        query = query.filter(User.role == role)
    users, total, pages = paginate(query.order_by(User.id), page, page_size)
    return PageOut(
        items=[to_out(u) for u in users],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.post("", response_model=UserWithTempPasswordOut, status_code=201)
def add_user(
    data: UserCreateIn,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    assert_can_manage(actor, data.role)

    email = data.email.lower()
    tenant = db.get(Tenant, actor.tenant_id)
    if "@" in tenant.domain:
        raise HTTPException(400, "Personal workspaces cannot add team members")
    if email.split("@")[1] != tenant.domain:
        raise HTTPException(400, f"Only @{tenant.domain} addresses can join this workspace")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(409, "This email is already registered")

    user = User(
        tenant_id=actor.tenant_id,
        name=data.name,
        email=email,
        role=data.role,
        password_hash="",
    )
    db.add(user)
    return start_invite(db, background, actor, user, tenant)


@router.post("/{user_id}/revoke-invite", response_model=UserOut)
def revoke_invite(
    user_id: int,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_target(db, actor, user_id)
    if target.status != "invited":
        raise HTTPException(400, "User does not have an active invite")
    tokens.revoke_live(db, target)
    target.password_hash = ""
    target.status = "invite_revoked"
    out = to_out(target)
    db.commit()
    return out


@router.post("/{user_id}/invite-again", response_model=UserWithTempPasswordOut)
def invite_again(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_target(db, actor, user_id)
    if target.status != "invite_revoked":
        raise HTTPException(400, "Only revoked invites can be invited again")
    return start_invite(db, background, actor, target)


@router.post("/{user_id}/invite-link")
def resend_invite_link(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_manageable_target(db, actor, user_id)
    if target.status != "invited":
        raise HTTPException(400, "User has already activated their account")
    return send_user_link(db, background, actor, target, INVITE_LINK)


@router.post("/{user_id}/reset-password", response_model=UserWithTempPasswordOut)
def reset_password(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_manageable_target(db, actor, user_id)
    return start_invite(db, background, actor, target, include_link=False)
 

@router.post("/{user_id}/reset-link")
def send_reset_link(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_manageable_target(db, actor, user_id, {"pending": "User has not verified their email yet"})
    return send_user_link(db, background, actor, target, RESET_LINK)


@router.post("/{user_id}/disable", response_model=UserOut)
def disable_user(
    user_id: int,
    data: DisableIn,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_target(db, actor, user_id)
    target.status = "disabled"
    target.disabled_reason = data.reason
    tokens.revoke_live(db, target)
    out = to_out(target)
    db.commit()
    return out


@router.post("/{user_id}/enable", response_model=UserWithTempPasswordOut)
def enable_user(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_target(db, actor, user_id)
    if target.status != "disabled":
        raise HTTPException(400, "User is not disabled")
    target.disabled_reason = None
    return start_invite(db, background, actor, target, include_link=False)