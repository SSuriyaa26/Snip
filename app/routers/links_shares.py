from datetime import timedelta
import hashlib
import json
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_active_user
from ..link_helpers import get_link_and_workspace, get_link_for_write
from ..models import LinkShare, User
from ..schemas import LinkShareIn, LinkShareOut
from ..share_queue import publish_share_event
from ..share_worker import run_share_event_fallback
from ..tokens import utc_now

router = APIRouter()

DEFAULT_SHARE_DAYS = 30


def _share_event_id(
    *,
    tenant_id: int,
    actor_id: int,
    link_id: int,
    target_user_id: int,
    idempotency_key: str | None,
) -> str:
    """Build a collision-free 64-char event_id scoped to tenant, actor, link, target, and key."""
    clean_key = idempotency_key.strip() if idempotency_key else ""
    if not clean_key:
        return uuid.uuid4().hex
    raw = json.dumps(
        ["link_shared", tenant_id, actor_id, link_id, target_user_id, clean_key],
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dispatch_share_event(event: dict) -> None:
    if not publish_share_event(event):
        run_share_event_fallback(event)


@router.get("/{link_id}/shares", response_model=list[LinkShareOut])
def list_link_shares(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, _ = get_link_and_workspace(db, user, link_id)
    now = utc_now()
    rows = (
        db.query(LinkShare, User)
        .join(User, User.id == LinkShare.user_id)
        .filter(
            LinkShare.link_id == link.id,
            or_(LinkShare.expires_at.is_(None), LinkShare.expires_at > now),
        )
        .order_by(LinkShare.id)
        .all()
    )
    return [
        LinkShareOut(user_id=target.id, name=target.name, email=target.email, expires_at=share.expires_at)
        for share, target in rows
    ]


@router.post("/{link_id}/shares")
def share_link(
    link_id: int,
    data: LinkShareIn,
    background: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link, _ = get_link_for_write(db, user, link_id)
    target = db.get(User, data.user_id)
    if target is None or target.tenant_id != user.tenant_id:
        raise HTTPException(404, "User not found")
    if target.status != "active":
        raise HTTPException(422, "Only active users can receive shared links")
    if target.role != "viewer":
        raise HTTPException(422, "Links can only be shared with viewers")

    expires_at = (
        data.expires_at
        if "expires_at" in data.model_fields_set
        else utc_now() + timedelta(days=DEFAULT_SHARE_DAYS)
    )
    existing = (
        db.query(LinkShare)
        .filter(LinkShare.link_id == link.id, LinkShare.user_id == target.id)
        .first()
    )
    if existing is None:
        db.add(LinkShare(link_id=link.id, user_id=target.id, expires_at=expires_at))
    else:
        existing.expires_at = expires_at

    event = {
        "event_id": _share_event_id(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            link_id=link.id,
            target_user_id=target.id,
            idempotency_key=idempotency_key,
        ),
        "type": "link_shared",
        "tenant_id": user.tenant_id,
        "actor_id": user.id,
        "actor_name": user.name,
        "target_user_id": target.id,
        "target_email": target.email,
        "target_name": target.name,
        "link_id": link.id,
        "link_code": link.code,
        "link_title": link.title,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }
    db.commit()
    background.add_task(_dispatch_share_event, event)
    return {"message": "Link shared."}


@router.delete("/{link_id}/shares/{target_user_id}", status_code=204)
def remove_link_share(
    link_id: int,
    target_user_id: int,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link, _ = get_link_for_write(db, user, link_id)
    share = (
        db.query(LinkShare)
        .filter(LinkShare.link_id == link.id, LinkShare.user_id == target_user_id)
        .first()
    )
    if share is not None:
        db.delete(share)
        db.commit()
