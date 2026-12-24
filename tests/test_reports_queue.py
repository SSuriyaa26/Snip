"""End-to-end RabbitMQ test for reports.build and reports.build.dlq."""

import json
import os
import time
from pathlib import Path

import pika
from fastapi.testclient import TestClient

TEST_DB = Path("test_reports_queue.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.report_worker as report_worker_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Report, Tenant, User
from app.report_queue import close_thread_channel, declare_report_queues, report_retry_queue_name
from app.report_worker import consume_reports
from app.security import create_token
from conftest import require_rabbitmq


def _seed_user() -> str:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="ReportQueueTest", domain="rq.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Admin", email="a@rq.test", role="admin", status="active")
        db.add(user)
        db.commit()
        return create_token(user.id)


def _queue_depth(queue_name: str) -> int:
    conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
    try:
        ch = conn.channel()
        declare_report_queues(ch)
        res = ch.queue_declare(queue=queue_name, passive=True)
        return res.method.message_count
    finally:
        conn.close()


def _purge_report_queues() -> None:
    conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url))
    try:
        ch = conn.channel()
        declare_report_queues(ch)
        ch.queue_purge(queue=settings.reports_queue_name)
        ch.queue_purge(queue=settings.reports_dlq_name)
        for delay_s in settings.report_retry_delays_seconds:
            ch.queue_purge(queue=report_retry_queue_name(delay_s))
    finally:
        conn.close()


def test_report_worker_throws_3_times_dead_letters_to_reports_build_dlq(monkeypatch):
    require_rabbitmq()
    token = _seed_user()
    _purge_report_queues()
    headers = {"Authorization": f"Bearer {token}"}

    attempts = 0

    def _failing_builder(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise RuntimeError(f"forced failure #{attempts}")

    monkeypatch.setattr(report_worker_mod, "_build_report_payload", _failing_builder)

    client = TestClient(app)
    try:
        resp = client.post("/reports", headers=headers)
        assert resp.status_code == 202
        report_id = resp.json()["id"]
        assert _queue_depth(settings.reports_queue_name) == 1
        assert _queue_depth(settings.reports_dlq_name) == 0

        consume_reports(once=True)

        assert attempts == 3
        assert _queue_depth(settings.reports_queue_name) == 0
        assert _queue_depth(settings.reports_dlq_name) == 1

        with SessionLocal() as db:
            report = db.get(Report, report_id)
            assert report is not None
            assert report.status == "failed"
            assert report.attempts == 3

        conn = pika.BlockingConnection(pika.URLParameters(settings.rabbitmq_url))
        try:
            ch = conn.channel()
            method, props, body = ch.basic_get(queue=settings.reports_dlq_name, auto_ack=True)
            assert method is not None
            assert json.loads(body)["report_id"] == report_id
            assert props.headers["x-attempt"] == 3
        finally:
            conn.close()
    finally:
        close_thread_channel()
        _purge_report_queues()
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
