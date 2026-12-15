import secrets
import string
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_active_user
from ..models import Link, LinkShare, User, Workspace
from ..qr_storage import create_qr, get_qr
from ..schemas import LinkCreateIn, LinkOut, LinkShareIn, LinkShareOut, LinkUpdateIn
from .workspaces import accessible_workspace_query, get_accessible_workspace

router = APIRouter(prefix="/links", tags=["links"])
redirect_router = APIRouter(tags=["redirect"])

BASE62 = string.digits + string.ascii_lowercase + string.ascii_uppercase
AUTO_CODE_LENGTH = 7
TRASH_RETENTION_DAYS = 30
DEFAULT_SHARE_DAYS = 30


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _serialize_links(
    db: Session,
    links: list[Link],
    expires_map: dict[int, datetime | None] | None = None,
) -> list[LinkOut]:
    if not links:
        return []
    user_ids = {l.created_by for l in links}
    ws_ids = {l.workspace_id for l in links}
    owners = {
        uid: (name, status)
        for uid, name, status in db.query(User.id, User.name, User.status).filter(User.id.in_(user_ids)).all()
    }
    ws_names = dict(db.query(Workspace.id, Workspace.name).filter(Workspace.id.in_(ws_ids)).all())
    now = datetime.now(timezone.utc)
    base = settings.short_base_url.rstrip("/")
    out = []
    for link in links:
        days_left = None
        if link.deleted_at is not None:
            days_left = max(0, TRASH_RETENTION_DAYS - (now - _as_utc(link.deleted_at)).days)
        owner_name, owner_status = owners.get(link.created_by, ("", "active"))
        out.append(
            LinkOut(
                id=link.id,
                workspace_id=link.workspace_id,
                workspace_name=ws_names.get(link.workspace_id, ""),
                code=link.code,
                name=link.name,
                short_url=f"{base}/{link.code}",
                destination_url=link.destination_url,
                title=link.title,
                owner_id=link.created_by,
                owner=owner_name,
                owner_status=owner_status,
                deleted_at=link.deleted_at,
                days_left=days_left,
                expires_at=expires_map.get(link.id) if expires_map else None,
                created_at=link.created_at,
                updated_at=link.updated_at or link.created_at,
            )
        )
    return out


def _get_link_for_read(db: Session, user: User, link_id: int, *, allow_deleted: bool = False) -> Link:
    link = db.get(Link, link_id)
    if link is None or (not allow_deleted and link.deleted_at is not None):
        raise HTTPException(404, "Link not found")
    workspace = db.get(Workspace, link.workspace_id)
    if workspace is None or workspace.tenant_id != user.tenant_id:
        raise HTTPException(404, "Link not found")
    if accessible_workspace_query(db, user).filter(Workspace.id == workspace.id).first() is not None:
        return link
    if user.role == "viewer" and not allow_deleted:
        share = (
            db.query(LinkShare)
            .filter(LinkShare.link_id == link.id, LinkShare.user_id == user.id)
            .first()
        )
        if share and (share.expires_at is None or _as_utc(share.expires_at) > datetime.now(timezone.utc)):
            return link
    raise HTTPException(404, "Link not found")


def _get_link_for_write(db: Session, user: User, link_id: int, *, allow_deleted: bool = False) -> Link:
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot modify links")
    link = _get_link_for_read(db, user, link_id, allow_deleted=allow_deleted)
    if user.role == "member" and link.created_by != user.id:
        raise HTTPException(403, "You can only modify your own links")
    return link


@router.post("", response_model=LinkOut, status_code=201)
def create_link(data: LinkCreateIn, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot create links")
    workspace = get_accessible_workspace(db, user, data.workspace_id)

    if data.name is not None:
        if db.query(Link.id).filter(Link.code == data.name).first():
            raise HTTPException(409, "This short link name is already taken")
        code = data.name
    else:
        while True:
            code = "".join(secrets.choice(BASE62) for _ in range(AUTO_CODE_LENGTH))
            if db.query(Link.id).filter(Link.code == code).first() is None:
                break

    now = datetime.now(timezone.utc)
    link = Link(
        workspace_id=workspace.id,
        created_by=user.id,
        code=code,
        name=data.name,
        destination_url=data.destination_url,
        title=data.title.strip() if data.title else None,
        created_at=now,
        updated_at=now,
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    create_qr(link.code)
    return _serialize_links(db, [link])[0]


@router.get("", response_model=list[LinkOut])
def list_links(
    workspace_id: int | None = None,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(Link).filter(Link.deleted_at.is_(None))
    if workspace_id is not None:
        ws = get_accessible_workspace(db, user, workspace_id)
        query = query.filter(Link.workspace_id == ws.id)
    else:
        ws_ids = accessible_workspace_query(db, user).with_entities(Workspace.id)
        query = query.filter(Link.workspace_id.in_(ws_ids))
    return _serialize_links(db, query.order_by(Link.id.desc()).all())


@router.get("/trash", response_model=list[LinkOut])
def list_trash(
    workspace_id: int | None = None,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot access trash")
    cutoff = datetime.now(timezone.utc) - timedelta(days=TRASH_RETENTION_DAYS)
    query = db.query(Link).filter(Link.deleted_at.is_not(None), Link.deleted_at >= cutoff)
    if user.role == "member":
        query = query.filter(Link.created_by == user.id)
    if workspace_id is not None:
        ws = get_accessible_workspace(db, user, workspace_id)
        query = query.filter(Link.workspace_id == ws.id)
    else:
        ws_ids = accessible_workspace_query(db, user).with_entities(Workspace.id)
        query = query.filter(Link.workspace_id.in_(ws_ids))
    return _serialize_links(db, query.order_by(Link.deleted_at.desc()).all())


@router.get("/shared", response_model=list[LinkOut])
def list_shared_links(user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    rows = (
        db.query(Link, LinkShare.expires_at)
        .join(LinkShare, LinkShare.link_id == Link.id)
        .join(Workspace, Workspace.id == Link.workspace_id)
        .filter(
            LinkShare.user_id == user.id,
            or_(LinkShare.expires_at.is_(None), LinkShare.expires_at > now),
            Link.deleted_at.is_(None),
            Workspace.tenant_id == user.tenant_id,
        )
        .order_by(Link.id.desc())
        .all()
    )
    return _serialize_links(db, [r[0] for r in rows], {r[0].id: r[1] for r in rows})


@router.get("/{link_id}", response_model=LinkOut)
def get_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    return _serialize_links(db, [_get_link_for_read(db, user, link_id)])[0]


@router.patch("/{link_id}", response_model=LinkOut)
def update_link(
    link_id: int,
    data: LinkUpdateIn,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link = _get_link_for_write(db, user, link_id)
    if data.destination_url is not None:
        link.destination_url = data.destination_url
    if data.title is not None:
        link.title = data.title.strip() or None
    link.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(link)
    return _serialize_links(db, [link])[0]


@router.delete("/{link_id}", status_code=204)
def delete_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link = _get_link_for_write(db, user, link_id)
    link.deleted_at = datetime.now(timezone.utc)
    db.commit()


@router.post("/{link_id}/restore", response_model=LinkOut)
def restore_link(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link = _get_link_for_write(db, user, link_id, allow_deleted=True)
    if link.deleted_at is None:
        raise HTTPException(400, "Link is not in trash")
    if _as_utc(link.deleted_at) < datetime.now(timezone.utc) - timedelta(days=TRASH_RETENTION_DAYS):
        raise HTTPException(410, "Link retention period has expired")
    link.deleted_at = None
    link.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(link)
    return _serialize_links(db, [link])[0]


@router.get("/{link_id}/shares", response_model=list[LinkShareOut])
def list_link_shares(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link = _get_link_for_read(db, user, link_id)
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
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link = _get_link_for_write(db, user, link_id)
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
    db.commit()
    return {"message": "Link shared."}


@router.delete("/{link_id}/shares/{target_user_id}", status_code=204)
def remove_link_share(
    link_id: int,
    target_user_id: int,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    link = _get_link_for_write(db, user, link_id)
    share = (
        db.query(LinkShare)
        .filter(LinkShare.link_id == link.id, LinkShare.user_id == target_user_id)
        .first()
    )
    if share is not None:
        db.delete(share)
        db.commit()


@router.get("/{link_id}/qr.png")
def get_qr_png(link_id: int, user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    link = _get_link_for_read(db, user, link_id)
    return Response(content=get_qr(link.code), media_type="image/png")


@redirect_router.get("/{code}")
def redirect_to_destination(code: str, db: Session = Depends(get_db)):
    link = db.query(Link).filter(Link.code == code).first()
    if link is None:
        raise HTTPException(404, "Link not found")
    if link.deleted_at is not None:
        raise HTTPException(410, "This link has been deleted")
    return RedirectResponse(
        url=link.destination_url,
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
