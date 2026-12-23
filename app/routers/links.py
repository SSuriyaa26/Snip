import secrets
import string
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db, paginate
from ..deps import get_active_user
from ..link_cache import cache_link
from ..link_helpers import (
    TRASH_RETENTION_DAYS,
    as_utc,
    build_link_out,
    get_link_and_workspace,
    get_link_for_write,
    paginate_link_rows,
    scoped_links_query,
    serialize_link,
    serialize_links,
)
from ..models import Link, LinkShare, User, Workspace
from ..qr_storage import create_qr, get_qr
from ..schemas import LinkCreateIn, LinkOut, LinkUpdateIn, PageOut
from . import links_clicks, links_shares
from .workspaces import get_accessible_workspace

router = APIRouter(prefix="/links", tags=["links"], dependencies=[Depends(get_active_user)])

BASE62 = string.digits + string.ascii_lowercase + string.ascii_uppercase
AUTO_CODE_LENGTH = 7


@router.post("", response_model=LinkOut, status_code=201)
def create_link(
    data: LinkCreateIn,
    background: BackgroundTasks,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot create links")
    workspace = get_accessible_workspace(db, user, data.workspace_id)
    ws_id, ws_name = workspace.id, workspace.name
    owner_id, owner_name, owner_status = user.id, user.name, user.status
    now = datetime.now(timezone.utc)
    title = data.title.strip() if data.title else None

    candidates = (
        [data.name]
        if data.name is not None
        else ("".join(secrets.choice(BASE62) for _ in range(AUTO_CODE_LENGTH)) for _ in range(5))
    )
    link = None
    for code in candidates:
        link = Link(
            workspace_id=ws_id,
            created_by=owner_id,
            code=code,
            name=data.name,
            destination_url=data.destination_url,
            title=title,
            created_at=now,
            updated_at=now,
        )
        db.add(link)
        try:
            db.flush()
            break
        except IntegrityError:
            db.rollback()
            if data.name is not None:
                raise HTTPException(409, "This short link name is already taken")
    else:
        raise HTTPException(500, "Could not generate a unique short link code")

    out = build_link_out(link, ws_name, owner_name, owner_status)
    db.commit()
    cache_link(link_id=out.id, code=out.code, destination_url=out.destination_url, deleted=False)
    background.add_task(create_qr, out.code)
    return out


@router.get("", response_model=PageOut[LinkOut])
def list_links(
    workspace_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    query = (
        scoped_links_query(db, user, workspace_id)
        .filter(Link.deleted_at.is_(None))
        .order_by(Link.id.desc())
    )
    return paginate_link_rows(db, query, page, page_size)


@router.get("/trash", response_model=PageOut[LinkOut])
def list_trash(
    workspace_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot access trash")
    cutoff = datetime.now(timezone.utc) - timedelta(days=TRASH_RETENTION_DAYS)
    query = scoped_links_query(db, user, workspace_id).filter(
        Link.deleted_at.is_not(None),
        Link.deleted_at >= cutoff,
    )
    if user.role == "member":
        query = query.filter(Link.created_by == user.id)
    return paginate_link_rows(db, query.order_by(Link.deleted_at.desc()), page, page_size)


@router.get("/shared", response_model=PageOut[LinkOut])
def list_shared_links(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    query = (
        db.query(Link, Workspace.name, LinkShare.expires_at)
        .join(LinkShare, LinkShare.link_id == Link.id)
        .join(Workspace, Workspace.id == Link.workspace_id)
        .filter(
            LinkShare.user_id == user.id,
            or_(LinkShare.expires_at.is_(None), LinkShare.expires_at > now),
            Link.deleted_at.is_(None),
            Workspace.tenant_id == user.tenant_id,
        )
        .order_by(Link.id.desc())
    )
    rows, total, pages = paginate(query, page, page_size)
    links = [link for link, _, _ in rows]
    ws_names = {link.workspace_id: ws_name for link, ws_name, _ in rows}
    expires_map = {link.id: exp for link, _, exp in rows}
    items = serialize_links(db, links, ws_names, expires_map)
    return PageOut(items=items, total=total, page=page, page_size=page_size, pages=pages)


router.include_router(links_clicks.router)


@router.get("/{link_id}", response_model=LinkOut)
def get_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, workspace = get_link_and_workspace(db, user, link_id)
    return serialize_link(db, user, link, workspace.name)


@router.patch("/{link_id}", response_model=LinkOut)
def update_link(
    link_id: int,
    data: LinkUpdateIn,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link, workspace = get_link_for_write(db, user, link_id)
    if data.destination_url is not None:
        link.destination_url = data.destination_url
    if data.title is not None:
        link.title = data.title.strip() or None
    link.updated_at = datetime.now(timezone.utc)
    out = serialize_link(db, user, link, workspace.name)
    db.commit()
    cache_link(link_id=out.id, code=out.code, destination_url=out.destination_url, deleted=False)
    return out


@router.delete("/{link_id}", status_code=204)
def delete_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, _ = get_link_for_write(db, user, link_id)
    link_id_val, code, dest = link.id, link.code, link.destination_url
    link.deleted_at = datetime.now(timezone.utc)
    db.commit()
    cache_link(link_id=link_id_val, code=code, destination_url=dest, deleted=True)


@router.post("/{link_id}/restore", response_model=LinkOut)
def restore_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, workspace = get_link_for_write(db, user, link_id, allow_deleted=True)
    if link.deleted_at is None:
        raise HTTPException(400, "Link is not in trash")
    if as_utc(link.deleted_at) < datetime.now(timezone.utc) - timedelta(days=TRASH_RETENTION_DAYS):
        raise HTTPException(410, "Link retention period has expired")
    link.deleted_at = None
    link.updated_at = datetime.now(timezone.utc)
    out = serialize_link(db, user, link, workspace.name)
    db.commit()
    cache_link(link_id=out.id, code=out.code, destination_url=out.destination_url, deleted=False)
    return out


@router.get("/{link_id}/qr.png")
def get_qr_png(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, _ = get_link_and_workspace(db, user, link_id)
    return Response(content=get_qr(link.code), media_type="image/png")


router.include_router(links_shares.router)
