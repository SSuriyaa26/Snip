"""Idempotent seed script to prepare local QA/testing data for Snip.

Usage:
    python -m app.seed
    python -m app.seed --with-qr

Environment overrides:
    SEED_PASSWORD  Password for seeded active/disabled accounts (default: SnipTest!2026)

Note on two-step verification (2FA/TOTP):
    The current User model and auth routers do not have a persistent 2FA/TOTP toggle
    column yet; password sign-in and email OTP sign-in (/auth/login/code/*) are both
    available for Priya Raman (priya@acme.in).
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from . import tokens
from .config import settings
from .database import SessionLocal, init_db
from .link_cache import cache_link
from .models import AuthToken, Link, Tenant, User, Workspace, WorkspaceMember
from .qr_storage import create_qr
from .security import hash_password, password_problems

DEFAULT_PASSWORD = os.getenv("SEED_PASSWORD", "SnipQa!2026#9")


def _get_or_create_tenant(db: Session, name: str, domain: str) -> Tenant:
    tenant = db.query(Tenant).filter(Tenant.domain == domain).first()
    if tenant is None:
        tenant = Tenant(name=name, domain=domain)
        db.add(tenant)
        db.flush()
    else:
        tenant.name = name
    return tenant


def _get_or_create_user(
    db: Session,
    *,
    tenant_id: int,
    name: str,
    email: str,
    role: str,
    status: str,
    password: str,
    disabled_reason: str | None = None,
) -> User:
    normalized = email.lower()
    user = db.query(User).filter(User.email == normalized).first()
    if user is None:
        user = User(
            tenant_id=tenant_id,
            name=name,
            email=normalized,
            role=role,
            status=status,
            password_hash=hash_password(password),
            disabled_reason=disabled_reason,
        )
        db.add(user)
        db.flush()
    else:
        user.tenant_id = tenant_id
        user.name = name
        user.role = role
        user.status = status
        user.disabled_reason = disabled_reason
        if not user.password_hash:
            user.password_hash = hash_password(password)
    return user


def _get_or_create_workspace(
    db: Session,
    *,
    tenant_id: int,
    name: str,
    description: str,
    created_by: int,
) -> Workspace:
    ws = (
        db.query(Workspace)
        .filter(Workspace.tenant_id == tenant_id, Workspace.name == name)
        .first()
    )
    if ws is None:
        ws = Workspace(
            tenant_id=tenant_id,
            name=name,
            description=description,
            created_by=created_by,
        )
        db.add(ws)
        db.flush()
    else:
        ws.description = description
        ws.created_by = created_by
    return ws


def _ensure_membership(db: Session, workspace_id: int, user_id: int) -> None:
    exists = (
        db.query(WorkspaceMember.id)
        .filter(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .first()
    )
    if exists is None:
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id))
        db.flush()


def _remove_membership(db: Session, workspace_id: int, user_id: int) -> None:
    db.query(WorkspaceMember).filter(
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.user_id == user_id,
    ).delete(synchronize_session=False)


def _get_or_create_link(
    db: Session,
    *,
    workspace_id: int,
    created_by: int,
    code: str,
    destination_url: str,
    title: str,
    deleted: bool = False,
) -> Link:
    now = datetime.now(timezone.utc)
    link = db.query(Link).filter(Link.code == code).first()
    if link is None:
        link = Link(
            workspace_id=workspace_id,
            created_by=created_by,
            code=code,
            name=code,
            destination_url=destination_url,
            title=title,
            deleted_at=now if deleted else None,
            created_at=now,
            updated_at=now,
        )
        db.add(link)
        db.flush()
    else:
        link.workspace_id = workspace_id
        link.created_by = created_by
        link.name = code
        link.destination_url = destination_url
        link.title = title
        if deleted and link.deleted_at is None:
            link.deleted_at = now
        elif not deleted:
            link.deleted_at = None
        link.updated_at = now
    return link


def _ensure_live_invite_link(db: Session, user: User) -> str | None:
    has_live = (
        db.query(AuthToken.id)
        .filter(
            AuthToken.user_id == user.id,
            AuthToken.type == "invite_link",
            AuthToken.used_at.is_(None),
            AuthToken.revoked_at.is_(None),
            AuthToken.expires_at > datetime.now(timezone.utc),
        )
        .first()
    )
    if has_live is not None:
        return None
    return tokens.create_link(db, user, "invite_link", minutes=tokens.INVITE_LINK_MINUTES)


def seed(*, password: str = DEFAULT_PASSWORD, with_qr: bool = False) -> dict:
    """Seed Acme Retail and Beta Labs QA datasets idempotently."""
    sample_users = [
        ("Priya Raman", "priya@acme.in"),
        ("Arun Kumar", "arun@acme.in"),
        ("Meena S", "meena@acme.in"),
        ("Joel D", "joel@acme.in"),
        ("Sanjay V", "sanjay@acme.in"),
        ("Sanya R", "sanya@acme.in"),
        ("Sanjeev T", "sanjeev@acme.in"),
        ("Beta Admin", "admin@beta.co"),
    ]
    for uname, uemail in sample_users:
        problems = password_problems(password, uname, uemail)
        if problems:
            raise ValueError(f"SEED_PASSWORD does not meet policy for {uemail}: {', '.join(problems)}")

    init_db()

    with SessionLocal() as db:
        # Company A: Acme Retail
        acme = _get_or_create_tenant(db, "Acme Retail", "acme.in")

        priya = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Priya Raman",
            email="priya@acme.in",
            role="admin",
            status="active",
            password=password,
        )
        arun = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Arun Kumar",
            email="arun@acme.in",
            role="coordinator",
            status="active",
            password=password,
        )
        meena = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Meena S",
            email="meena@acme.in",
            role="member",
            status="active",
            password=password,
        )
        joel = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Joel D",
            email="joel@acme.in",
            role="viewer",
            status="active",
            password=password,
        )
        sanjay = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Sanjay V",
            email="sanjay@acme.in",
            role="viewer",
            status="active",
            password=password,
        )
        sanya = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Sanya R",
            email="sanya@acme.in",
            role="viewer",
            status="invited",
            password=password,
        )
        sanjeev = _get_or_create_user(
            db,
            tenant_id=acme.id,
            name="Sanjeev T",
            email="sanjeev@acme.in",
            role="viewer",
            status="disabled",
            password=password,
            disabled_reason="Disabled for testing",
        )

        sanya_invite_token = _ensure_live_invite_link(db, sanya)

        diwali_ws = _get_or_create_workspace(
            db,
            tenant_id=acme.id,
            name="Diwali Campaign 2026",
            description="Festive campaign links and assets for Acme Retail.",
            created_by=arun.id,
        )

        _ensure_membership(db, diwali_ws.id, arun.id)
        _ensure_membership(db, diwali_ws.id, meena.id)
        _ensure_membership(db, diwali_ws.id, joel.id)
        _remove_membership(db, diwali_ws.id, sanjay.id)
        _remove_membership(db, diwali_ws.id, sanya.id)
        _remove_membership(db, diwali_ws.id, sanjeev.id)

        diwali_mix = _get_or_create_link(
            db,
            workspace_id=diwali_ws.id,
            created_by=arun.id,
            code="diwali-mix",
            destination_url="https://open.spotify.com/playlist/37i9dQZF1DX0XUfTFmNBRM",
            title="Diwali Mix Playlist",
        )
        rangoli_board = _get_or_create_link(
            db,
            workspace_id=diwali_ws.id,
            created_by=meena.id,
            code="rangoli-board",
            destination_url="https://in.pinterest.com/ideas/diwali-rangoli-designs/930833804778/",
            title="Rangoli Inspiration Board",
        )
        dw25 = _get_or_create_link(
            db,
            workspace_id=diwali_ws.id,
            created_by=arun.id,
            code="dw25",
            destination_url="https://acme.in/diwali-2025",
            title="Diwali 2025 Archive",
            deleted=True,
        )

        # Company B: Beta Labs (isolation tests only)
        beta = _get_or_create_tenant(db, "Beta Labs", "beta.co")
        beta_admin = _get_or_create_user(
            db,
            tenant_id=beta.id,
            name="Beta Admin",
            email="admin@beta.co",
            role="admin",
            status="active",
            password=password,
        )
        beta_ws = _get_or_create_workspace(
            db,
            tenant_id=beta.id,
            name="Beta Workspace",
            description="Isolated tenant workspace for cross-tenant tests.",
            created_by=beta_admin.id,
        )
        _ensure_membership(db, beta_ws.id, beta_admin.id)
        beta_promo = _get_or_create_link(
            db,
            workspace_id=beta_ws.id,
            created_by=beta_admin.id,
            code="beta-promo",
            destination_url="https://beta.co/promo",
            title="Beta Labs Promo",
        )

        db.commit()

        seeded_links = [
            (diwali_mix, False),
            (rangoli_board, False),
            (dw25, True),
            (beta_promo, False),
        ]

        for link, is_deleted in seeded_links:
            cache_link(
                link_id=link.id,
                code=link.code,
                destination_url=link.destination_url,
                deleted=is_deleted,
                rate_limit_per_link=link.rate_limit_per_link,
                rate_limit_per_ip_per_link=link.rate_limit_per_ip_per_link,
            )

        qr_status = "skipped"
        if with_qr:
            for link, is_deleted in seeded_links:
                if not is_deleted:
                    create_qr(link.code)
            qr_status = "generated"

        return {
            "tenants": [
                {"id": acme.id, "name": acme.name, "domain": acme.domain},
                {"id": beta.id, "name": beta.name, "domain": beta.domain},
            ],
            "users": [
                {"id": u.id, "name": u.name, "email": u.email, "role": u.role, "status": u.status}
                for u in (priya, arun, meena, joel, sanjay, sanya, sanjeev, beta_admin)
            ],
            "workspaces": [
                {"id": diwali_ws.id, "name": diwali_ws.name, "tenant": acme.domain},
                {"id": beta_ws.id, "name": beta_ws.name, "tenant": beta.domain},
            ],
            "links": [
                {"id": l.id, "code": l.code, "destination_url": l.destination_url, "deleted": d}
                for l, d in seeded_links
            ],
            "sanya_invite_token": sanya_invite_token,
            "qr_status": qr_status,
            "password": password,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Acme Retail and Beta Labs test data.")
    parser.add_argument(
        "--with-qr",
        action="store_true",
        help="Also generate and upload QR PNGs for active seeded links to MinIO.",
    )
    args = parser.parse_args()

    result = seed(with_qr=args.with_qr)
    print("Seeded tenants:")
    for t in result["tenants"]:
        print(f"  - [{t['id']}] {t['name']} ({t['domain']})")
    print("Seeded users:")
    for u in result["users"]:
        print(f"  - [{u['id']}] {u['name']} <{u['email']}> role={u['role']} status={u['status']}")
    print("Seeded workspaces:")
    for w in result["workspaces"]:
        print(f"  - [{w['id']}] {w['name']} ({w['tenant']})")
    print("Seeded links:")
    for l in result["links"]:
        state = "TRASH" if l["deleted"] else "ACTIVE"
        print(f"  - [{l['id']}] {l['code']} -> {l['destination_url']} [{state}]")
    print(f"Default test password: {result['password']}")
    print(f"QR codes: {result['qr_status']}")
    if result["sanya_invite_token"]:
        url = f"{settings.base_url.rstrip('/')}/auth/invite/accept?token={result['sanya_invite_token']}"
        print(f"Sanya invite link: {url}")
    else:
        print("Sanya invite link: existing live invite token kept (use admin Resend Invite for a new link)")


if __name__ == "__main__":
    main()
