import hashlib
import hmac
from datetime import datetime

from fastapi import HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from .config import settings
from .database import paginate
from .models import Click, Link, LinkShare, User, Workspace, WorkspaceMember
from .rls import apply_rls_context
from .routers.workspaces import get_accessible_workspace
from .schemas import LinkOut, PageOut
from .tokens import as_utc, utc_now


def extract_referrer(request: Request) -> str | None:
    """Extract and normalize the HTTP Referer header."""
    raw = (request.headers.get("referer") or "").strip()
    return raw[:2048] if raw else None


def client_ip(request: Request) -> str:
    """Extract client IP address from proxy headers or socket peer."""
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    client_host = request.client.host if request.client else ""
    return forwarded or real_ip or client_host or "unknown"


def hash_client_ip(request: Request) -> str:
    """Return a salted HMAC-SHA256 hex digest of the client IP address."""
    return hmac.new(settings.secret_key.encode(), client_ip(request).encode(), hashlib.sha256).hexdigest()


def click_counts_by_link(db: Session, link_ids: list[int]) -> dict[int, int]:
    """Return total recorded click counts keyed by link_id."""
    if not link_ids:
        return {}
    rows = (
        db.query(Click.link_id, func.count(Click.id))
        .filter(Click.link_id.in_(link_ids))
        .group_by(Click.link_id)
        .all()
    )
    return dict(rows)


def build_link_out(
    link: Link,
    workspace_name: str,
    owner_name: str,
    owner_status: str,
    *,
    click_count: int = 0,
    expires_at: datetime | None = None,
    base: str | None = None,
    now: datetime | None = None,
) -> LinkOut:
    base_url = base or settings.short_base_url.rstrip("/")
    days_left = None
    if link.deleted_at is not None:
        current = now or utc_now()
        days_left = max(0, settings.trash_retention_days - (current - as_utc(link.deleted_at)).days)
    return LinkOut(
        id=link.id,
        workspace_id=link.workspace_id,
        workspace_name=workspace_name,
        code=link.code,
        name=link.name,
        short_url=f"{base_url}/{link.code}",
        destination_url=link.destination_url,
        title=link.title,
        rate_limit_per_link=link.rate_limit_per_link,
        rate_limit_per_ip_per_link=link.rate_limit_per_ip_per_link,
        owner_id=link.created_by,
        owner=owner_name,
        owner_status=owner_status,
        click_count=click_count,
        deleted_at=link.deleted_at,
        days_left=days_left,
        expires_at=expires_at,
        created_at=link.created_at,
        updated_at=link.updated_at or link.created_at,
    )


def owner_info(db: Session, user: User, owner_id: int) -> tuple[str, str]:
    if owner_id == user.id:
        return user.name, user.status
    row = db.query(User.name, User.status).filter(User.id == owner_id).first()
    return (row[0], row[1]) if row else ("", "active")


def serialize_link(db: Session, user: User, link: Link, workspace_name: str) -> LinkOut:
    """Serialize a single Link with owner details and click count."""
    owner_name, owner_status = owner_info(db, user, link.created_by)
    count = click_counts_by_link(db, [link.id]).get(link.id, 0)
    return build_link_out(link, workspace_name, owner_name, owner_status, click_count=count)


def paginate_link_rows(db: Session, query, page: int, page_size: int) -> PageOut[LinkOut]:
    """Paginate a (Link, workspace_name) query into a PageOut[LinkOut]."""
    rows, total, pages = paginate(query, page, page_size)
    items = serialize_links(
        db,
        [link for link, _ in rows],
        {link.workspace_id: ws_name for link, ws_name in rows},
    )
    return PageOut(items=items, total=total, page=page, page_size=page_size, pages=pages)


def serialize_links(
    db: Session,
    links: list[Link],
    ws_names: dict[int, str],
    expires_map: dict[int, datetime | None] | None = None,
) -> list[LinkOut]:
    if not links:
        return []
    user_ids = {l.created_by for l in links}
    owners = {
        uid: (name, status)
        for uid, name, status in db.query(User.id, User.name, User.status).filter(User.id.in_(user_ids)).all()
    }
    counts = click_counts_by_link(db, [l.id for l in links])
    now = utc_now()
    base = settings.short_base_url.rstrip("/")
    return [
        build_link_out(
            link,
            ws_names.get(link.workspace_id, ""),
            *owners.get(link.created_by, ("", "active")),
            click_count=counts.get(link.id, 0),
            expires_at=expires_map.get(link.id) if expires_map else None,
            base=base,
            now=now,
        )
        for link in links
    ]


def get_link_and_workspace(
    db: Session,
    user: User,
    link_id: int,
    *,
    allow_deleted: bool = False,
) -> tuple[Link, Workspace]:
    row = (
        db.query(Link, Workspace)
        .join(Workspace, Workspace.id == Link.workspace_id)
        .filter(Link.id == link_id, Workspace.tenant_id == user.tenant_id)
        .first()
    )
    if row is None:
        raise HTTPException(404, "Link not found")
    link, workspace = row
    if not allow_deleted and link.deleted_at is not None:
        raise HTTPException(404, "Link not found")
    if user.role in ("admin", "coordinator"):
        return link, workspace
    is_member = (
        db.query(WorkspaceMember.id)
        .filter(WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.user_id == user.id)
        .first()
        is not None
    )
    if is_member:
        return link, workspace
    if user.role == "viewer" and not allow_deleted:
        share = (
            db.query(LinkShare)
            .filter(LinkShare.link_id == link.id, LinkShare.user_id == user.id)
            .first()
        )
        if share and (share.expires_at is None or as_utc(share.expires_at) > utc_now()):
            return link, workspace
    raise HTTPException(404, "Link not found")


def get_link_for_write(
    db: Session,
    user: User,
    link_id: int,
    *,
    allow_deleted: bool = False,
) -> tuple[Link, Workspace]:
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot modify links")
    link, workspace = get_link_and_workspace(db, user, link_id, allow_deleted=allow_deleted)
    if user.role == "member" and link.created_by != user.id:
        raise HTTPException(403, "You can only modify your own links")
    apply_rls_context(db, user)
    return link, workspace


def scoped_links_query(db: Session, user: User, workspace_id: int | None):
    query = db.query(Link, Workspace.name).join(Workspace, Workspace.id == Link.workspace_id)
    if workspace_id is not None:
        ws = get_accessible_workspace(db, user, workspace_id)
        return query.filter(Link.workspace_id == ws.id)
    query = query.filter(Workspace.tenant_id == user.tenant_id)
    if user.role in ("member", "viewer"):
        query = query.join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id).filter(
            WorkspaceMember.user_id == user.id
        )
    return query
