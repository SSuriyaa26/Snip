"""Tests for invite/auth email RabbitMQ topology, 10s/1m/10m retries, email.dlq, and exact-once Retry."""

from collections import deque
import json
import os
import smtplib
import time
from pathlib import Path
from types import SimpleNamespace

import pika
from fastapi.testclient import TestClient

TEST_DB = Path("test_email_dlq.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.email_queue as email_queue_mod
import app.email_worker as email_worker_mod
import app.routers.emails as emails_router_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.email_queue import declare_email_topology, retry_queue_name
from app.email_worker import handle_email_delivery
from app.main import app
from app.models import EmailDelivery, Tenant, User
from app.security import create_token


def _seed_admin() -> tuple[str, int]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="Acme Retail", domain="acme.in")
        db.add(tenant)
        db.flush()
        admin = User(
            tenant_id=tenant.id,
            name="Priya Raman",
            email="priya@acme.in",
            role="admin",
            status="active",
        )
        db.add(admin)
        db.commit()
        return create_token(admin.id), tenant.id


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


class _InMemoryEmailBroker:
    def __init__(self):
        self.exchanges: dict[str, dict] = {}
        self.queues: dict[str, deque[tuple[object, bytes]]] = {}
        self.queue_args: dict[str, dict] = {}
        self.bindings: list[tuple[str, str, str]] = []
        self.prefetch_counts: list[int] = []
        self.next_tag = 1

    def channel(self):
        return _InMemoryEmailChannel(self)


class _InMemoryEmailChannel:
    def __init__(self, broker: _InMemoryEmailBroker):
        self.broker = broker
        self.in_flight: dict[int, tuple[str, object, bytes]] = {}
        self.published: list[tuple[str, str, object, bytes]] = []

    def exchange_declare(self, exchange: str, exchange_type: str = "topic", durable: bool = True):
        self.broker.exchanges[exchange] = {"type": exchange_type, "durable": durable}

    def queue_declare(self, queue: str, durable: bool = True, arguments: dict | None = None, passive: bool = False):
        if not passive and queue not in self.broker.queues:
            self.broker.queues[queue] = deque()
        if arguments is not None:
            self.broker.queue_args[queue] = dict(arguments)
        return SimpleNamespace(method=SimpleNamespace(message_count=len(self.broker.queues.get(queue, ()))))

    def queue_bind(self, queue: str, exchange: str, routing_key: str):
        self.broker.bindings.append((queue, exchange, routing_key))

    def basic_qos(self, prefetch_count: int = 0, **_kwargs):
        self.broker.prefetch_counts.append(prefetch_count)

    def basic_publish(self, *, exchange: str, routing_key: str, body: bytes, properties, mandatory: bool = False):
        self.published.append((exchange, routing_key, properties, body))
        target_q = routing_key if exchange == "" else settings.email_queue_name
        q = self.broker.queues.setdefault(target_q, deque())
        q.append((properties, body))
        # Simulate RabbitMQ x-max-priority ordering when x-max-priority is configured on the queue
        if "x-max-priority" in self.broker.queue_args.get(target_q, {}):
            ordered = sorted(q, key=lambda item: getattr(item[0], "priority", 0) or 0, reverse=True)
            self.broker.queues[target_q] = deque(ordered)

    def consume(self, queue: str, **_kwargs):
        q = self.broker.queues[queue]
        while q:
            props, body = q.popleft()
            tag = self.broker.next_tag
            self.broker.next_tag += 1
            self.in_flight[tag] = (queue, props, body)
            yield SimpleNamespace(delivery_tag=tag), props, body
        yield None, None, b""

    def pop_deliver(self, queue: str):
        q = self.broker.queues[queue]
        props, body = q.popleft()
        tag = self.broker.next_tag
        self.broker.next_tag += 1
        self.in_flight[tag] = (queue, props, body)
        return SimpleNamespace(delivery_tag=tag), props, body

    def basic_ack(self, delivery_tag: int):
        self.in_flight.pop(delivery_tag, None)

    def basic_nack(self, delivery_tag: int, requeue: bool = False):
        item = self.in_flight.pop(delivery_tag, None)
        if item is None:
            return
        queue, props, body = item
        if requeue:
            self.broker.queues[queue].appendleft((props, body))
        else:
            dlq = self.broker.queue_args.get(queue, {}).get("x-dead-letter-routing-key")
            if dlq:
                self.broker.queues.setdefault(dlq, deque()).append((props, body))


def test_invite_email_retries_10s_1m_10m_fails_to_dlq_and_retry_delivers_once(monkeypatch):
    admin_token, _ = _seed_admin()
    headers = {"Authorization": f"Bearer {admin_token}"}
    broker = _InMemoryEmailBroker()
    ch = broker.channel()
    declare_email_topology(ch)

    # Verify RabbitMQ topology declarations match 10s, 1m, 10m TTLs and email.dlq
    assert broker.exchanges[settings.email_exchange_name]["type"] == "topic"
    assert broker.queue_args[settings.email_queue_name]["x-dead-letter-routing-key"] == settings.email_dlq_name
    assert broker.queue_args["email.retry.10s"]["x-message-ttl"] == 10_000
    assert broker.queue_args["email.retry.1m"]["x-message-ttl"] == 60_000
    assert broker.queue_args["email.retry.10m"]["x-message-ttl"] == 600_000
    for rqueue in ("email.retry.10s", "email.retry.1m", "email.retry.10m"):
        assert broker.queue_args[rqueue]["x-dead-letter-routing-key"] == settings.email_queue_name

    # Wire publish_email_event & retry_email_event to our in-memory broker
    monkeypatch.setattr(
        email_worker_mod,
        "publish_email_event",
        lambda event, *, routing_key="email.send", exchange=None, attempt=1: (
            ch.basic_publish(
                exchange=settings.email_exchange_name if exchange is None else exchange,
                routing_key=routing_key,
                body=json.dumps(event, separators=(",", ":")).encode("utf-8"),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=pika.DeliveryMode.Persistent,
                    priority=int(event.get("priority", 5)),
                    message_id=event["event_id"],
                    headers={"x-attempt": attempt},
                ),
            )
            or True
        ),
    )

    def _fake_retry_email_event(event: dict) -> bool:
        dlq = broker.queues[settings.email_dlq_name]
        broker.queues[settings.email_dlq_name] = deque(
            (p, b) for p, b in dlq if json.loads(b).get("event_id") != event["event_id"]
        )
        ch.basic_publish(
            exchange="",
            routing_key=settings.email_queue_name,
            body=json.dumps(event, separators=(",", ":")).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=pika.DeliveryMode.Persistent,
                priority=int(event.get("priority", 5)),
                message_id=event["event_id"],
                headers={"x-attempt": 1},
            ),
        )
        return True

    monkeypatch.setattr(emails_router_mod, "retry_email_event", _fake_retry_email_event)

    # Simulate Mailpit stopped
    mailpit_running = False
    sent_emails: list[dict] = []

    def _smtp_send(*, to: str, subject: str, body: str, timeout=None) -> str:
        if not mailpit_running:
            raise ConnectionRefusedError("Connection refused")
        sent_emails.append({"to": to, "subject": subject, "body": body})
        return "250 OK"

    monkeypatch.setattr(email_worker_mod, "send_email_with_response", _smtp_send)

    client = TestClient(app)
    try:
        resp = client.post(
            "/users",
            headers=headers,
            json={"name": "Meena S", "email": "meena@acme.in", "role": "member"},
        )
        assert resp.status_code == 201
        initial_temp_password = resp.json()["temporary_password"]
        assert len(broker.queues[settings.email_queue_name]) == 1

        # Secret invite body must never be persisted in Postgres, even while queued/retrying/failed
        with SessionLocal() as db:
            queued_row = db.query(EmailDelivery).filter(EmailDelivery.recipient_email == "meena@acme.in").one()
            assert queued_row.payload_json is None

        # Attempt 1 fails -> routed to email.retry.10s
        m1, p1, b1 = ch.pop_deliver(settings.email_queue_name)
        assert handle_email_delivery(ch, m1, p1, b1) == "retried"
        assert len(broker.queues["email.retry.10s"]) == 1
        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.recipient_email == "meena@acme.in").one()
            email_id = row.id
            assert row.template == "invite"
            assert row.status == "retrying"
            assert row.attempts == 1
            assert row.last_smtp_response == "Connection refused"
            assert row.payload_json is None
            assert 5 <= (row.next_retry_at.replace(tzinfo=None) - row.created_at.replace(tzinfo=None)).total_seconds() <= 20

        # Cannot manually Retry while already retrying in the backoff queues
        assert client.post(f"/emails/{email_id}/retry", headers=headers).status_code == 409

        # Simulate 10s TTL expiry returning message to email.send -> Attempt 2 -> email.retry.1m
        broker.queues[settings.email_queue_name].append(broker.queues["email.retry.10s"].popleft())
        m2, p2, b2 = ch.pop_deliver(settings.email_queue_name)
        assert p2.headers["x-attempt"] == 2
        assert handle_email_delivery(ch, m2, p2, b2) == "retried"
        assert len(broker.queues["email.retry.1m"]) == 1

        # Simulate 1m TTL expiry -> Attempt 3 -> email.retry.10m
        broker.queues[settings.email_queue_name].append(broker.queues["email.retry.1m"].popleft())
        m3, p3, b3 = ch.pop_deliver(settings.email_queue_name)
        assert p3.headers["x-attempt"] == 3
        assert handle_email_delivery(ch, m3, p3, b3) == "retried"
        assert len(broker.queues["email.retry.10m"]) == 1

        # Simulate 10m TTL expiry -> Attempt 4 -> dead-lettered to email.dlq and marked Failed
        broker.queues[settings.email_queue_name].append(broker.queues["email.retry.10m"].popleft())
        m4, p4, b4 = ch.pop_deliver(settings.email_queue_name)
        assert p4.headers["x-attempt"] == 4
        assert handle_email_delivery(ch, m4, p4, b4) == "dead_lettered"

        assert len(broker.queues[settings.email_queue_name]) == 0
        assert len(broker.queues[settings.email_dlq_name]) == 1
        assert len(sent_emails) == 0

        # Admin Email log reports Failed
        log_resp = client.get("/emails", headers=headers)
        assert log_resp.status_code == 200
        log_data = log_resp.json()
        assert log_data["failed_count"] == 1
        assert log_data["items"][0]["status"] == "failed"
        assert log_data["items"][0]["attempts"] == 4

        # Mailpit restarts -> Admin clicks Retry -> delivered exactly once
        mailpit_running = True
        retry_resp = client.post(f"/emails/{email_id}/retry", headers=headers)
        assert retry_resp.status_code == 200
        assert retry_resp.json()["attempts"] == 0
        assert len(broker.queues[settings.email_dlq_name]) == 0
        assert len(broker.queues[settings.email_queue_name]) == 1

        m5, p5, b5 = ch.pop_deliver(settings.email_queue_name)
        assert handle_email_delivery(ch, m5, p5, b5) == "sent"
        assert len(sent_emails) == 1
        assert sent_emails[0]["to"] == "meena@acme.in"
        # Retry re-mints fresh credentials instead of replaying the old stored secret
        assert initial_temp_password not in sent_emails[0]["body"]
        assert "Temporary password:" in sent_emails[0]["body"]
        assert "/auth/invite/accept?token=" in sent_emails[0]["body"]

        # Duplicate Retry click returns 409 and duplicate queue delivery sends nothing
        assert client.post(f"/emails/{email_id}/retry", headers=headers).status_code == 409
        assert handle_email_delivery(ch, SimpleNamespace(delivery_tag=999), p5, b5) == "already_sent"
        assert len(sent_emails) == 1

        final_log = client.get("/emails", headers=headers).json()
        assert final_log["failed_count"] == 0
        assert final_log["sent_24h"] == 1
        assert final_log["items"][0]["status"] == "sent"
        with SessionLocal() as db:
            sent_row = db.get(EmailDelivery, email_id)
            assert sent_row.payload_json is None
    finally:
        _cleanup()


def test_550_mailbox_unavailable_goes_straight_to_email_dlq(monkeypatch):
    _seed_admin()
    broker = _InMemoryEmailBroker()
    ch = broker.channel()
    declare_email_topology(ch)

    def _smtp_550(*, to: str, subject: str, body: str, timeout=None) -> str:
        raise smtplib.SMTPRecipientsRefused({to: (550, b"Mailbox unavailable")})

    monkeypatch.setattr(email_worker_mod, "send_email_with_response", _smtp_550)

    event = {
        "event_id": "evt-550-test",
        "type": "user.invited",
        "tenant_id": 1,
        "template": "invite",
        "to": "kavya@acme.in",
        "subject": "Invite",
        "body": "Welcome",
        "priority": 5,
    }
    ch.basic_publish(
        exchange="",
        routing_key=settings.email_queue_name,
        body=json.dumps(event).encode("utf-8"),
        properties=pika.BasicProperties(message_id="evt-550-test", headers={"x-attempt": 1}),
    )
    m1, p1, b1 = ch.pop_deliver(settings.email_queue_name)
    try:
        assert handle_email_delivery(ch, m1, p1, b1) == "dead_lettered"
        assert len(broker.queues[settings.email_dlq_name]) == 1
        assert len(broker.queues[retry_queue_name(10)]) == 0
        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == "evt-550-test").one()
            assert row.status == "failed"
            assert row.attempts == 1
            assert row.max_attempts == 1
            assert "550" in row.last_smtp_response
            assert row.payload_json is None
    finally:
        _cleanup()


def test_500_digests_queued_then_otp_delivered_first(monkeypatch):
    _seed_admin()
    broker = _InMemoryEmailBroker()
    ch = broker.channel()
    declare_email_topology(ch)
    assert broker.queue_args[settings.email_queue_name]["x-max-priority"] == 10

    monkeypatch.setattr(
        email_worker_mod,
        "publish_email_event",
        lambda event, *, routing_key="email.send", exchange=None, attempt=1: (
            ch.basic_publish(
                exchange=settings.email_exchange_name if exchange is None else exchange,
                routing_key=routing_key,
                body=json.dumps(event, separators=(",", ":")).encode("utf-8"),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=pika.DeliveryMode.Persistent,
                    priority=int(event.get("priority", 5)),
                    message_id=event["event_id"],
                    headers={"x-attempt": attempt},
                ),
            )
            or True
        ),
    )

    class _FakeBlockingConn:
        is_closed = False

        def channel(self):
            return ch

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(email_worker_mod.pika, "BlockingConnection", lambda _params: _FakeBlockingConn())

    delivered_order: list[tuple[str, str]] = []

    def _record_send(*, to: str, subject: str, body: str, timeout=None) -> str:
        delivered_order.append((to, subject))
        return "250 OK"

    monkeypatch.setattr(email_worker_mod, "send_email_with_response", _record_send)

    # 1. Queue 500 low-priority digest emails (priority=1)
    with SessionLocal() as db:
        for i in range(500):
            event, rk = email_worker_mod.enqueue_email(
                db,
                tenant_id=1,
                template="digest",
                to=f"digest-{i}@acme.in",
                subject=f"Weekly digest #{i}",
                body="Digest summary",
                priority=1,
                routing_key="email.digest",
            )
            email_worker_mod.publish_email_event(event, routing_key=rk)
        db.commit()

    # 2. Request an OTP login email afterwards (priority=9) via POST /auth/login/code/request
    client = TestClient(app)
    try:
        resp = client.post("/auth/login/code/request", json={"email": "priya@acme.in"})
        assert resp.status_code == 200
        assert len(broker.queues[settings.email_queue_name]) == 501
        assert broker.queues[settings.email_queue_name][0][0].priority == 9

        # 3. Run email worker consumer with prefetch_count=1
        email_worker_mod.consume_emails(once=True)

        assert broker.prefetch_counts == [1]
        assert len(delivered_order) == 501
        # OTP email is delivered FIRST, before all 500 queued digest emails
        assert delivered_order[0][0] == "priya@acme.in"
        assert "is your Snip code" in delivered_order[0][1]
        assert all(to.startswith("digest-") for to, _ in delivered_order[1:])
        with SessionLocal() as db:
            otp_row = db.query(EmailDelivery).filter(EmailDelivery.template == "otp").one()
            assert otp_row.payload_json is None
    finally:
        _cleanup()
