from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import tokens
from ..auth_helpers import to_out
from ..config import settings
from ..database import get_db
from ..deps import get_active_user, require_admin_or_coordinator
from ..email import send_invite_link_email, send_reset_link_email, send_temp_password_email
from ..models import Tenant, User
from ..schemas import DisableIn, Role, UserCreateIn, UserOut, UserPageOut, UserWithTempPasswordOut
from ..security import generate_temp_password, hash_password

router = APIRouter(prefix="/users", tags=["users"])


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


def _start_invite(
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
    db.commit()
    db.refresh(target)
    invite_url = None
    if include_link:
        raw = tokens.create_link(db, target, "invite_link", minutes=tokens.INVITE_LINK_MINUTES)
        db.commit()
        invite_url = f"{settings.base_url.rstrip('/')}/auth/invite/accept?token={raw}"
    background.add_task(
        send_temp_password_email, target.email, target.name, actor.name, tenant.name, temp, invite_url
    )
    return UserWithTempPasswordOut(user=to_out(target), temporary_password=temp)


def _send_user_link(
    db: Session,
    background: BackgroundTasks,
    actor: User,
    user_id: int,
    token_type: str,
    minutes: int,
    path: str,
    label: str,
    sender,
    *,
    require_status: str | None = None,
    disallow_status: str | None = None,
    disallow_message: str = "",
    revoked_only_limit: bool = False,
) -> dict[str, str]:
    target = get_target(db, actor, user_id)
    if target.status == "disabled":
        raise HTTPException(400, "Enable this user first")
    if target.status == "invite_revoked":
        raise HTTPException(400, "Invite was revoked. Invite this user again first")
    if require_status and target.status != require_status:
        raise HTTPException(400, disallow_message)
    if disallow_status and target.status == disallow_status:
        raise HTTPException(400, disallow_message)
    if tokens.count_recent(db, target, token_type, 24 * 60, revoked_only=revoked_only_limit) >= tokens.MAX_LINKS_PER_DAY:
        raise HTTPException(429, f"Too many {label.lower()}s sent to this user today. Try again tomorrow.")
    tenant = db.get(Tenant, actor.tenant_id)
    raw = tokens.create_link(db, target, token_type, minutes=minutes)
    db.commit()
    url = f"{settings.base_url.rstrip('/')}{path}?token={raw}"
    background.add_task(sender, target.email, target.name, actor.name, tenant.name, url)
    return {"message": f"{label} sent to {target.email}."}


@router.get("", response_model=UserPageOut)
def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    role: Role | None = None,
    actor: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if actor.role not in ("admin", "coordinator") and (actor.role != "member" or role != "viewer"):
        raise HTTPException(403, "Admins and coordinators only")
    query = db.query(User).filter(User.tenant_id == actor.tenant_id)
    if role is not None:
        query = query.filter(User.role == role)
    total = query.count()
    users = query.order_by(User.id).offset((page - 1) * page_size).limit(page_size).all()
    return UserPageOut(
        items=[to_out(u) for u in users],
        total=total,
        page=page,
        page_size=page_size,
        pages=(total + page_size - 1) // page_size,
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
    return _start_invite(db, background, actor, user, tenant)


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
    db.commit()
    return to_out(target)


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
    return _start_invite(db, background, actor, target)


@router.post("/{user_id}/invite-link")
def resend_invite_link(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    return _send_user_link(
        db,
        background,
        actor,
        user_id,
        "invite_link",
        tokens.INVITE_LINK_MINUTES,
        "/auth/invite/accept",
        "Invite link",
        send_invite_link_email,
        require_status="invited",
        disallow_message="User has already activated their account",
        revoked_only_limit=True,
    )


@router.post("/{user_id}/reset-password", response_model=UserWithTempPasswordOut)
def reset_password(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    target = get_target(db, actor, user_id)
    if target.status == "disabled":
        raise HTTPException(400, "Enable this user first")
    if target.status == "invite_revoked":
        raise HTTPException(400, "Invite was revoked. Invite this user again first")
    return _start_invite(db, background, actor, target, include_link=False)


@router.post("/{user_id}/reset-link")
def send_reset_link(
    user_id: int,
    background: BackgroundTasks,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    return _send_user_link(
        db,
        background,
        actor,
        user_id,
        "reset_link",
        30,
        "/auth/reset-password/link",
        "Password reset link",
        send_reset_link_email,
        disallow_status="pending",
        disallow_message="User has not verified their email yet",
    )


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
    db.commit()
    return to_out(target)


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
    return _start_invite(db, background, actor, target, include_link=False)