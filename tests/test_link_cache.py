"""Tests for Redis link cache and dual-write consistency across CRUD operations."""

import os
from pathlib import Path

from fastapi.testclient import TestClient

TEST_DB = Path("test_link_cache.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.routers.links as links_mod
import app.routers.redirect as redirect_mod
from app.database import Base, SessionLocal, engine
from app.link_cache import get_cached_link
from app.main import app
from app.models import Tenant, User, Workspace
from app.rate_limit import get_redis
from app.security import create_token
from conftest import require_redis


def _seed_admin_and_workspace() -> tuple[int, str]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="CacheTest", domain="cache.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Admin", email="a@cache.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Default", created_by=user.id)
        db.add(ws)
        db.commit()
        return ws.id, create_token(user.id)


def test_link_cache_dual_writes_prevent_stale_redirects(monkeypatch):
    ws_id, token = _seed_admin_and_workspace()
    headers = {"Authorization": f"Bearer {token}"}
    code = "diwali-mix-test"

    redis_client = get_redis()
    require_redis(redis_client)
    redis_client.delete(f"link:{code}")

    # Skip background QR MinIO upload and RabbitMQ queue side effects in this unit test.
    monkeypatch.setattr(links_mod, "create_qr", lambda _code: b"")
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: True)

    client = TestClient(app)
    try:
        # 1. Create populates Redis immediately via dual-write
        create_resp = client.post(
            "/links",
            headers=headers,
            json={"workspace_id": ws_id, "name": code, "destination_url": "https://first.example.com"},
        )
        assert create_resp.status_code == 201
        link_id = create_resp.json()["id"]
        assert get_cached_link(code) == (link_id, "https://first.example.com", False)

        # Fail if redirect falls back to Postgres on a warm cache hit
        monkeypatch.setattr(
            redirect_mod,
            "_load_link_from_db",
            lambda _c: (_ for _ in ()).throw(AssertionError("Should have hit Redis cache")),
        )

        r1 = client.get(f"/{code}", headers={"X-Forwarded-For": "198.51.100.77"}, follow_redirects=False)
        assert r1.status_code == 302
        assert r1.headers["location"] == "https://first.example.com"

        # 2. Update dual-writes new destination immediately (no stale cache)
        patch_resp = client.patch(
            f"/links/{link_id}",
            headers=headers,
            json={"destination_url": "https://second.example.com"},
        )
        assert patch_resp.status_code == 200
        assert get_cached_link(code) == (link_id, "https://second.example.com", False)

        r2 = client.get(f"/{code}", headers={"X-Forwarded-For": "198.51.100.77"}, follow_redirects=False)
        assert r2.status_code == 302
        assert r2.headers["location"] == "https://second.example.com"

        # 3. Delete dual-writes deleted=True -> immediate 410 from cache
        del_resp = client.delete(f"/links/{link_id}", headers=headers)
        assert del_resp.status_code == 204
        assert get_cached_link(code) == (link_id, "https://second.example.com", True)

        r3 = client.get(f"/{code}", headers={"X-Forwarded-For": "198.51.100.77"}, follow_redirects=False)
        assert r3.status_code == 410

        # 4. Restore dual-writes deleted=False -> immediate 302 again
        res_resp = client.post(f"/links/{link_id}/restore", headers=headers)
        assert res_resp.status_code == 200
        assert get_cached_link(code) == (link_id, "https://second.example.com", False)

        r4 = client.get(f"/{code}", headers={"X-Forwarded-For": "198.51.100.77"}, follow_redirects=False)
        assert r4.status_code == 302
        assert r4.headers["location"] == "https://second.example.com"
    finally:
        redis_client.delete(f"link:{code}")
        keys = redis_client.keys("rate_limits:redirect:{198.51.100.77}:*")
        if keys:
            redis_client.delete(*keys)
        engine.dispose()
        db_file = Path(engine.url.database) if engine.url.database else TEST_DB
        if db_file.exists():
            db_file.unlink()


def test_t8_7_short_code_case_sensitivity_rule(monkeypatch):
    """T8.7: Short codes are strictly case-sensitive; wrong-case lookups return 404 and are not cached."""
    ws_id, token = _seed_admin_and_workspace()
    headers = {"Authorization": f"Bearer {token}"}
    cached_writes: list[str] = []

    monkeypatch.setattr(links_mod, "create_qr", lambda _code: b"")
    monkeypatch.setattr(links_mod, "cache_link_out", lambda out, **_kw: cached_writes.append(out.code))
    monkeypatch.setattr(links_mod, "cache_link", lambda **kw: cached_writes.append(kw["code"]))
    monkeypatch.setattr(redirect_mod, "get_cached_link_entry", lambda _code: None)
    monkeypatch.setattr(redirect_mod, "cache_link", lambda **kw: cached_writes.append(kw["code"]))
    monkeypatch.setattr(redirect_mod, "check_redirect_rate_limit", lambda *_a, **_kw: None)
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: True)

    client = TestClient(app)
    try:
        r_lower = client.post(
            "/links",
            headers=headers,
            json={"workspace_id": ws_id, "name": "diwali-mix", "destination_url": "https://open.spotify.com/playlist/1"},
        )
        assert r_lower.status_code == 201
        lower_id = r_lower.json()["id"]

        # Exact-case duplicate returns 409
        r_dup = client.post(
            "/links",
            headers=headers,
            json={"workspace_id": ws_id, "name": "diwali-mix", "destination_url": "https://example.com"},
        )
        assert r_dup.status_code == 409

        # Exact case redirects with 302; wrong case returns 404 and does not write cache
        cached_writes.clear()
        ok = client.get("/diwali-mix", follow_redirects=False)
        assert ok.status_code == 302
        assert ok.headers["location"] == "https://open.spotify.com/playlist/1"
        assert cached_writes == ["diwali-mix"]

        cached_writes.clear()
        miss = client.get("/DIWALI-MIX", follow_redirects=False)
        assert miss.status_code == 404
        assert cached_writes == []

        # Deleting lowercase link yields 410 for /diwali-mix, still 404 for /DIWALI-MIX
        assert client.delete(f"/links/{lower_id}", headers=headers).status_code == 204
        assert client.get("/diwali-mix", follow_redirects=False).status_code == 410
        assert client.get("/DIWALI-MIX", follow_redirects=False).status_code == 404

        # Distinct casing is allowed as a separate code under the case-sensitive rule
        r_upper = client.post(
            "/links",
            headers=headers,
            json={"workspace_id": ws_id, "name": "DIWALI-MIX", "destination_url": "https://example.com/upper"},
        )
        assert r_upper.status_code == 201
        r_upper_get = client.get("/DIWALI-MIX", follow_redirects=False)
        assert r_upper_get.status_code == 302
        assert r_upper_get.headers["location"] == "https://example.com/upper"
    finally:
        engine.dispose()
        db_file = Path(engine.url.database) if engine.url.database else TEST_DB
        if db_file.exists():
            db_file.unlink()
