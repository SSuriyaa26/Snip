from datetime import datetime, timedelta, timezone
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

router = APIRouter()

DEFAULT_SHARE_DAYS = 30


def _dispatch_share_event(event: dict) -> None:
    if not publish_share_event(event):
        run_share_event_fallback(event)


@router.get("/{link_id}/shares", response_model=list[LinkShareOut])
def list_link_shares(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, _ = get_link_and_workspace(db, user, link_id)
    now = datetime.now(timezone.utc)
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
        else datetime.now(timezone.utc) + timedelta(days=DEFAULT_SHARE_DAYS)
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
        "event_id": (idempotency_key.strip()[:64] if idempotency_key and idempotency_key.strip() else uuid.uuid4().hex),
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
