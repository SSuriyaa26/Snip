"""Admin Email Log endpoints and DLQ retry actions."""

from datetime import timedelta
import json

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..database import get_db, paginate
from ..deps import get_active_user
from ..email_queue import retry_email_event
from ..email_worker import run_email_fallback
from ..models import EmailDelivery, User
from ..schemas import EmailDeliveryOut, EmailLogPageOut
from ..tokens import utc_now

router = APIRouter(prefix="/emails", tags=["emails"])


def require_admin(user: User = Depends(get_active_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Admins only")
    return user


def _to_out(row: EmailDelivery) -> EmailDeliveryOut:
    return EmailDeliveryOut(
        id=row.id,
        event_id=row.event_id,
        template=row.template,
        recipient_email=row.recipient_email,
        subject=row.subject,
        priority=row.priority,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        last_smtp_response=row.last_smtp_response,
        next_retry_at=row.next_retry_at,
        status=row.status,
        created_at=row.created_at,
        sent_at=row.sent_at,
    )


def _event_from_row(row: EmailDelivery) -> dict:
    if row.payload_json:
        try:
            data = json.loads(row.payload_json)
            if isinstance(data, dict) and data.get("event_id"):
                return data
        except ValueError:
            pass
    raise HTTPException(409, "This email does not have a replayable payload")


def _dispatch_retry(event: dict) -> None:
    if not retry_email_event(event):
        run_email_fallback(event)


@router.get("", response_model=EmailLogPageOut)
def list_emails(
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    base = db.query(EmailDelivery).filter(EmailDelivery.tenant_id == admin.tenant_id)
    since_24h = utc_now() - timedelta(hours=24)
    sent_24h = base.filter(EmailDelivery.status == "sent", EmailDelivery.sent_at >= since_24h).count()
    retrying_count = base.filter(EmailDelivery.status.in_(["retrying", "queued", "sending"])).count()
    failed_count = base.filter(EmailDelivery.status == "failed").count()

    query = base.filter(EmailDelivery.status == status) if status else base
    rows, total, pages = paginate(query.order_by(EmailDelivery.id.desc()), page, page_size)
    return EmailLogPageOut(
        items=[_to_out(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        sent_24h=sent_24h,
        retrying_count=retrying_count,
        failed_count=failed_count,
    )


@router.post("/{email_id}/retry", response_model=EmailDeliveryOut)
def retry_email(
    email_id: int,
    background: BackgroundTasks,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    row = db.get(EmailDelivery, email_id)
    if row is None or row.tenant_id != admin.tenant_id:
        raise HTTPException(404, "Email delivery not found")
    if row.status == "sent":
        raise HTTPException(409, "Email has already been delivered")
    if row.status not in ("failed", "retrying"):
        raise HTTPException(409, f"Email is currently {row.status}")

    event = _event_from_row(row)
    row.status = "queued"
    row.next_retry_at = None
    out = _to_out(row)
    db.commit()

    background.add_task(_dispatch_retry, event)
    return out


@router.post("/retry-failed")
def retry_all_failed_emails(
    background: BackgroundTasks,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(EmailDelivery)
        .filter(
            EmailDelivery.tenant_id == admin.tenant_id,
            EmailDelivery.status == "failed",
            EmailDelivery.payload_json.is_not(None),
        )
        .order_by(EmailDelivery.id.asc())
        .all()
    )
    events = []
    for row in rows:
        event = _event_from_row(row)
        row.status = "queued"
        row.next_retry_at = None
        events.append(event)
    db.commit()

    for event in events:
        background.add_task(_dispatch_retry, event)
    return {"retried": len(events)}
