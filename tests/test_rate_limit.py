import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

TEST_DB = Path("test_rate_limit.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.rate_limit as rate_limit_mod
import app.routers.links as links_mod
import app.routers.redirect as redirect_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.link_cache import get_cached_link_entry
from app.main import app
from app.models import Click, Link, Tenant, User, Workspace
from app.rate_limit import get_redis
from app.security import create_token
from conftest import require_redis


def _seed_links(*codes: tuple[str, int | None, int | None]) -> tuple[int, str, list[int]]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="Acme", domain="acme.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Alice", email="alice@acme.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Default", created_by=user.id)
        db.add(ws)
        db.flush()
        link_ids = []
        for code, rl_link, rl_ip_link in codes:
            link = Link(
                workspace_id=ws.id,
                created_by=user.id,
                code=code,
                destination_url="https://example.com",
                rate_limit_per_link=rl_link,
                rate_limit_per_ip_per_link=rl_ip_link,
            )
            db.add(link)
            db.flush()
            link_ids.append(link.id)
        db.commit()
        return ws.id, create_token(user.id), link_ids


def _seed_link() -> str:
    _seed_links(("testrl", None, None))
    return "testrl"


def _delete_redis_keys(redis_client, codes: list[str], ips: list[str]) -> None:
    for code in codes:
        redis_client.delete(f"link:{code}")
        for pattern in (
            f"rate_limits:redirect_link:{{{code}}}:*",
            f"rate_limits:redirect_ip_link:{{*:{code}}}:*",
        ):
            keys = redis_client.keys(pattern)
            if keys:
                redis_client.delete(*keys)
    for ip in ips:
        keys = redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*")
        if keys:
            redis_client.delete(*keys)


def _cleanup(redis_client, code: str, *ips: str) -> None:
    _delete_redis_keys(redis_client, [code], list(ips))
    engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()


def test_redirect_sliding_window_rate_limit_via_redis(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: False)
    monkeypatch.setattr(settings, "redirect_ip_link_rate_limit", None)
    monkeypatch.setattr(settings, "redirect_per_link_rate_limit", None)
    code = _seed_link()

    ip1 = "198.51.100.10"
    ip2 = "198.51.100.20"
    _delete_redis_keys(redis_client, [code], [ip1, ip2])

    bucket = int(time.time()) // 60
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: bucket * 60 + 10.0)
    curr_key1 = f"rate_limits:redirect:{{{ip1}}}:{bucket}"
    curr_key2 = f"rate_limits:redirect:{{{ip2}}}:{bucket}"

    client = TestClient(app)
    try:
        for i in range(300):
            resp = client.get(f"/{code}", headers={"X-Forwarded-For": ip1}, follow_redirects=False)
            assert resp.status_code == 302, f"Expected 302 on request {i + 1}, got {resp.status_code}"

        blocked = client.get(f"/{code}", headers={"X-Forwarded-For": ip1}, follow_redirects=False)
        assert blocked.status_code == 429
        retry_after = int(blocked.headers["Retry-After"])
        assert 1 <= retry_after <= 60

        other_ip = client.get(f"/{code}", headers={"X-Forwarded-For": ip2}, follow_redirects=False)
        assert other_ip.status_code == 302

        assert redis_client.get(curr_key1) == "300"
        assert redis_client.ttl(curr_key1) > 60
        assert redis_client.get(curr_key2) == "1"

        with SessionLocal() as db:
            assert db.query(Click).count() == 301
    finally:
        _cleanup(redis_client, code, ip1, ip2)


def test_sliding_window_prevents_boundary_burst(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(settings, "redirect_ip_link_rate_limit", None)
    monkeypatch.setattr(settings, "redirect_per_link_rate_limit", None)
    code = _seed_link()

    ip = "198.51.100.30"
    bucket = 30_000_000
    prev_key = f"rate_limits:redirect:{{{ip}}}:{bucket - 1}"
    curr_key = f"rate_limits:redirect:{{{ip}}}:{bucket}"
    _delete_redis_keys(redis_client, [code], [ip])

    # Simulate 300 hits in the previous minute and 1s elapsed in the current minute:
    # weight = 59/60 -> weighted previous = 295, leaving 5 requests allowed now.
    redis_client.set(prev_key, 300, ex=120)
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: bucket * 60 + 1.0)

    client = TestClient(app)
    try:
        for i in range(5):
            resp = client.get(f"/{code}", headers={"X-Forwarded-For": ip}, follow_redirects=False)
            assert resp.status_code == 302, f"Expected 302 on request {i + 1}, got {resp.status_code}"

        blocked = client.get(f"/{code}", headers={"X-Forwarded-For": ip}, follow_redirects=False)
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
    finally:
        _cleanup(redis_client, code, ip)


def test_per_ip_per_link_rate_limit_isolated_by_link_and_ip(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: True)
    _seed_links(("rl-a", None, 3), ("rl-b", None, 3))

    ip1, ip2 = "198.51.100.41", "198.51.100.42"
    codes = ["rl-a", "rl-b"]
    _delete_redis_keys(redis_client, codes, [ip1, ip2])
    bucket = int(time.time()) // 60
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: bucket * 60 + 10.0)

    client = TestClient(app)
    try:
        for _ in range(3):
            assert client.get("/rl-a", headers={"X-Forwarded-For": ip1}, follow_redirects=False).status_code == 302

        # 4th hit from ip1 to rl-a is blocked by ip_link limit
        blocked = client.get("/rl-a", headers={"X-Forwarded-For": ip1}, follow_redirects=False)
        assert blocked.status_code == 429
        assert "ip_link" in blocked.json()["detail"]
        assert int(blocked.headers["Retry-After"]) >= 1

        # Same IP can still hit rl-b, and a different IP can still hit rl-a
        assert client.get("/rl-b", headers={"X-Forwarded-For": ip1}, follow_redirects=False).status_code == 302
        assert client.get("/rl-a", headers={"X-Forwarded-For": ip2}, follow_redirects=False).status_code == 302
    finally:
        _delete_redis_keys(redis_client, codes, [ip1, ip2])
        engine.dispose()
        if TEST_DB.exists():
            TEST_DB.unlink()


def test_per_link_rate_limit_blocks_across_ips_without_burning_other_buckets(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: True)
    _seed_links(("rl-cap", 5, 10))

    ips = [f"198.51.100.{50 + i}" for i in range(6)]
    codes = ["rl-cap"]
    _delete_redis_keys(redis_client, codes, ips)
    bucket = int(time.time()) // 60
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: bucket * 60 + 10.0)

    client = TestClient(app)
    try:
        for ip in ips[:5]:
            assert client.get("/rl-cap", headers={"X-Forwarded-For": ip}, follow_redirects=False).status_code == 302

        # 6th hit from brand-new IP is blocked by per-link limit (5/min across all IPs)
        blocked = client.get("/rl-cap", headers={"X-Forwarded-For": ips[5]}, follow_redirects=False)
        assert blocked.status_code == 429
        assert "(link limit exceeded)" in blocked.json()["detail"]

        # Atomic check: blocked request from ips[5] did NOT increment its ip or ip_link buckets
        assert redis_client.get(f"rate_limits:redirect:{{{ips[5]}}}:{bucket}") is None
        assert redis_client.get(f"rate_limits:redirect_ip_link:{{{ips[5]}:rl-cap}}:{bucket}") is None
        assert redis_client.get(f"rate_limits:redirect_link:{{rl-cap}}:{bucket}") == "5"
    finally:
        _delete_redis_keys(redis_client, codes, ips)
        engine.dispose()
        if TEST_DB.exists():
            TEST_DB.unlink()


def test_rate_limits_can_be_disabled_for_testing(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: True)
    monkeypatch.setattr(settings, "redirect_rate_limit_enabled", False)
    _seed_links(("rl-off", 1, 1))

    ip = "198.51.100.70"
    _delete_redis_keys(redis_client, ["rl-off"], [ip])
    client = TestClient(app)
    try:
        for _ in range(5):
            assert client.get("/rl-off", headers={"X-Forwarded-For": ip}, follow_redirects=False).status_code == 302
        assert redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*") == []
    finally:
        _delete_redis_keys(redis_client, ["rl-off"], [ip])
        engine.dispose()
        if TEST_DB.exists():
            TEST_DB.unlink()


def test_link_crud_sets_and_clears_rate_limit_overrides_in_cache(monkeypatch):
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(links_mod, "create_qr", lambda _code: b"")
    ws_id, token, _ = _seed_links()
    headers = {"Authorization": f"Bearer {token}"}
    code = "rl-crud-test"
    redis_client.delete(f"link:{code}")

    client = TestClient(app)
    try:
        created = client.post(
            "/links",
            headers=headers,
            json={
                "workspace_id": ws_id,
                "name": code,
                "destination_url": "https://example.com",
                "rate_limit_per_link": 100,
                "rate_limit_per_ip_per_link": 20,
            },
        )
        assert created.status_code == 201
        link_id = created.json()["id"]
        assert created.json()["rate_limit_per_link"] == 100
        assert created.json()["rate_limit_per_ip_per_link"] == 20
        assert get_cached_link_entry(code)[3:] == (100, 20)

        # Updating one field preserves the other; explicit null clears it back to global default
        patched = client.patch(
            f"/links/{link_id}",
            headers=headers,
            json={"rate_limit_per_link": None, "rate_limit_per_ip_per_link": 15},
        )
        assert patched.status_code == 200
        assert patched.json()["rate_limit_per_link"] is None
        assert patched.json()["rate_limit_per_ip_per_link"] == 15
        assert get_cached_link_entry(code)[3:] == (None, 15)
    finally:
        redis_client.delete(f"link:{code}")
        engine.dispose()
        if TEST_DB.exists():
            TEST_DB.unlink()
