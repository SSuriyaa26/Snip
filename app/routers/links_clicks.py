from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, paginate
from ..deps import get_active_user
from ..link_helpers import click_counts_by_link, get_link_and_workspace, scoped_links_query
from ..models import Click, Link, User
from ..schemas import ClickOut, ClickPageOut, LinkClickSummaryOut, PageOut

router = APIRouter()


@router.get("/clicks", response_model=PageOut[LinkClickSummaryOut])
def list_link_clicks(
    workspace_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    """Return per-link click counts for accessible active links on the current page."""
    query = (
        scoped_links_query(db, user, workspace_id)
        .filter(Link.deleted_at.is_(None))
        .with_entities(
            Link.id,
            Link.code,
            Link.title,
            Link.destination_url,
            Link.workspace_id,
        )
        .order_by(Link.id.desc())
    )
    rows, total, pages = paginate(query, page, page_size)
    counts = click_counts_by_link(db, [row.id for row in rows])
    base = settings.short_base_url.rstrip("/")
    items = [
        LinkClickSummaryOut(
            link_id=row.id,
            code=row.code,
            title=row.title,
            short_url=f"{base}/{row.code}",
            destination_url=row.destination_url,
            workspace_id=row.workspace_id,
            click_count=counts.get(row.id, 0),
        )
        for row in rows
    ]
    return PageOut(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.get("/{link_id}/clicks", response_model=ClickPageOut)
def get_link_clicks(
    link_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    """Return total click count and paginated click events for a link."""
    link, _ = get_link_and_workspace(db, user, link_id)
    query = db.query(Click).filter(Click.link_id == link.id).order_by(Click.timestamp.desc(), Click.id.desc())
    rows, total, pages = paginate(query, page, page_size)
    items = [
        ClickOut(
            id=row.id,
            link_id=row.link_id,
            timestamp=row.timestamp,
            referrer=row.referrer,
            ip_hash=row.ip_hash,
        )
        for row in rows
    ]
    return ClickPageOut(
        link_id=link.id,
        code=link.code,
        click_count=total,
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )
