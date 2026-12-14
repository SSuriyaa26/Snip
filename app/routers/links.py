import secrets
import string

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_active_user
from ..models import Link, User, Workspace, WorkspaceMember
from ..schemas import LinkCreateIn, LinkOut
from .workspaces import get_accessible_workspace

router = APIRouter(prefix="/links", tags=["links"])
redirect_router = APIRouter(tags=["redirect"])

BASE62 = string.digits + string.ascii_lowercase + string.ascii_uppercase
AUTO_CODE_LENGTH = 7


def _generate_code(db: Session) -> str:
    while True:
        code = "".join(secrets.choice(BASE62) for _ in range(AUTO_CODE_LENGTH))
        if db.query(Link.id).filter(Link.code == code).first() is None:
            return code


def _to_link_out(link: Link) -> LinkOut:
    return LinkOut(
        id=link.id,
        workspace_id=link.workspace_id,
        code=link.code,
        name=link.name,
        short_url=f"{settings.base_url.rstrip('/')}/{link.code}",
        destination_url=link.destination_url,
        title=link.title,
        tags=link.tags,
        created_by=link.created_by,
        created_at=link.created_at,
    )


@router.post("", response_model=LinkOut, status_code=201)
def create_link(
    data: LinkCreateIn,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if user.role == "viewer":
        raise HTTPException(403, "Viewers cannot create links")

    workspace = get_accessible_workspace(db, user, data.workspace_id)

    if data.name is not None:
        if db.query(Link.id).filter(Link.code == data.name).first():
            raise HTTPException(409, "This link name is already taken")
        code = data.name
    else:
        code = _generate_code(db)

    link = Link(
        workspace_id=workspace.id,
        created_by=user.id,
        code=code,
        name=data.name,
        destination_url=data.destination_url,
        title=data.title.strip() if data.title else None,
        tags=data.tags,
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    return _to_link_out(link)


@router.get("", response_model=list[LinkOut])
def list_links(
    workspace_id: int | None = None,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    if workspace_id is not None:
        workspace = get_accessible_workspace(db, user, workspace_id)
        links = db.query(Link).filter(Link.workspace_id == workspace.id).order_by(Link.id.desc()).all()
        return [_to_link_out(link) for link in links]

    query = (
        db.query(Link)
        .join(Workspace, Workspace.id == Link.workspace_id)
        .filter(Workspace.tenant_id == user.tenant_id)
    )
    if user.role in ("member", "viewer"):
        query = query.join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id).filter(
            WorkspaceMember.user_id == user.id
        )
    return [_to_link_out(link) for link in query.order_by(Link.id.desc()).all()]


@redirect_router.get("/{code}")
def redirect_to_destination(code: str, db: Session = Depends(get_db)):
    link = db.query(Link).filter(Link.code == code).first()
    if link is None:
        raise HTTPException(404, "Link not found")
    return RedirectResponse(
        url=link.destination_url,
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
