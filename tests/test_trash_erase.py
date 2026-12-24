"""Tests for 30-day delayed Trash erasure (snip.delay -> trash.erase) and restore safety."""

from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pika
from fastapi.testclient import TestClient

TEST_DB = Path("test_trash_erase.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.routers.links as links_router_mod
import app.trash_queue as trash_queue_mod
import app.trash_worker as trash_worker_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Click, Link, LinkShare, Tenant, User, Workspace
from app.security import create_token
from app.trash_queue import declare_trash_queues
from app.trash_worker import consume_trash_erase, handle_trash_delivery


def _seed_link() -> tuple[str, int, int]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="TrashTest", domain="trash.in")
        db.add(tenant)
        db.flush()
        admin = User(tenant_id=tenant.id, name="Arun", email="arun@trash.in", role="admin", status="active")
        viewer = User(tenant_id=tenant.id, name="Leela", email="leela@trash.in", role="viewer", status="active")
        db.add_all([admin, viewer])
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Campaigns", created_by=admin.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=admin.id,
            code="dw25",
            title="Diwali 2025",
            destination_url="https://acme.in/dw25",
        )
        db.add(link)
        db.flush()
        db.add(LinkShare(link_id=link.id, user_id=viewer.id))
        db.add(
            Click(
                event_id="trash-click-1",
                link_id=link.id,
                timestamp=datetime.now(timezone.utc),
                referrer="https://acme.in",
                ip_hash="a" * 64,
            )
        )
        db.commit()
        return create_token(admin.id), link.id, viewer.id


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


class _InMemoryTrashBroker:
    def __init__(self):
        self.queues: dict[str, deque[tuple[object, bytes]]] = {}
        self.queue_args: dict[str, dict] = {}
        self.next_tag = 1

    def channel(self):
        return _InMemoryTrashChannel(self)

    def expire_delay_queue(self):
        """Simulate 30-day TTL expiry moving messages from snip.delay -> trash.erase."""
        delay_q = self.queues.setdefault(settings.trash_delay_queue_name, deque())
        target = self.queue_args[settings.trash_delay_queue_name]["x-dead-letter-routing-key"]
        while delay_q:
            self.queues.setdefault(target, deque()).append(delay_q.popleft())


class _InMemoryTrashChannel:
    def __init__(self, broker: _InMemoryTrashBroker):
        self.broker = broker
        self.in_flight: dict[int, tuple[str, object, bytes]] = {}

    def queue_declare(self, queue: str, durable: bool = True, arguments: dict | None = None, passive: bool = False):
        if not passive and queue not in self.broker.queues:
            self.broker.queues[queue] = deque()
        if arguments is not None:
            self.broker.queue_args[queue] = dict(arguments)
        return SimpleNamespace(method=SimpleNamespace(message_count=len(self.broker.queues.get(queue, ()))))

    def basic_qos(self, **_kwargs):
        pass

    def basic_publish(self, *, exchange: str, routing_key: str, body: bytes, properties, mandatory: bool = False):
        self.broker.queues.setdefault(routing_key, deque()).append((properties, body))

    def consume(self, queue: str, **_kwargs):
        q = self.broker.queues.setdefault(queue, deque())
        while q:
            props, body = q.popleft()
            tag = self.broker.next_tag
            self.broker.next_tag += 1
            self.in_flight[tag] = (queue, props, body)
            yield SimpleNamespace(delivery_tag=tag), props, body
        yield None, None, b""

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


def _wire_broker(monkeypatch, broker: _InMemoryTrashBroker):
    ch = broker.channel()
    declare_trash_queues(ch)

    class _FakeBlockingConn:
        is_closed = False

        def channel(self):
            return broker.channel()

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(trash_worker_mod.pika, "BlockingConnection", lambda _params: _FakeBlockingConn())
    monkeypatch.setattr(trash_worker_mod, "delete_cached_link", lambda _code: None)
    monkeypatch.setattr(trash_worker_mod, "_delete_qr_object", lambda _code: None)
    monkeypatch.setattr(links_router_mod, "cache_link", lambda **_kw: None)

    def _publish(link_id: int, deleted_at: datetime, delete_version: int | None = None) -> bool:
        body_dict = {
            "event_id": f"trash-{link_id}-{delete_version}-{deleted_at.timestamp()}",
            "link_id": link_id,
            "deleted_at": deleted_at.isoformat(),
        }
        if delete_version is not None:
            body_dict["delete_version"] = delete_version
        payload = json.dumps(body_dict).encode("utf-8")
        ch.basic_publish(
            exchange="",
            routing_key=settings.trash_delay_queue_name,
            body=payload,
            properties=pika.BasicProperties(delivery_mode=pika.DeliveryMode.Persistent),
        )
        return True

    monkeypatch.setattr(links_router_mod, "publish_trash_delay", _publish)
    return ch


def test_trashed_link_is_hard_deleted_after_30_day_delay(monkeypatch):
    token, link_id, _ = _seed_link()
    headers = {"Authorization": f"Bearer {token}"}
    broker = _InMemoryTrashBroker()
    _wire_broker(monkeypatch, broker)

    assert broker.queue_args[settings.trash_delay_queue_name]["x-message-ttl"] == 30 * 86_400_000
    assert broker.queue_args[settings.trash_delay_queue_name]["x-dead-letter-routing-key"] == settings.trash_erase_queue_name

    client = TestClient(app)
    try:
        resp = client.delete(f"/links/{link_id}", headers=headers)
        assert resp.status_code == 204
        assert len(broker.queues[settings.trash_delay_queue_name]) == 1

        # Before 30 days: link is still in DB (soft-deleted)
        with SessionLocal() as db:
            link = db.get(Link, link_id)
            assert link is not None
            assert link.deleted_at is not None

        # After 30 days: TTL expires -> trash.erase -> worker hard-deletes link
        broker.expire_delay_queue()
        assert len(broker.queues[settings.trash_erase_queue_name]) == 1
        consume_trash_erase(once=True)

        assert len(broker.queues[settings.trash_erase_queue_name]) == 0
        assert len(broker.queues[settings.trash_erase_dlq_name]) == 0
        with SessionLocal() as db:
            assert db.get(Link, link_id) is None
            assert db.query(LinkShare).filter(LinkShare.link_id == link_id).count() == 0
            assert db.query(Click).filter(Click.link_id == link_id).count() == 0
    finally:
        _cleanup()


def test_restored_link_before_30_days_is_not_erased(monkeypatch):
    token, link_id, _ = _seed_link()
    headers = {"Authorization": f"Bearer {token}"}
    broker = _InMemoryTrashBroker()
    _wire_broker(monkeypatch, broker)

    client = TestClient(app)
    try:
        assert client.delete(f"/links/{link_id}", headers=headers).status_code == 204
        assert len(broker.queues[settings.trash_delay_queue_name]) == 1

        # User restores the link before 30 days expire
        restore_resp = client.post(f"/links/{link_id}/restore", headers=headers)
        assert restore_resp.status_code == 200
        assert restore_resp.json()["deleted_at"] is None

        # 30-day delayed message arrives at trash.erase -> worker skips & acks
        broker.expire_delay_queue()
        ch = broker.channel()
        props, body = broker.queues[settings.trash_erase_queue_name].popleft()
        assert handle_trash_delivery(ch, SimpleNamespace(delivery_tag=1), props, body) == "skipped_restored"

        with SessionLocal() as db:
            link = db.get(Link, link_id)
            assert link is not None
            assert link.deleted_at is None
    finally:
        _cleanup()


def test_delete_restore_delete_again_skips_older_message_only_erases_newer(monkeypatch):
    token, link_id, _ = _seed_link()
    headers = {"Authorization": f"Bearer {token}"}
    broker = _InMemoryTrashBroker()
    _wire_broker(monkeypatch, broker)

    client = TestClient(app)
    try:
        # 1st delete -> msg1
        assert client.delete(f"/links/{link_id}", headers=headers).status_code == 204
        broker.expire_delay_queue()
        msg1_props, msg1_body = broker.queues[settings.trash_erase_queue_name].popleft()

        # Restore and immediately delete again (within 1s) -> delete_version prevents stale erase
        assert client.post(f"/links/{link_id}/restore", headers=headers).status_code == 200
        assert client.delete(f"/links/{link_id}", headers=headers).status_code == 204
        broker.expire_delay_queue()
        msg2_props, msg2_body = broker.queues[settings.trash_erase_queue_name].popleft()

        ch = broker.channel()
        # Older delayed message must NOT erase the newly deleted link
        assert handle_trash_delivery(ch, SimpleNamespace(delivery_tag=1), msg1_props, msg1_body) == "skipped_newer_delete"
        with SessionLocal() as db:
            assert db.get(Link, link_id) is not None

        # Newer delayed message DOES erase it
        assert handle_trash_delivery(ch, SimpleNamespace(delivery_tag=2), msg2_props, msg2_body) == "erased"
        with SessionLocal() as db:
            assert db.get(Link, link_id) is None
    finally:
        _cleanup()


def test_ac22_live_rabbitmq_short_ttl_erases_only_unrestored_link(monkeypatch):
    import uuid
    from conftest import require_rabbitmq

    require_rabbitmq()
    suffix = uuid.uuid4().hex[:8]
    delay_q = f"snip.delay.test.{suffix}"
    erase_q = f"trash.erase.test.{suffix}"
    dlq_q = f"trash.erase.dlq.test.{suffix}"

    monkeypatch.setattr(settings, "trash_delay_queue_name", delay_q)
    monkeypatch.setattr(settings, "trash_erase_queue_name", erase_q)
    monkeypatch.setattr(settings, "trash_erase_dlq_name", dlq_q)
    monkeypatch.setattr(settings, "trash_delay_ttl_ms", 1000)
    monkeypatch.setattr(trash_worker_mod, "delete_cached_link", lambda _code: None)
    monkeypatch.setattr(trash_worker_mod, "_delete_qr_object", lambda _code: None)
    monkeypatch.setattr(links_router_mod, "cache_link", lambda **_kw: None)
    trash_queue_mod.close_thread_channel()

    token, link1_id, _ = _seed_link()
    with SessionLocal() as db:
        ws_id = db.get(Link, link1_id).workspace_id
        owner_id = db.get(Link, link1_id).created_by
        link2 = Link(workspace_id=ws_id, created_by=owner_id, code="keep2", destination_url="https://acme.in/keep2")
        db.add(link2)
        db.commit()
        link2_id = link2.id

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        assert client.delete(f"/links/{link1_id}", headers=headers).status_code == 204
        assert client.delete(f"/links/{link2_id}", headers=headers).status_code == 204
        assert client.post(f"/links/{link2_id}/restore", headers=headers).status_code == 200

        # Wait for 1s short TTL in RabbitMQ to dead-letter snip.delay -> trash.erase
        time.sleep(1.8)
        consume_trash_erase(once=True)

        with SessionLocal() as db:
            assert db.get(Link, link1_id) is None
            restored = db.get(Link, link2_id)
            assert restored is not None and restored.deleted_at is None
    finally:
        trash_queue_mod.close_thread_channel()
        conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
        try:
            ch = conn.channel()
            for q in (delay_q, erase_q, dlq_q):
                ch.queue_delete(queue=q)
        finally:
            conn.close()
        _cleanup()
