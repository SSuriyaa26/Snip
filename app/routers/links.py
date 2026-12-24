import hashlib
import json
import secrets
import string
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Response
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db, paginate
from ..deps import get_active_user
from ..link_cache import cache_link, cache_link_out
from ..link_helpers import (
    build_link_out,
    get_link_and_workspace,
    get_link_for_write,
    paginate_link_rows,
    scoped_links_query,
    serialize_link,
    serialize_links,
)
from ..models import IdempotencyRecord, Link, LinkShare, User, Workspace
from ..qr_storage import create_qr, get_qr
from ..schemas import LinkCreateIn, LinkOut, LinkUpdateIn, PageOut
from ..tokens import as_utc, utc_now
from ..trash_queue import publish_trash_delay
from . import links_clicks, links_shares
from .workspaces import get_accessible_workspace

router = APIRouter(prefix="/links", tags=["links"], dependencies=[Depends(get_active_user)])

BASE62 = string.digits + string.ascii_lowercase + string.ascii_uppercase
AUTO_CODE_LENGTH = 7
IDEMPOTENCY_TTL_HOURS = 24
LINK_CREATE_SCOPE = "POST /links"


def _link_request_hash(
    workspace_id: int,
    destination_url: str,
    name: str | None,
    title: str | None,
    rate_limit_per_link: int | None = None,
    rate_limit_per_ip_per_link: int | None = None,
) -> str:
    payload = json.dumps(
        {
            "workspace_id": workspace_id,
            "destination_url": destination_url,
            "name": name,
            "title": title,
            "rate_limit_per_link": rate_limit_per_link,
            "rate_limit_per_ip_per_link": rate_limit_per_ip_per_link,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_idempotent_link(
    db: Session,
    user: User,
    ws_name: str,
    key: str,
    req_hash: str,
    now: datetime,
    *,
    delete_expired: bool = False,
) -> LinkOut | None:
    rec = (
        db.query(IdempotencyRecord)
        .filter(
            IdempotencyRecord.user_id == user.id,
            IdempotencyRecord.scope == LINK_CREATE_SCOPE,
            IdempotencyRecord.key == key,
        )
        .first()
    )
    if rec is None:
        return None
    if as_utc(rec.expires_at) > now:
        if rec.request_hash != req_hash:
            raise HTTPException(422, "Idempotency-Key was already used with a different payload")
        existing_link = db.get(Link, rec.link_id)
        if existing_link is not None:
            return serialize_link(db, user, existing_link, ws_name)
    if delete_expired:
        db.delete(rec)
        db.flush()
    return None


@router.post("", response_model=LinkOut, status_code=201)
def create_link(
    data: LinkCreateIn,
    background: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot create links")
    workspace = get_accessible_workspace(db, user, data.workspace_id)
    ws_id, ws_name = workspace.id, workspace.name
    owner_id, owner_name, owner_status = user.id, user.name, user.status
    now = utc_now()
    title = data.title.strip() if data.title else None
    clean_key = idempotency_key.strip()[:128] if idempotency_key and idempotency_key.strip() else None
    req_hash = (
        _link_request_hash(
            ws_id,
            data.destination_url,
            data.name,
            title,
            data.rate_limit_per_link,
            data.rate_limit_per_ip_per_link,
        )
        if clean_key
        else None
    )

    if clean_key and req_hash is not None:
        replay = _resolve_idempotent_link(db, user, ws_name, clean_key, req_hash, now, delete_expired=True)
        if replay is not None:
            return replay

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
            rate_limit_per_link=data.rate_limit_per_link,
            rate_limit_per_ip_per_link=data.rate_limit_per_ip_per_link,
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

    if clean_key and req_hash is not None:
        db.add(
            IdempotencyRecord(
                user_id=owner_id,
                scope=LINK_CREATE_SCOPE,
                key=clean_key,
                request_hash=req_hash,
                link_id=link.id,
                expires_at=now + timedelta(hours=IDEMPOTENCY_TTL_HOURS),
            )
        )
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            replay = _resolve_idempotent_link(db, user, ws_name, clean_key, req_hash, now)
            if replay is not None:
                return replay
            raise

    out = build_link_out(link, ws_name, owner_name, owner_status)
    db.commit()
    cache_link_out(out)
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
    cutoff = utc_now() - timedelta(days=settings.trash_retention_days)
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
    now = utc_now()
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
    if "rate_limit_per_link" in data.model_fields_set:
        link.rate_limit_per_link = data.rate_limit_per_link
    if "rate_limit_per_ip_per_link" in data.model_fields_set:
        link.rate_limit_per_ip_per_link = data.rate_limit_per_ip_per_link
    link.updated_at = utc_now()
    out = serialize_link(db, user, link, workspace.name)
    db.commit()
    cache_link_out(out)
    return out


@router.delete("/{link_id}", status_code=204)
def delete_link(
    link_id: int,
    background: BackgroundTasks,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link, _ = get_link_for_write(db, user, link_id)
    link_id_val, code, dest = link.id, link.code, link.destination_url
    rl_link, rl_ip_link = link.rate_limit_per_link, link.rate_limit_per_ip_per_link
    now = utc_now()
    link.deleted_at = now
    next_delete_version = (link.delete_version or 0) + 1
    link.delete_version = next_delete_version
    db.commit()
    cache_link(
        link_id=link_id_val,
        code=code,
        destination_url=dest,
        deleted=True,
        rate_limit_per_link=rl_link,
        rate_limit_per_ip_per_link=rl_ip_link,
    )
    background.add_task(publish_trash_delay, link_id_val, now, next_delete_version)


@router.post("/{link_id}/restore", response_model=LinkOut)
def restore_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, workspace = get_link_for_write(db, user, link_id, allow_deleted=True)
    if link.deleted_at is None:
        raise HTTPException(400, "Link is not in trash")
    if as_utc(link.deleted_at) < utc_now() - timedelta(days=settings.trash_retention_days):
        raise HTTPException(410, "Link retention period has expired")
    link.deleted_at = None
    link.updated_at = utc_now()
    out = serialize_link(db, user, link, workspace.name)
    db.commit()
    cache_link_out(out)
    return out


@router.get("/{link_id}/qr.png")
def get_qr_png(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link, _ = get_link_and_workspace(db, user, link_id)
    return Response(content=get_qr(link.code), media_type="image/png")


router.include_router(links_shares.router)
