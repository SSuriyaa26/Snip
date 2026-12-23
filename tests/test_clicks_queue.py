"""End-to-end test for RabbitMQ clicks.write queue and batch click writer."""

from datetime import datetime, timezone
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pika
from fastapi.testclient import TestClient

TEST_DB = Path("test_clicks_queue.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

from app.click_queue import close_thread_channel, declare_clicks_queues
from app.click_writer import consume_clicks
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Click, Link, Tenant, User, Workspace
from app.rate_limit import get_redis
from conftest import require_rabbitmq, require_redis

ROOT = Path(__file__).resolve().parents[1]


def _seed_link() -> str:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="QueueTest", domain="queue.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Tester", email="t@queue.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Default", created_by=user.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code="qtest1",
            destination_url="https://example.com",
        )
        db.add(link)
        db.commit()
        return link.code


def _queue_depth() -> int:
    conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
    try:
        ch = conn.channel()
        declare_clicks_queues(ch)
        res = ch.queue_declare(queue=settings.clicks_queue_name, passive=True)
        return res.method.message_count
    finally:
        conn.close()


def _purge_queue() -> None:
    conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
    try:
        ch = conn.channel()
        declare_clicks_queues(ch)
        ch.queue_purge(queue=settings.clicks_queue_name)
        ch.queue_purge(queue=settings.clicks_dlq_name)
    finally:
        conn.close()


def test_1000_redirects_queued_then_written_by_worker(monkeypatch):
    require_rabbitmq()
    redis_client = get_redis()
    require_redis(redis_client)
    monkeypatch.setattr(settings, "redirect_rate_limit_enabled", False)
    code = _seed_link()
    _purge_queue()
    redis_client.delete(f"link:{code}")
    ips = [f"198.51.100.{200 + i}" for i in range(4)]
    for ip in ips:
        keys = redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*")
        if keys:
            redis_client.delete(*keys)

    client = TestClient(app)
    try:
        # 1. With click writer stopped, 1,000 redirects (250/IP across 4 IPs) return 302
        for i in range(1000):
            resp = client.get(
                f"/{code}",
                headers={"X-Forwarded-For": ips[i % len(ips)]},
                follow_redirects=False,
            )
            assert resp.status_code == 302

        assert _queue_depth() == 1000
        with SessionLocal() as db:
            assert db.query(Click).count() == 0

        # 2. Start click writer worker; verify queue drains and clicks gains 1,000 rows
        env = os.environ.copy()
        env["DATABASE_URL"] = str(engine.url)
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.click_writer"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 20.0
            count = 0
            while time.monotonic() < deadline:
                with SessionLocal() as db:
                    count = db.query(Click).count()
                if count == 1000 and _queue_depth() == 0:
                    break
                time.sleep(0.2)
            assert count == 1000, f"Expected 1000 clicks, got {count}"
            assert _queue_depth() == 0
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    finally:
        close_thread_channel()
        _purge_queue()
        redis_client.delete(f"link:{code}")
        for ip in ips:
            keys = redis_client.keys(f"rate_limits:redirect:{{{ip}}}:*")
            if keys:
                redis_client.delete(*keys)
        engine.dispose()
        db_file = Path(engine.url.database) if engine.url.database else TEST_DB
        if db_file.exists():
            db_file.unlink()


def test_replaying_5000_already_processed_messages_changes_no_row_counts():
    require_rabbitmq()
    code = _seed_link()
    _purge_queue()
    try:
        with SessionLocal() as db:
            link_id = db.query(Link.id).filter(Link.code == code).scalar()

        ts = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc).isoformat()
        payloads = [
            (
                eid := uuid.uuid4().hex,
                json.dumps(
                    {
                        "event_id": eid,
                        "link_id": link_id,
                        "timestamp": ts,
                        "referrer": None,
                        "ip_hash": f"{i:064x}",
                    },
                    separators=(",", ":"),
                ).encode(),
            )
            for i in range(5000)
        ]

        def _publish_all():
            conn = pika.BlockingConnection(pika.URLParameters(settings.rabbitmq_url))
            try:
                ch = conn.channel()
                declare_clicks_queues(ch)
                ch.confirm_delivery()
                for eid, body in payloads:
                    ch.basic_publish(
                        exchange="",
                        routing_key=settings.clicks_queue_name,
                        body=body,
                        properties=pika.BasicProperties(
                            content_type="application/json",
                            delivery_mode=pika.DeliveryMode.Persistent,
                            message_id=eid,
                        ),
                    )
            finally:
                conn.close()

        # 1. Publish and consume 5,000 messages
        _publish_all()
        assert _queue_depth() == 5000
        consume_clicks(once=True)
        assert _queue_depth() == 0
        with SessionLocal() as db:
            assert db.query(Click).count() == 5000

        # 2. Replay the exact same 5,000 already-processed messages
        _publish_all()
        assert _queue_depth() == 5000
        consume_clicks(once=True)
        assert _queue_depth() == 0
        with SessionLocal() as db:
            assert db.query(Click).count() == 5000
    finally:
        close_thread_channel()
        _purge_queue()
        engine.dispose()
        db_file = Path(engine.url.database) if engine.url.database else TEST_DB
        if db_file.exists():
            db_file.unlink()
