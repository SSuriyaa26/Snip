from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..auth_helpers import to_out
from ..database import get_db
from ..deps import get_active_user, require_admin_or_coordinator
from ..models import Link, User, Workspace, WorkspaceMember
from ..schemas import WorkspaceCreateIn, WorkspaceDetailOut, WorkspaceMembersIn, WorkspaceOut

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


def _get_workspace(db: Session, tenant_id: int, workspace_id: int) -> Workspace:
    workspace = db.get(Workspace, workspace_id)
    if workspace is None or workspace.tenant_id != tenant_id:
        raise HTTPException(404, "Workspace not found")
    return workspace


def get_accessible_workspace(db: Session, user: User, workspace_id: int) -> Workspace:
    workspace = _get_workspace(db, user.tenant_id, workspace_id)
    if user.role in ("member", "viewer"):
        is_member = (
            db.query(WorkspaceMember.id)
            .filter(WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.user_id == user.id)
            .first()
        )
        if is_member is None:
            raise HTTPException(404, "Workspace not found")
    return workspace


def _validate_active_company_users(db: Session, tenant_id: int, user_ids: list[int]) -> list[int]:
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        return []
    valid_users = (
        db.query(User.id)
        .filter(
            User.id.in_(unique_ids),
            User.tenant_id == tenant_id,
            User.status == "active",
        )
        .all()
    )
    if len(valid_users) != len(unique_ids):
        raise HTTPException(400, "Only active users of the same company can be added")
    return unique_ids


def _add_members(db: Session, workspace_id: int, user_ids: list[int]) -> None:
    if not user_ids:
        return
    existing = {
        row[0]
        for row in db.query(WorkspaceMember.user_id)
        .filter(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id.in_(user_ids))
        .all()
    }
    for uid in user_ids:
        if uid not in existing:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=uid))


def _link_counts(db: Session, workspace_ids: list[int]) -> dict[int, int]:
    if not workspace_ids:
        return {}
    rows = (
        db.query(Link.workspace_id, func.count(Link.id))
        .filter(Link.workspace_id.in_(workspace_ids))
        .group_by(Link.workspace_id)
        .all()
    )
    return dict(rows)


def _workspace_members(db: Session, workspace_id: int) -> list[User]:
    return (
        db.query(User)
        .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
        .filter(WorkspaceMember.workspace_id == workspace_id)
        .order_by(User.id)
        .all()
    )


def _to_workspace_out(workspace: Workspace, link_count: int, role: str) -> WorkspaceOut:
    return WorkspaceOut(
        id=workspace.id,
        name=workspace.name,
        description=workspace.description,
        link_count=link_count,
        role=role,
    )


def _to_workspace_detail(db: Session, workspace: Workspace, role: str) -> WorkspaceDetailOut:
    count = _link_counts(db, [workspace.id]).get(workspace.id, 0)
    members = [to_out(u) for u in _workspace_members(db, workspace.id)]
    return WorkspaceDetailOut(
        **_to_workspace_out(workspace, count, role).model_dump(),
        members=members,
    )


@router.get("", response_model=list[WorkspaceOut])
def list_workspaces(user: User = Depends(get_active_user), db: Session = Depends(get_db)):
    query = db.query(Workspace).filter(Workspace.tenant_id == user.tenant_id)
    if user.role in ("member", "viewer"):
        query = query.join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id).filter(
            WorkspaceMember.user_id == user.id
        )
    workspaces = query.order_by(Workspace.id).all()
    counts = _link_counts(db, [w.id for w in workspaces])
    return [_to_workspace_out(w, counts.get(w.id, 0), user.role) for w in workspaces]


@router.get("/{workspace_id}", response_model=WorkspaceDetailOut)
def get_workspace(
    workspace_id: int,
    user: User = Depends(get_active_user),
    db: Session = Depends(get_db),
):
    workspace = get_accessible_workspace(db, user, workspace_id)
    return _to_workspace_detail(db, workspace, user.role)


@router.post("", response_model=WorkspaceDetailOut, status_code=201)
def create_workspace(
    data: WorkspaceCreateIn,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    member_ids = _validate_active_company_users(db, actor.tenant_id, data.member_ids)
    workspace = Workspace(
        tenant_id=actor.tenant_id,
        name=data.name,
        description=data.description,
        created_by=actor.id,
    )
    db.add(workspace)
    db.flush()
    _add_members(db, workspace.id, member_ids)
    db.commit()
    return _to_workspace_detail(db, workspace, actor.role)


@router.post("/{workspace_id}/members", response_model=WorkspaceDetailOut)
def add_workspace_members(
    workspace_id: int,
    data: WorkspaceMembersIn,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    workspace = _get_workspace(db, actor.tenant_id, workspace_id)
    member_ids = _validate_active_company_users(db, actor.tenant_id, data.user_ids)
    _add_members(db, workspace.id, member_ids)
    db.commit()
    return _to_workspace_detail(db, workspace, actor.role)


@router.delete("/{workspace_id}/members/{user_id}", response_model=WorkspaceDetailOut)
def remove_workspace_member(
    workspace_id: int,
    user_id: int,
    actor: User = Depends(require_admin_or_coordinator),
    db: Session = Depends(get_db),
):
    workspace = _get_workspace(db, actor.tenant_id, workspace_id)
    membership = (
        db.query(WorkspaceMember)
        .filter(WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.user_id == user_id)
        .first()
    )
    if membership is None:
        raise HTTPException(404, "User is not a member of this workspace")
    db.delete(membership)
    db.commit()
    return _to_workspace_detail(db, workspace, actor.role)
