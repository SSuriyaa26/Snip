import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

TEST_DB = Path("test_rate_limit.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.rate_limit as rate_limit_mod
import app.routers.redirect as redirect_mod
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Click, Link, Tenant, User, Workspace
from app.rate_limit import get_redis


def _seed_link() -> str:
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
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code="testrl",
            destination_url="https://example.com",
        )
        db.add(link)
        db.commit()
        return link.code


def _cleanup(redis_client, code: str, *ips: str) -> None:
    redis_client.delete(f"link:{code}")
    for ip in ips:
        keys = redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*")
        if keys:
            redis_client.delete(*keys)
    engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()


def test_redirect_sliding_window_rate_limit_via_redis(monkeypatch):
    monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: False)
    code = _seed_link()
    redis_client = get_redis()
    redis_client.ping()

    ip1 = "198.51.100.10"
    ip2 = "198.51.100.20"
    redis_client.delete(f"link:{code}")
    for ip in (ip1, ip2):
        keys = redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*")
        if keys:
            redis_client.delete(*keys)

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
    code = _seed_link()
    redis_client = get_redis()
    redis_client.ping()

    ip = "198.51.100.30"
    bucket = 30_000_000
    prev_key = f"rate_limits:redirect:{{{ip}}}:{bucket - 1}"
    curr_key = f"rate_limits:redirect:{{{ip}}}:{bucket}"
    redis_client.delete(f"link:{code}", prev_key, curr_key)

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
