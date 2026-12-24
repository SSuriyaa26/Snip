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

import app.email_worker as email_worker_mod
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
    def _record_smtp(*, to: str, subject: str, body: str, timeout=None) -> str:
        sent_emails.append({"to": to, "subject": subject, "body": body})
        return "250 OK"

    monkeypatch.setattr(share_worker_mod, "publish_email_event", lambda _e, **_kw: False)
    monkeypatch.setattr(email_worker_mod, "send_email_with_response", _record_smtp)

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
            return SimpleNamespace(method=SimpleNamespace(message_count=len(broker.queues.setdefault(queue, deque()))))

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
        assert "/promo26" in sent_emails[0]["subject"]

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

        def _flaky_email(*, to: str, subject: str, body: str, timeout=None) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("SMTP temporarily down")
            sent_emails.append({"to": to, "subject": subject, "body": body})
            return "250 OK"

        monkeypatch.setattr(share_worker_mod, "publish_email_event", lambda _e, **_kw: False)
        monkeypatch.setattr(email_worker_mod, "send_email_with_response", _flaky_email)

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
        assert published[0][0] == "links.shared.retry.10s"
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
    def _record_smtp(*, to: str, subject: str, body: str, timeout=None) -> str:
        sent_emails.append({"to": to, "subject": subject, "body": body})
        return "250 OK"

    monkeypatch.setattr(share_worker_mod, "publish_email_event", lambda _e, **_kw: False)
    monkeypatch.setattr(email_worker_mod, "send_email_with_response", _record_smtp)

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


def test_same_idempotency_key_does_not_collide_across_links_users_or_tenants(monkeypatch):
    ctx = _seed_share_context()
    sent_emails: list[dict] = []
    monkeypatch.setattr(links_shares_mod, "publish_share_event", lambda _e: False)
    monkeypatch.setattr(share_worker_mod, "publish_email_event", lambda _e, **_kw: False)
    monkeypatch.setattr(
        email_worker_mod,
        "send_email_with_response",
        lambda *, to, subject, body, timeout=None: sent_emails.append({"to": to, "subject": subject}) or "250 OK",
    )

    with SessionLocal() as db:
        admin = db.get(User, ctx["admin_id"])
        ws_id = db.get(Link, ctx["link_id"]).workspace_id
        second_link = Link(
            workspace_id=ws_id,
            created_by=admin.id,
            code="promo27",
            title="Promo 2027",
            destination_url="https://example.com/promo27",
        )
        db.add(second_link)

        other_tenant = Tenant(name="OtherCo", domain="other.test")
        db.add(other_tenant)
        db.flush()
        other_admin = User(
            tenant_id=other_tenant.id,
            name="Other Admin",
            email="admin@other.test",
            role="admin",
            status="active",
        )
        other_tenant_viewer = User(
            tenant_id=other_tenant.id,
            name="Tenant B Viewer",
            email="viewer@other.test",
            role="viewer",
            status="active",
        )
        db.add_all([other_admin, other_tenant_viewer])
        db.flush()
        other_ws = Workspace(tenant_id=other_tenant.id, name="OtherWS", created_by=other_admin.id)
        db.add(other_ws)
        db.flush()
        other_link = Link(
            workspace_id=other_ws.id,
            created_by=other_admin.id,
            code="other1",
            title="Other Promo",
            destination_url="https://other.test/promo",
        )
        db.add(other_link)
        db.commit()
        second_link_id = second_link.id
        other_admin_token = create_token(other_admin.id)
        other_tenant_viewer_id = other_tenant_viewer.id
        other_link_id = other_link.id

    client = TestClient(app)
    shared_key = "share-1"
    try:
        admin_headers = {"Authorization": f"Bearer {ctx['admin_token']}", "Idempotency-Key": shared_key}
        other_headers = {"Authorization": f"Bearer {other_admin_token}", "Idempotency-Key": shared_key}

        # Share link 1 twice with same key -> deduped to 1 notification/email/audit
        assert client.post(f"/links/{ctx['link_id']}/shares", headers=admin_headers, json={"user_id": ctx["viewer_id"]}).status_code == 200
        assert client.post(f"/links/{ctx['link_id']}/shares", headers=admin_headers, json={"user_id": ctx["viewer_id"]}).status_code == 200

        # Share link 2 with the exact same key -> must NOT collide with link 1
        assert client.post(f"/links/{second_link_id}/shares", headers=admin_headers, json={"user_id": ctx["viewer_id"]}).status_code == 200

        # Tenant B shares its link with the exact same key -> must NOT collide with Tenant A
        assert client.post(f"/links/{other_link_id}/shares", headers=other_headers, json={"user_id": other_tenant_viewer_id}).status_code == 200

        assert len(sent_emails) == 3
        with SessionLocal() as db:
            assert db.query(Notification).count() == 3
            assert db.query(AuditLog).count() == 3
            assert db.query(EmailDelivery).count() == 3
    finally:
        _cleanup()


def test_share_email_routes_through_email_send_with_retry_payload(monkeypatch):
    ctx = _seed_share_context()
    published_emails: list[tuple[dict, str, int]] = []
    direct_sends: list[dict] = []

    def _fake_publish(email_event: dict, *, routing_key: str = "email.send", exchange=None, attempt: int = 1) -> bool:
        published_emails.append((email_event, routing_key, attempt))
        return True

    monkeypatch.setattr(share_worker_mod, "publish_email_event", _fake_publish)
    monkeypatch.setattr(email_worker_mod, "send_email_with_response", lambda **kw: direct_sends.append(kw) or "250 OK")

    event = {
        "event_id": "share-evt-email-queue-1",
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
    try:
        res1 = process_share_event(event)
        res2 = process_share_event(event)  # duplicate delivery

        assert res1 == {"notification_created": True, "audit_created": True, "email_sent": True}
        assert res2 == {"notification_created": False, "audit_created": False, "email_sent": False}
        assert len(direct_sends) == 0
        assert len(published_emails) == 1
        email_event, routing_key, attempt = published_emails[0]
        assert routing_key == "email.link_shared"
        assert attempt == 1
        assert email_event["event_id"] == "share-evt-email-queue-1"
        assert email_event["to"] == ctx["viewer_email"]
        assert email_event["priority"] == 5

        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == "share-evt-email-queue-1").one()
            assert row.status == "queued"
            assert row.max_attempts == settings.email_max_attempts
            saved_payload = json.loads(row.payload_json)
            assert "body" in saved_payload
            assert "to" not in saved_payload
            assert row.recipient_email == ctx["viewer_email"]
            assert db.query(Notification).count() == 1
            assert db.query(AuditLog).count() == 1

            # Simulate a row left in pending_dispatch after a worker crash before publish
            row.status = "pending_dispatch"
            db.commit()

        res3 = process_share_event(event)
        assert res3 == {"notification_created": False, "audit_created": False, "email_sent": True}
        assert len(published_emails) == 2
        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == "share-evt-email-queue-1").one()
            assert row.status == "queued"
    finally:
        _cleanup()


def test_share_event_backoff_10s_1m_10m_then_dlq(monkeypatch):
    ctx = _seed_share_context()
    declared: dict[str, dict] = {}

    class _FakeCh:
        def __init__(self):
            self.published: list[tuple[str, object, bytes]] = []
            self.acked: list[int] = []
            self.nacked: list[tuple[int, bool]] = []

        def queue_declare(self, queue: str, durable: bool = True, arguments: dict | None = None):
            assert durable is True
            declared[queue] = dict(arguments or {})

        def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False):
            self.published.append((routing_key, properties, body))

        def basic_ack(self, delivery_tag):
            self.acked.append(delivery_tag)

        def basic_nack(self, delivery_tag, requeue=False):
            self.nacked.append((delivery_tag, requeue))

    ch = _FakeCh()
    share_queue_mod.declare_share_queues(ch)

    assert declared[settings.share_events_queue_name]["x-dead-letter-routing-key"] == settings.share_events_dlq_name
    assert declared["links.shared.retry.10s"]["x-message-ttl"] == 10_000
    assert declared["links.shared.retry.1m"]["x-message-ttl"] == 60_000
    assert declared["links.shared.retry.10m"]["x-message-ttl"] == 600_000
    for rq in ("links.shared.retry.10s", "links.shared.retry.1m", "links.shared.retry.10m"):
        assert declared[rq]["x-dead-letter-routing-key"] == settings.share_events_queue_name

    monkeypatch.setattr(
        share_worker_mod,
        "process_share_event",
        lambda _e: (_ for _ in ()).throw(RuntimeError("transient failure")),
    )
    body = json.dumps({"event_id": "share-backoff-1", "type": "link_shared"}).encode()
    try:
        # Attempts 1, 2, 3 route to 10s, 1m, 10m retry queues
        r1 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=1), SimpleNamespace(headers={"x-attempt": 1}), body)
        r2 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=2), ch.published[0][1], body)
        r3 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=3), ch.published[1][1], body)
        assert [r1, r2, r3] == ["retried", "retried", "retried"]
        assert [p[0] for p in ch.published] == [
            "links.shared.retry.10s",
            "links.shared.retry.1m",
            "links.shared.retry.10m",
        ]
        assert [p[1].headers["x-attempt"] for p in ch.published] == [2, 3, 4]
        assert ch.acked == [1, 2, 3]

        # Attempt 4 dead-letters to links.shared.dlq
        r4 = handle_share_delivery(ch, SimpleNamespace(delivery_tag=4), ch.published[2][1], body)
        assert r4 == "dead_lettered"
        assert ch.nacked == [(4, False)]
    finally:
        _cleanup()
