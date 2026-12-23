from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..database import get_db, paginate
from ..deps import get_active_user
from ..models import Notification, User
from ..schemas import NotificationOut, NotificationPageOut
from ..tokens import utc_now

router = APIRouter(prefix="/notifications", tags=["notifications"])


def _to_out(row: Notification) -> NotificationOut:
    return NotificationOut(
        id=row.id,
        type=row.type,
        link_id=row.link_id,
        title=row.title,
        message=row.message,
        read_at=row.read_at,
        created_at=row.created_at,
    )


@router.get("", response_model=NotificationPageOut)
def list_notifications(
    unread_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    base_query = db.query(Notification).filter(
        Notification.tenant_id == user.tenant_id,
        Notification.user_id == user.id,
    )
    unread_count = base_query.filter(Notification.read_at.is_(None)).count()
    query = base_query.filter(Notification.read_at.is_(None)) if unread_only else base_query
    rows, total, pages = paginate(query.order_by(Notification.id.desc()), page, page_size)
    return NotificationPageOut(
        items=[_to_out(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        unread_count=unread_count,
    )


@router.post("/{notification_id}/read", response_model=NotificationOut)
def mark_notification_read(
    notification_id: int,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    row = db.get(Notification, notification_id)
    if row is None or row.tenant_id != user.tenant_id or row.user_id != user.id:
        raise HTTPException(404, "Notification not found")
    if row.read_at is None:
        row.read_at = utc_now()
        db.commit()
        db.refresh(row)
    return _to_out(row)


@router.post("/read-all")
def mark_all_notifications_read(
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    updated = (
        db.query(Notification)
        .filter(
            Notification.tenant_id == user.tenant_id,
            Notification.user_id == user.id,
            Notification.read_at.is_(None),
        )
        .update({"read_at": utc_now()}, synchronize_session=False)
    )
    db.commit()
    return {"updated": updated}
