"""Tests covering AC1-AC7: signup rules, OTP expiry/lockout, invite links, disabled sessions, RBAC, isolation, sharing."""

from datetime import datetime, timedelta, timezone
import json
import os
import uuid

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

import app.tokens as tokens_mod
from app.database import Base, SessionLocal, engine
from app.rls import RLS_ROLE, ensure_links_rls
from app.main import app
from app.models import (
    AuditLog,
    EmailDelivery,
    Link,
    LinkShare,
    Notification,
    Report,
    Tenant,
    User,
    Workspace,
    WorkspaceMember,
)
from app.security import create_token, hash_password


def _reset_db() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _extract_invite_tokens(dispatched_events: list[dict]) -> list[str]:
    tokens = []
    for event in dispatched_events:
        for line in event.get("body", "").splitlines():
            if "/auth/invite/accept?token=" in line:
                tokens.append(line.strip().split("token=")[-1])
    return tokens


def test_ac1_signup_refuses_gmail_and_existing_domain_shows_ask_admin():
    _reset_db()
    client = TestClient(app)

    r_gmail = client.post(
        "/auth/signup",
        json={
            "name": "Alice",
            "email": "alice.test@gmail.com",
            "company_name": "Gmail Co",
            "password": "StrongPassword!123",
            "accept_terms": True,
        },
    )
    assert r_gmail.status_code == 400
    assert "personal email" in r_gmail.json()["detail"].lower()

    with SessionLocal() as db:
        db.add(Tenant(name="Acme", domain="acme.example"))
        db.commit()

    r_existing = client.post(
        "/auth/signup",
        json={
            "name": "Bob",
            "email": "bob@acme.example",
            "company_name": "Acme Two",
            "password": "StrongPassword!123",
            "accept_terms": True,
        },
    )
    assert r_existing.status_code == 409
    assert "ask your admin" in r_existing.json()["detail"].lower()


def test_ac2_otp_lockout_and_ten_minute_expiry_with_frozen_clock(monkeypatch):
    _reset_db()
    fake_now = [datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(tokens_mod, "utc_now", lambda: fake_now[0])

    with SessionLocal() as db:
        tenant = Tenant(name="OtpCo", domain="otp.example")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="User", email="u@otp.example", role="admin", status="active")
        db.add(user)
        db.flush()
        code = tokens_mod.create_otp(db, user, "email_otp", minutes=10)
        db.commit()
        user_id = user.id

    client = TestClient(app)
    # MAX_OTP_ATTEMPTS = 5 revokes the code on the 5th wrong attempt; the 6th attempt is refused even if right.
    for _ in range(4):
        resp = client.post("/auth/login/code/verify", json={"email": "u@otp.example", "code": "000000"})
        assert resp.status_code == 401
        assert "incorrect or expired" in resp.json()["detail"].lower()

    r5 = client.post("/auth/login/code/verify", json={"email": "u@otp.example", "code": "000000"})
    assert r5.status_code == 401
    assert "too many failed attempts" in r5.json()["detail"].lower()

    r6 = client.post("/auth/login/code/verify", json={"email": "u@otp.example", "code": code})
    assert r6.status_code == 401
    assert "too many failed attempts" in r6.json()["detail"].lower()

    # Code older than 10 minutes is refused.
    fake_now[0] += timedelta(minutes=1)
    with SessionLocal() as db:
        user = db.get(User, user_id)
        code2 = tokens_mod.create_otp(db, user, "email_otp", minutes=10)
        db.commit()

    fake_now[0] += timedelta(minutes=10, seconds=1)
    r_exp = client.post("/auth/login/code/verify", json={"email": "u@otp.example", "code": code2})
    assert r_exp.status_code == 401
    assert "incorrect or expired" in r_exp.json()["detail"].lower()


def test_ac3_invite_resend_replaces_first_link_and_new_link_works_once(monkeypatch):
    _reset_db()
    dispatched: list[dict] = []
    monkeypatch.setattr("app.auth_helpers.dispatch_email_event", lambda event, *_args, **_kw: dispatched.append(event))
    monkeypatch.setattr("app.routers.users.dispatch_email_event", lambda event, *_args, **_kw: dispatched.append(event))

    with SessionLocal() as db:
        tenant = Tenant(name="InvCo", domain="inv.example")
        db.add(tenant)
        db.flush()
        admin = User(tenant_id=tenant.id, name="Admin", email="admin@inv.example", role="admin", status="active")
        db.add(admin)
        db.commit()
        admin_tok = create_token(admin.id)

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {admin_tok}"}
    r_add = client.post("/users", headers=headers, json={"name": "Viewer", "email": "v@inv.example", "role": "viewer"})
    assert r_add.status_code == 201
    uid = r_add.json()["user"]["id"]

    r_resend = client.post(f"/users/{uid}/invite-link", headers=headers)
    assert r_resend.status_code == 200

    tok1, tok2 = _extract_invite_tokens(dispatched)
    r_old = client.get(f"/auth/invite/accept?token={tok1}")
    assert r_old.status_code == 400
    assert r_old.json()["detail"]["reason"] == "replaced"
    assert "already replaced" in r_old.json()["detail"]["message"].lower()

    assert client.get(f"/auth/invite/accept?token={tok2}").status_code == 200
    r_accept = client.post(
        "/auth/invite/accept",
        json={"token": tok2, "new_password": "StrongPassword!123", "confirm_password": "StrongPassword!123"},
    )
    assert r_accept.status_code == 200

    r_reuse = client.get(f"/auth/invite/accept?token={tok2}")
    assert r_reuse.status_code == 400
    assert r_reuse.json()["detail"]["reason"] == "used"
    assert "already been used" in r_reuse.json()["detail"]["message"].lower()


def test_ac4_disabled_user_open_session_gets_401():
    _reset_db()
    with SessionLocal() as db:
        tenant = Tenant(name="DisCo", domain="dis.example")
        db.add(tenant)
        db.flush()
        admin = User(
            tenant_id=tenant.id,
            name="Admin",
            email="admin@dis.example",
            role="admin",
            status="active",
            password_hash=hash_password("StrongPassword!123"),
        )
        member = User(
            tenant_id=tenant.id,
            name="Member",
            email="member@dis.example",
            role="member",
            status="active",
            password_hash=hash_password("StrongPassword!123"),
        )
        db.add_all([admin, member])
        db.commit()
        admin_tok = create_token(admin.id)
        member_tok = create_token(member.id)
        member_id = member.id

    admin_client = TestClient(app)
    member_client = TestClient(app)
    assert member_client.get("/auth/me", headers={"Authorization": f"Bearer {member_tok}"}).status_code == 200

    r_disable = admin_client.post(
        f"/users/{member_id}/disable",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"reason": "Left company"},
    )
    assert r_disable.status_code == 200

    r_next = member_client.get("/auth/me", headers={"Authorization": f"Bearer {member_tok}"})
    assert r_next.status_code == 401


def test_ac5_member_gets_403_editing_another_users_link():
    _reset_db()
    with SessionLocal() as db:
        tenant = Tenant(name="RbacCo", domain="rbac.example")
        db.add(tenant)
        db.flush()
        m1 = User(tenant_id=tenant.id, name="M1", email="m1@rbac.example", role="member", status="active")
        m2 = User(tenant_id=tenant.id, name="M2", email="m2@rbac.example", role="member", status="active")
        db.add_all([m1, m2])
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="WS", created_by=m1.id)
        db.add(ws)
        db.flush()
        db.add_all([WorkspaceMember(workspace_id=ws.id, user_id=m1.id), WorkspaceMember(workspace_id=ws.id, user_id=m2.id)])
        link = Link(workspace_id=ws.id, created_by=m1.id, code="m1own", destination_url="https://example.com")
        db.add(link)
        db.commit()
        m2_tok = create_token(m2.id)
        link_id = link.id

    client = TestClient(app)
    resp = client.patch(f"/links/{link_id}", headers={"Authorization": f"Bearer {m2_tok}"}, json={"title": "Edited"})
    assert resp.status_code == 403


def _get_postgres_url() -> str | None:
    if engine.dialect.name == "postgresql":
        return str(engine.url)
    env_url = os.environ.get("POSTGRES_TEST_URL")
    if env_url and env_url.startswith("postgresql"):
        return env_url
    dotenv_url = dotenv_values(".env").get("DATABASE_URL")
    if dotenv_url and dotenv_url.startswith("postgresql"):
        return dotenv_url
    return None


def test_ac5_direct_sql_update_blocked_by_rls():
    pg_url = _get_postgres_url()
    if not pg_url:
        pytest.skip("PostgreSQL URL not configured for AC5 RLS verification.")

    pg_engine = create_engine(pg_url)
    try:
        try:
            with pg_engine.connect() as probe:
                probe.execute(text("SELECT 1"))
        except Exception as exc:
            pytest.skip(f"PostgreSQL unavailable for AC5 RLS verification: {exc}")

        ensure_links_rls(pg_engine)
        suffix = uuid.uuid4().hex[:8]

        def _set_actor(conn, *, tenant_id: int | None, user_id: int | None, role: str | None) -> None:
            conn.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))
            conn.execute(text("SELECT set_config('app.tenant_id', :v, true)"), {"v": "" if tenant_id is None else str(tenant_id)})
            conn.execute(text("SELECT set_config('app.user_id', :v, true)"), {"v": "" if user_id is None else str(user_id)})
            conn.execute(text("SELECT set_config('app.user_role', :v, true)"), {"v": "" if role is None else role})

        with pg_engine.connect() as conn:
            trans = conn.begin()
            try:
                ta_id = conn.execute(
                    text("INSERT INTO tenants (name, domain) VALUES (:n, :d) RETURNING id"),
                    {"n": "RlsCoA", "d": f"rlsa-{suffix}.example"},
                ).scalar_one()
                tb_id = conn.execute(
                    text("INSERT INTO tenants (name, domain) VALUES (:n, :d) RETURNING id"),
                    {"n": "RlsCoB", "d": f"rlsb-{suffix}.example"},
                ).scalar_one()

                admin_a = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'AA', :e, 'admin', 'active') RETURNING id"),
                    {"t": ta_id, "e": f"aa-{suffix}@rlsa.example"},
                ).scalar_one()
                m1 = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'M1', :e, 'member', 'active') RETURNING id"),
                    {"t": ta_id, "e": f"m1-{suffix}@rlsa.example"},
                ).scalar_one()
                m2 = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'M2', :e, 'member', 'active') RETURNING id"),
                    {"t": ta_id, "e": f"m2-{suffix}@rlsa.example"},
                ).scalar_one()
                viewer = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'V', :e, 'viewer', 'active') RETURNING id"),
                    {"t": ta_id, "e": f"v-{suffix}@rlsa.example"},
                ).scalar_one()
                admin_b = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'AB', :e, 'admin', 'active') RETURNING id"),
                    {"t": tb_id, "e": f"ab-{suffix}@rlsb.example"},
                ).scalar_one()

                ws_id = conn.execute(
                    text("INSERT INTO workspaces (tenant_id, name, description, created_by) VALUES (:t, 'WS', '', :u) RETURNING id"),
                    {"t": ta_id, "u": m1},
                ).scalar_one()
                for uid in (m1, m2, viewer):
                    conn.execute(
                        text("INSERT INTO workspace_members (workspace_id, user_id) VALUES (:w, :u)"),
                        {"w": ws_id, "u": uid},
                    )
                link_id = conn.execute(
                    text(
                        "INSERT INTO links (workspace_id, created_by, code, destination_url, title, delete_version) "
                        "VALUES (:w, :u, :c, 'https://example.com', 'Original', 0) RETURNING id"
                    ),
                    {"w": ws_id, "u": m1, "c": f"rls-{suffix}"},
                ).scalar_one()

                # Member M2 (not owner, same workspace) -> 0 rows updated
                _set_actor(conn, tenant_id=ta_id, user_id=m2, role="member")
                r_m2 = conn.execute(text("UPDATE links SET title = 'HackedByM2' WHERE id = :lid"), {"lid": link_id})
                assert r_m2.rowcount == 0

                # Viewer (same workspace) -> 0 rows updated
                _set_actor(conn, tenant_id=ta_id, user_id=viewer, role="viewer")
                r_viewer = conn.execute(text("UPDATE links SET title = 'HackedByViewer' WHERE id = :lid"), {"lid": link_id})
                assert r_viewer.rowcount == 0

                # Admin from Tenant B -> 0 rows updated
                _set_actor(conn, tenant_id=tb_id, user_id=admin_b, role="admin")
                r_other_tenant = conn.execute(text("UPDATE links SET title = 'HackedByB' WHERE id = :lid"), {"lid": link_id})
                assert r_other_tenant.rowcount == 0

                # Missing session context -> fails closed (0 rows updated)
                _set_actor(conn, tenant_id=None, user_id=None, role=None)
                r_empty = conn.execute(text("UPDATE links SET title = 'HackedNoCtx' WHERE id = :lid"), {"lid": link_id})
                assert r_empty.rowcount == 0

                # Member M1 (owner) cannot reassign ownership to M2 (WITH CHECK blocks it)
                _set_actor(conn, tenant_id=ta_id, user_id=m1, role="member")
                with pytest.raises(DBAPIError, match="row-level security"):
                    with conn.begin_nested():
                        conn.execute(
                            text("UPDATE links SET created_by = :m2 WHERE id = :lid"),
                            {"m2": m2, "lid": link_id},
                        )

                # Member M1 (owner) -> 1 row updated
                r_owner = conn.execute(text("UPDATE links SET title = 'OwnerEdit' WHERE id = :lid"), {"lid": link_id})
                assert r_owner.rowcount == 1

                # Admin A (same tenant) -> 1 row updated
                _set_actor(conn, tenant_id=ta_id, user_id=admin_a, role="admin")
                r_admin = conn.execute(text("UPDATE links SET title = 'AdminEdit' WHERE id = :lid"), {"lid": link_id})
                assert r_admin.rowcount == 1

                final_title = conn.execute(text("SELECT title FROM links WHERE id = :lid"), {"lid": link_id}).scalar_one()
                assert final_title == "AdminEdit"

                # T7.8: Active viewer with a valid link share can SELECT the link; once disabled, RLS returns 0 rows.
                viewer2 = conn.execute(
                    text("INSERT INTO users (tenant_id, name, email, role, status) VALUES (:t, 'V2', :e, 'viewer', 'active') RETURNING id"),
                    {"t": ta_id, "e": f"v2-{suffix}@rlsa.example"},
                ).scalar_one()
                conn.execute(
                    text("INSERT INTO link_shares (link_id, user_id, expires_at) VALUES (:l, :u, NOW() + INTERVAL '30 days')"),
                    {"l": link_id, "u": viewer2},
                )
                _set_actor(conn, tenant_id=ta_id, user_id=viewer2, role="viewer")
                assert conn.execute(text("SELECT COUNT(*) FROM links WHERE id = :lid"), {"lid": link_id}).scalar_one() == 1

                conn.execute(text("SET LOCAL ROLE NONE"))
                conn.execute(text("UPDATE users SET status = 'disabled' WHERE id = :u"), {"u": viewer2})
                _set_actor(conn, tenant_id=ta_id, user_id=viewer2, role="viewer")
                assert conn.execute(text("SELECT COUNT(*) FROM links WHERE id = :lid"), {"lid": link_id}).scalar_one() == 0
            finally:
                trans.rollback()
    finally:
        pg_engine.dispose()


def _seed_two_tenants() -> tuple[str, int]:
    _reset_db()
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        ta = Tenant(name="CoA", domain="coa.example")
        tb = Tenant(name="CoB", domain="cob.example")
        db.add_all([ta, tb])
        db.flush()
        ua = User(tenant_id=ta.id, name="AdminA", email="a@coa.example", role="admin", status="active")
        ub = User(tenant_id=tb.id, name="AdminB", email="b@cob.example", role="admin", status="active")
        va = User(tenant_id=ta.id, name="ViewerA", email="va@coa.example", role="viewer", status="active")
        db.add_all([ua, ub, va])
        db.flush()
        wsa = Workspace(tenant_id=ta.id, name="WSA", created_by=ua.id)
        db.add(wsa)
        db.flush()
        la = Link(workspace_id=wsa.id, created_by=ua.id, code="coa-active", destination_url="https://a.example")
        lt = Link(workspace_id=wsa.id, created_by=ua.id, code="coa-trash", destination_url="https://a.example/t", deleted_at=now)
        db.add_all([la, lt])
        db.flush()
        db.add(LinkShare(link_id=la.id, user_id=ub.id))
        db.add(Report(tenant_id=ta.id, created_by=ua.id, workspace_id=wsa.id, format="csv", status="ready", download_token="tok"))
        db.add(Notification(tenant_id=ta.id, user_id=ua.id, event_id="n-a", type="link_shared", link_id=la.id, title="T", message="M"))
        db.add(AuditLog(tenant_id=ta.id, actor_id=ua.id, target_user_id=va.id, link_id=la.id, event_id="aud-a", action="link.shared"))
        db.add(EmailDelivery(tenant_id=ta.id, event_id="em-a", template="invite", recipient_email="va@coa.example", subject="S", status="sent"))
        db.commit()
        return create_token(ub.id), ub.id


@pytest.mark.parametrize(
    "endpoint",
    [
        "/users",
        "/workspaces",
        "/links",
        "/links/trash",
        "/links/shared",
        "/links/clicks",
        "/reports",
        "/notifications",
        "/audit",
        "/emails",
    ],
)
def test_ac6_company_b_sees_zero_company_a_rows_on_every_list_endpoint(endpoint):
    tok_b, ub_id = _seed_two_tenants()
    client = TestClient(app)
    resp = client.get(endpoint, headers={"Authorization": f"Bearer {tok_b}"})
    assert resp.status_code == 200
    data = resp.json()
    if endpoint == "/users":
        assert [item["id"] for item in data["items"]] == [ub_id]
    else:
        assert data["total"] == 0
        assert data["items"] == []


def test_ac7_share_requires_accepted_viewer_and_expires_to_404(monkeypatch):
    _reset_db()
    dispatched: list[dict] = []
    monkeypatch.setattr("app.routers.users.dispatch_email_event", lambda event, *_args, **_kw: dispatched.append(event))
    monkeypatch.setattr("app.routers.links_shares._dispatch_share_event", lambda *_args, **_kw: None)

    with SessionLocal() as db:
        tenant = Tenant(name="ShareCo", domain="shareco.example")
        db.add(tenant)
        db.flush()
        admin = User(tenant_id=tenant.id, name="Admin", email="admin@shareco.example", role="admin", status="active")
        db.add(admin)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="WS", created_by=admin.id)
        db.add(ws)
        db.flush()
        link = Link(workspace_id=ws.id, created_by=admin.id, code="ac7link", destination_url="https://example.com")
        db.add(link)
        db.commit()
        admin_tok = create_token(admin.id)
        link_id = link.id

    client = TestClient(app)
    h_admin = {"Authorization": f"Bearer {admin_tok}"}
    r_inv = client.post("/users", headers=h_admin, json={"name": "V", "email": "v@shareco.example", "role": "viewer"})
    assert r_inv.status_code == 201
    vid = r_inv.json()["user"]["id"]

    # Invited-but-not-accepted Viewer -> 422
    assert client.post(f"/links/{link_id}/shares", headers=h_admin, json={"user_id": vid}).status_code == 422

    # Accept invite -> sharing succeeds
    invite_tok = _extract_invite_tokens(dispatched)[-1]
    r_acc = client.post(
        "/auth/invite/accept",
        json={"token": invite_tok, "new_password": "StrongPassword!123", "confirm_password": "StrongPassword!123"},
    )
    assert r_acc.status_code == 200
    h_viewer = {"Authorization": f"Bearer {r_acc.json()['access_token']}"}

    future_exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert client.post(f"/links/{link_id}/shares", headers=h_admin, json={"user_id": vid, "expires_at": future_exp}).status_code == 200
    assert client.get(f"/links/{link_id}", headers=h_viewer).status_code == 200

    # After end date -> Viewer gets 404
    with SessionLocal() as db:
        share = db.query(LinkShare).filter(LinkShare.link_id == link_id, LinkShare.user_id == vid).one()
        share.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    assert client.get(f"/links/{link_id}", headers=h_viewer).status_code == 404
    assert client.get("/links/shared", headers=h_viewer).json()["total"] == 0


def _extract_otp_code(event: dict) -> str:
    for line in event.get("body", "").splitlines():
        if line.startswith("Your code: "):
            return line.split("Your code: ", 1)[1].strip()
    raise AssertionError(f"No OTP code found in email body: {event}")


def test_password_login_requires_otp_challenge_and_verify(monkeypatch):
    _reset_db()
    dispatched: list[dict] = []
    monkeypatch.setattr("app.auth_helpers.dispatch_email_event", lambda event, *_args, **_kw: dispatched.append(event))

    with SessionLocal() as db:
        tenant = Tenant(name="MfaCo", domain="mfa.example")
        db.add(tenant)
        db.flush()
        user = User(
            tenant_id=tenant.id,
            name="MfaUser",
            email="u@mfa.example",
            role="member",
            status="active",
            password_hash=hash_password("StrongPassword!123"),
        )
        invited = User(
            tenant_id=tenant.id,
            name="InvUser",
            email="inv@mfa.example",
            role="viewer",
            status="invited",
            password_hash=hash_password("TempPassword!123"),
        )
        db.add_all([user, invited])
        db.commit()
        user_id = user.id

    client = TestClient(app)

    # Wrong password -> 401 and no OTP email sent
    r_bad_pw = client.post("/auth/login", data={"username": "u@mfa.example", "password": "WrongPassword!123"})
    assert r_bad_pw.status_code == 401
    assert dispatched == []

    # Correct password -> challenge_token (no access_token) and OTP email sent
    r_login = client.post("/auth/login", data={"username": "u@mfa.example", "password": "StrongPassword!123"})
    assert r_login.status_code == 200
    body = r_login.json()
    assert body["mfa_required"] is True
    assert "access_token" not in body
    challenge = body["challenge_token"]
    assert len(dispatched) == 1
    code = _extract_otp_code(dispatched[-1])

    # Challenge token cannot be used as a Bearer access token
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {challenge}"}).status_code == 401

    # Passwordless email_otp code cannot satisfy login_otp challenge
    with SessionLocal() as db:
        other_user = db.get(User, user_id)
        other_code = tokens_mod.create_otp(db, other_user, "email_otp", minutes=10)
        db.commit()
    assert client.post("/auth/login/verify", json={"challenge_token": challenge, "code": other_code}).status_code == 401

    # Tampered challenge token -> 401
    assert client.post("/auth/login/verify", json={"challenge_token": "not-a-jwt", "code": code}).status_code == 401

    # Valid OTP -> issues access_token and works only once
    r_ok = client.post("/auth/login/verify", json={"challenge_token": challenge, "code": code})
    assert r_ok.status_code == 200
    access_token = r_ok.json()["access_token"]
    assert r_ok.json()["must_change_password"] is False
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {access_token}"}).status_code == 200
    assert client.post("/auth/login/verify", json={"challenge_token": challenge, "code": code}).status_code == 401

    # Resend issues a new code and enforces MAX_CODES_PER_HOUR (3/hour: initial + 2 resends)
    r_resend1 = client.post("/auth/login/resend", json={"challenge_token": challenge})
    assert r_resend1.status_code == 200
    r_resend2 = client.post("/auth/login/resend", json={"challenge_token": challenge})
    assert r_resend2.status_code == 200
    r_resend3 = client.post("/auth/login/resend", json={"challenge_token": challenge})
    assert r_resend3.status_code == 429

    # Disabling user after password check blocks /auth/login/verify
    with SessionLocal() as db:
        db.get(User, user_id).status = "disabled"
        db.commit()
    latest_code = _extract_otp_code(dispatched[-1])
    assert client.post("/auth/login/verify", json={"challenge_token": challenge, "code": latest_code}).status_code == 403

    # Invited user still gets must_change_password=True after MFA verify
    r_inv_login = client.post("/auth/login", data={"username": "inv@mfa.example", "password": "TempPassword!123"})
    assert r_inv_login.status_code == 200
    inv_challenge = r_inv_login.json()["challenge_token"]
    inv_code = _extract_otp_code(dispatched[-1])
    r_inv_ok = client.post("/auth/login/verify", json={"challenge_token": inv_challenge, "code": inv_code})
    assert r_inv_ok.status_code == 200
    assert r_inv_ok.json()["must_change_password"] is True


def test_t4_5_password_reset_invalidates_existing_jwts():
    _reset_db()
    with SessionLocal() as db:
        tenant = Tenant(name="ResetCo", domain="reset.example")
        db.add(tenant)
        db.flush()
        user = User(
            tenant_id=tenant.id,
            name="Meena",
            email="meena@reset.example",
            role="member",
            status="active",
            password_hash=hash_password("OldPassword!123"),
        )
        db.add(user)
        db.commit()
        user_id = user.id
        old_tok_1 = create_token(user_id, token_version=0)
        old_tok_2 = create_token(user_id, token_version=0)

    client = TestClient(app)
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_tok_1}"}).status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_tok_2}"}).status_code == 200

    # Reset via OTP invalidates both pre-reset JWTs.
    with SessionLocal() as db:
        otp = tokens_mod.create_otp(db, db.get(User, user_id), "reset_otp", minutes=10)
        db.commit()
    r_reset = client.post(
        "/auth/reset-password",
        json={
            "email": "meena@reset.example",
            "code": otp,
            "new_password": "NewPassword!456",
            "confirm_password": "NewPassword!456",
        },
    )
    assert r_reset.status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_tok_1}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_tok_2}"}).status_code == 401

    # Fresh token at token_version=1 works until reset link bumps it to 2.
    tok_v1 = create_token(user_id, token_version=1)
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_v1}"}).status_code == 200

    with SessionLocal() as db:
        reset_link_tok = tokens_mod.create_link(db, db.get(User, user_id), "reset_link", minutes=30)
        db.commit()
    r_link = client.post(
        "/auth/reset-password/link",
        json={
            "token": reset_link_tok,
            "new_password": "ThirdPassword!789",
            "confirm_password": "ThirdPassword!789",
        },
    )
    assert r_link.status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_v1}"}).status_code == 401

    # /auth/set-password invalidates other open sessions and returns a valid new token.
    tok_v2_other = create_token(user_id, token_version=2)
    tok_v2_curr = create_token(user_id, token_version=2)
    r_set = client.post(
        "/auth/set-password",
        headers={"Authorization": f"Bearer {tok_v2_curr}"},
        json={"new_password": "FourthPassword!000", "confirm_password": "FourthPassword!000"},
    )
    assert r_set.status_code == 200
    new_tok = r_set.json()["access_token"]
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_v2_other}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_v2_curr}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {new_tok}"}).status_code == 200
