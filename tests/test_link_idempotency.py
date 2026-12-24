"""Tests for Idempotency-Key handling on POST /links."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import time

from fastapi.testclient import TestClient

TEST_DB = Path("test_link_idempotency.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.routers.links as links_router_mod
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import IdempotencyRecord, Link, Tenant, User, Workspace
from app.security import create_token


def _seed_users() -> tuple[str, str, int]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="IdemTest", domain="idem.in")
        db.add(tenant)
        db.flush()
        u1 = User(tenant_id=tenant.id, name="Arun", email="arun@idem.in", role="coordinator", status="active")
        u2 = User(tenant_id=tenant.id, name="Meena", email="meena@idem.in", role="coordinator", status="active")
        db.add_all([u1, u2])
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Launch", created_by=u1.id)
        db.add(ws)
        db.commit()
        return create_token(u1.id), create_token(u2.id), ws.id


def _cleanup() -> None:
    engine.dispose()
    db_file = Path(engine.url.database) if engine.url.database else TEST_DB
    for _ in range(10):
        if not db_file.exists():
            break
        try:
            db_file.unlink()
            break
        except PermissionError:
            time.sleep(0.05)


def test_same_idempotency_key_returns_same_link_and_creates_one_row(monkeypatch):
    tok1, _, ws_id = _seed_users()
    monkeypatch.setattr(links_router_mod, "cache_link", lambda **_kw: None)
    monkeypatch.setattr(links_router_mod, "create_qr", lambda _code: None)

    client = TestClient(app)
    try:
        headers = {
            "Authorization": f"Bearer {tok1}",
            "Idempotency-Key": "create-link-key-1",
        }
        payload = {
            "destination_url": "https://acme.in/sale/diwali",
            "workspace_id": ws_id,
            "title": "Diwali Sale",
        }

        r1 = client.post("/links", headers=headers, json=payload)
        r2 = client.post("/links", headers=headers, json=payload)

        assert r1.status_code == 201
        assert r2.status_code == 201
        assert r1.json()["id"] == r2.json()["id"]
        assert r1.json()["code"] == r2.json()["code"]
        assert r1.json()["short_url"] == r2.json()["short_url"]

        with SessionLocal() as db:
            assert db.query(Link).count() == 1

        # Custom alias also replays cleanly instead of raising 409 duplicate alias
        custom_headers = {
            "Authorization": f"Bearer {tok1}",
            "Idempotency-Key": "create-link-custom-1",
        }
        custom_payload = {
            "destination_url": "https://acme.in/sale/pongal",
            "workspace_id": ws_id,
            "name": "pongal27",
            "title": "Pongal",
        }
        c1 = client.post("/links", headers=custom_headers, json=custom_payload)
        c2 = client.post("/links", headers=custom_headers, json=custom_payload)
        assert c1.status_code == 201
        assert c2.status_code == 201
        assert c1.json()["id"] == c2.json()["id"]
        assert c1.json()["code"] == "pongal27"

        with SessionLocal() as db:
            assert db.query(Link).count() == 2
    finally:
        _cleanup()


def test_idempotency_key_conflict_expiry_and_user_isolation(monkeypatch):
    tok1, tok2, ws_id = _seed_users()
    monkeypatch.setattr(links_router_mod, "cache_link", lambda **_kw: None)
    monkeypatch.setattr(links_router_mod, "create_qr", lambda _code: None)

    client = TestClient(app)
    try:
        h1 = {"Authorization": f"Bearer {tok1}", "Idempotency-Key": "shared-key"}
        p1 = {"destination_url": "https://acme.in/a", "workspace_id": ws_id}
        r1 = client.post("/links", headers=h1, json=p1)
        assert r1.status_code == 201

        # Different payload with same key within 24h -> 422
        r_diff = client.post(
            "/links",
            headers=h1,
            json={"destination_url": "https://acme.in/b", "workspace_id": ws_id},
        )
        assert r_diff.status_code == 422

        # Different rate limit override with same key within 24h -> 422
        r_diff_rl = client.post(
            "/links",
            headers=h1,
            json={"destination_url": "https://acme.in/a", "workspace_id": ws_id, "rate_limit_per_link": 50},
        )
        assert r_diff_rl.status_code == 422

        # Different user with same key -> isolated, creates separate link
        h2 = {"Authorization": f"Bearer {tok2}", "Idempotency-Key": "shared-key"}
        r2 = client.post("/links", headers=h2, json=p1)
        assert r2.status_code == 201
        assert r2.json()["id"] != r1.json()["id"]

        # After 24h expires, user 1 reusing the key creates a new link
        with SessionLocal() as db:
            rec = (
                db.query(IdempotencyRecord)
                .filter(IdempotencyRecord.key == "shared-key")
                .order_by(IdempotencyRecord.id.asc())
                .first()
            )
            rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()

        r3 = client.post("/links", headers=h1, json=p1)
        assert r3.status_code == 201
        assert r3.json()["id"] != r1.json()["id"]
    finally:
        _cleanup()
