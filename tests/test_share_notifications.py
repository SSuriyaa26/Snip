"""Tests for idempotent link-share notifications, emails, audit rows, and polling endpoints."""

from collections import deque
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

TEST_DB = Path("test_share_notifications.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.routers.links_shares as links_shares_mod
import app.share_queue as share_queue_mod
import app.share_worker as share_worker_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import AuditLog, EmailDelivery, Link, Notification, Tenant, User, Workspace
from app.security import create_token
from app.share_worker import consume_share_events, handle_share_delivery, process_share_event


def _seed_share_context() -> dict:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="ShareTest", domain="share.test")
        db.add(tenant)
        db.flush()
        admin = User(
            tenant_id=tenant.id,
            name="Admin",
            email="admin@share.test",
            role="admin",
            status="active",
        )
        viewer = User(
            tenant_id=tenant.id,
            name="Maya Viewer",
            email="maya@share.test",
            role="viewer",
            status="active",
        )
        other_viewer = User(
            tenant_id=tenant.id,
            name="Other Viewer",
            email="other@share.test",
            role="viewer",
            status="active",
        )
        db.add_all([admin, viewer, other_viewer])
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Campaigns", created_by=admin.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=admin.id,
            code="promo26",
            title="Promo 2026",
            destination_url="https://example.com/promo",
        )
        db.add(link)
        db.commit()
        return {
            "tenant_id": tenant.id,
            "admin_id": admin.id,
            "admin_token": create_token(admin.id),
            "viewer_id": viewer.id,
            "viewer_email": viewer.email,
            "viewer_token": create_token(viewer.id),
            "other_viewer_token": create_token(other_viewer.id),
            "link_id": link.id,
        }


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


def test_share_link_creates_one_notification_one_email_one_audit_even_on_duplicate_delivery(monkeypatch):
    ctx = _seed_share_context()
    sent_emails: list[dict] = []
    monkeypatch.setattr(share_worker_mod, "send_link_shared_email", lambda **kw: sent_emails.append(kw))

    queued_events: list[tuple[object, bytes]] = []

    class _FakeBroker:
        def __init__(self):
            self.queues = {
                settings.share_events_queue_name: deque(),
                settings.share_events_dlq_name: deque(),
            }

    broker = _FakeBroker()

    class _FakePubChannel:
        def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False, on_publish=None):
            queued_events.append((properties, body))
            # Simulate duplicate broker delivery of the exact same share event
            broker.queues[routing_key].append((properties, body))
            broker.queues[routing_key].append((properties, body))
            if on_publish is not None:
                on_publish(1)
            share_queue_mod._on_confirm(
                SimpleNamespace(method=share_queue_mod.pika.spec.Basic.Ack(delivery_tag=1, multiple=False))
            )

    class _FakeConsumeChannel:
        def __init__(self):
            self.acked = []
            self.nacked = []

        def queue_declare(self, queue, **_kwargs):
            return SimpleNamespace(method=SimpleNamespace(message_count=len(broker.queues[queue])))

        def basic_qos(self, **_kwargs):
            pass

        def consume(self, queue, **_kwargs):
            q = broker.queues[queue]
            tag = 0
            while q:
                props, body = q.popleft()
                tag += 1
                yield SimpleNamespace(delivery_tag=tag), props, body
            yield None, None, b""

        def basic_ack(self, delivery_tag, multiple=False):
            self.acked.append(delivery_tag)

        def basic_nack(self, delivery_tag, requeue=False):
            self.nacked.append(delivery_tag)

    class _FakeBlockingConn:
        is_closed = False

        def channel(self):
            return _FakeConsumeChannel()

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(share_queue_mod, "_get_channel", lambda: _FakePubChannel())
    monkeypatch.setattr(share_worker_mod.pika, "BlockingConnection", lambda _params: _FakeBlockingConn())

    client = TestClient(app)
    try:
        admin_headers = {"Authorization": f"Bearer {ctx['admin_token']}"}
        resp = client.post(
            f"/links/{ctx['link_id']}/shares",
            headers=admin_headers,
            json={"user_id": ctx["viewer_id"]},
        )
        assert resp.status_code == 200
        assert len(queued_events) == 1
        assert len(broker.queues[settings.share_events_queue_name]) == 2

        # Consume both duplicate deliveries of the same event
        consume_share_events(once=True)

        assert len(sent_emails) == 1
        assert sent_emails[0]["to"] == ctx["viewer_email"]
        assert sent_emails[0]["link_code"] == "promo26"

        with SessionLocal() as db:
            assert db.query(Notification).filter(Notification.user_id == ctx["viewer_id"]).count() == 1
            assert db.query(AuditLog).filter(AuditLog.link_id == ctx["link_id"]).count() == 1
            assert db.query(EmailDelivery).count() == 1

        # Re-delivering the exact same payload a 3rd time still changes nothing
        props, body = queued_events[0]
        process_share_event(json.loads(body))
        assert len(sent_emails) == 1
        with SessionLocal() as db:
            assert db.query(Notification).count() == 1
            assert db.query(AuditLog).count() == 1

        # Viewer polls GET /notifications and sees 1 unread notification
        viewer_headers = {"Authorization": f"Bearer {ctx['viewer_token']}"}
        poll_resp = client.get("/notifications", headers=viewer_headers)
        assert poll_resp.status_code == 200
        poll_data = poll_resp.json()
        assert poll_data["unread_count"] == 1
        assert poll_data["total"] == 1
        notif_id = poll_data["items"][0]["id"]
        assert poll_data["items"][0]["link_id"] == ctx["link_id"]
        assert poll_data["items"][0]["read_at"] is None

        # Other viewer sees 0 notifications and cannot mark Maya's notification read
        other_headers = {"Authorization": f"Bearer {ctx['other_viewer_token']}"}
        assert client.get("/notifications", headers=other_headers).json()["total"] == 0
        assert client.post(f"/notifications/{notif_id}/read", headers=other_headers).status_code == 404

        # Maya marks notification read -> unread_count becomes 0
        read_resp = client.post(f"/notifications/{notif_id}/read", headers=viewer_headers)
        assert read_resp.status_code == 200
        assert read_resp.json()["read_at"] is not None
        assert client.get("/notifications", headers=viewer_headers).json()["unread_count"] == 0

        # Audit log contains exactly 1 link.shared row
        audit_resp = client.get(f"/audit?link_id={ctx['link_id']}", headers=admin_headers)
        assert audit_resp.status_code == 200
        assert audit_resp.json()["total"] == 1
        assert audit_resp.json()["items"][0]["action"] == "link.shared"
        assert audit_resp.json()["items"][0]["target_user_id"] == ctx["viewer_id"]
    finally:
        _cleanup()


def test_share_email_retry_on_smtp_error_still_yields_single_notif_email_and_audit(monkeypatch):
    ctx = _seed_share_context()
    try:
        attempts = 0
        sent_emails: list[dict] = []

        def _flaky_email(**kw):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("SMTP temporarily down")
            sent_emails.append(kw)

        monkeypatch.setattr(share_worker_mod, "send_link_shared_email", _flaky_email)

        event = {
            "event_id": "share-evt-retry-1",
            "type": "link_shared",
            "tenant_id": ctx["tenant_id"],
            "actor_id": ctx["admin_id"],
            "actor_name": "Admin",
            "target_user_id": ctx["viewer_id"],
            "target_email": ctx["viewer_email"],
            "target_name": "Maya Viewer",
            "link_id": ctx["link_id"],
            "link_code": "promo26",
            "link_title": "Promo 2026",
            "expires_at": None,
        }
        body = json.dumps(event).encode()

        published = []

        class _FakeCh:
            def __init__(self):
                self.acked = []
                self.nacked = []

            def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False):
                published.append((routing_key, properties, body))

            def basic_ack(self, delivery_tag):
                self.acked.append(delivery_tag)

            def basic_nack(self, delivery_tag, requeue=False):
                self.nacked.append(delivery_tag)

        ch = _FakeCh()
        # Attempt 1 fails on SMTP -> retries
        res1 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=1), SimpleNamespace(headers={"x-attempt": 1}), body)
        assert res1 == "retried"
        assert len(published) == 1
        assert published[0][1].headers["x-attempt"] == 2

        # Attempt 2 succeeds on SMTP -> processed
        res2 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=2), published[0][1], published[0][2])
        assert res2 == "processed"

        # Duplicate delivery after success -> still 1 email, 1 notification, 1 audit row
        res3 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=3), SimpleNamespace(headers={"x-attempt": 1}), body)
        assert res3 == "processed"

        assert len(sent_emails) == 1
        with SessionLocal() as db:
            assert db.query(Notification).count() == 1
            assert db.query(AuditLog).count() == 1
            assert db.query(EmailDelivery).count() == 1
    finally:
        _cleanup()


def test_share_link_local_fallback_with_idempotency_key(monkeypatch):
    ctx = _seed_share_context()
    sent_emails: list[dict] = []
    monkeypatch.setattr(links_shares_mod, "publish_share_event", lambda _e: False)
    monkeypatch.setattr(share_worker_mod, "send_link_shared_email", lambda **kw: sent_emails.append(kw))

    client = TestClient(app)
    try:
        headers = {
            "Authorization": f"Bearer {ctx['admin_token']}",
            "Idempotency-Key": "client-share-key-1",
        }
        r1 = client.post(f"/links/{ctx['link_id']}/shares", headers=headers, json={"user_id": ctx["viewer_id"]})
        r2 = client.post(f"/links/{ctx['link_id']}/shares", headers=headers, json={"user_id": ctx["viewer_id"]})
        assert r1.status_code == 200
        assert r2.status_code == 200

        assert len(sent_emails) == 1
        with SessionLocal() as db:
            assert db.query(Notification).count() == 1
            assert db.query(AuditLog).count() == 1
    finally:
        _cleanup()
