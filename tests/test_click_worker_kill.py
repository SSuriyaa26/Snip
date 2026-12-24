"""AC15 live test: killing click_writer mid-batch and restarting leaves exact 1 row per event_id."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pika
from sqlalchemy import text

from app.click_queue import declare_clicks_queues
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models import Click, Link, Tenant, User, Workspace
from conftest import require_rabbitmq

ROOT = Path(__file__).resolve().parents[1]


def test_ac15_kill_click_writer_mid_batch_and_restart_leaves_no_dupes_or_gaps():
    require_rabbitmq()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="KillTest", domain="kill.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Tester", email="t@kill.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="WS", created_by=user.id)
        db.add(ws)
        db.flush()
        link = Link(workspace_id=ws.id, created_by=user.id, code="kill1", destination_url="https://example.com")
        db.add(link)
        db.commit()
        link_id = link.id

    conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
    ch = conn.channel()
    declare_clicks_queues(ch)
    ch.queue_purge(queue=settings.clicks_queue_name)
    ch.queue_purge(queue=settings.clicks_dlq_name)
    conn.close()

    env = os.environ.copy()
    env["DATABASE_URL"] = str(engine.url)
    proc = subprocess.Popen([sys.executable, "-m", "app.click_writer"], cwd=str(ROOT), env=env)
    total_msgs = 1500
    try:
        pub_conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
        pub_ch = pub_conn.channel()
        declare_clicks_queues(pub_ch)
        ts = datetime.now(timezone.utc).isoformat()
        for i in range(total_msgs):
            eid = uuid.uuid4().hex
            body = json.dumps(
                {
                    "event_id": eid,
                    "link_id": link_id,
                    "timestamp": ts,
                    "referrer": None,
                    "ip_hash": f"{i:064x}",
                },
                separators=(",", ":"),
            ).encode()
            pub_ch.basic_publish(
                exchange="",
                routing_key=settings.clicks_queue_name,
                body=body,
                properties=pika.BasicProperties(delivery_mode=pika.DeliveryMode.Persistent, message_id=eid),
            )
            if i == 500:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    with SessionLocal() as db:
                        if db.query(Click).count() >= 200:
                            break
                    time.sleep(0.05)
                proc.kill()
                proc.wait(timeout=5)
        pub_conn.close()

        with SessionLocal() as db:
            mid_count = db.query(Click).count()
        assert 200 <= mid_count < total_msgs

        restart = subprocess.run([sys.executable, "-m", "app.click_writer", "--once"], cwd=str(ROOT), env=env, timeout=30)
        assert restart.returncode == 0

        with SessionLocal() as db:
            total_rows = db.query(Click).count()
            distinct_eids = db.execute(text("SELECT COUNT(DISTINCT event_id) FROM clicks")).scalar()
        assert total_rows == total_msgs
        assert distinct_eids == total_msgs
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        c2 = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
        ch2 = c2.channel()
        declare_clicks_queues(ch2)
        ch2.queue_purge(queue=settings.clicks_queue_name)
        ch2.queue_purge(queue=settings.clicks_dlq_name)
        c2.close()
