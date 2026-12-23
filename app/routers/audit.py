from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..database import get_db, paginate
from ..deps import get_active_user
from ..models import AuditLog, User
from ..schemas import AuditLogOut, PageOut

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("", response_model=PageOut[AuditLogOut])
def list_audit_logs(
    link_id: int | None = None,
    action: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(AuditLog).filter(AuditLog.tenant_id == user.tenant_id)
    if user.role == "viewer":
        query = query.filter(AuditLog.target_user_id == user.id)
    elif user.role == "member":
        query = query.filter(or_(AuditLog.actor_id == user.id, AuditLog.target_user_id == user.id))
    if link_id is not None:
        query = query.filter(AuditLog.link_id == link_id)
    if action is not None:
        query = query.filter(AuditLog.action == action)

    rows, total, pages = paginate(query.order_by(AuditLog.id.desc()), page, page_size)
    return PageOut(
        items=[
            AuditLogOut(
                id=row.id,
                actor_id=row.actor_id,
                target_user_id=row.target_user_id,
                link_id=row.link_id,
                event_id=row.event_id,
                action=row.action,
                details=row.details,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )
