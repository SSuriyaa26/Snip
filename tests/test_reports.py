"""Tests for async POST /reports lifecycle, RabbitMQ DLQ retries, download, and 7-day 410 expiry."""

from collections import deque
import csv
import io
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

TEST_DB = Path("test_reports.sqlite3")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

import app.report_queue as report_queue_mod
import app.report_storage as report_storage_mod
import app.report_worker as report_worker_mod
import app.routers.reports as reports_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Click, Link, Report, Tenant, User, Workspace
from app.report_queue import publish_report_job
from app.report_worker import consume_reports
from app.security import create_token


def _seed_data() -> tuple[str, int, int]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="ReportTest", domain="report.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Admin", email="a@report.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Marketing", created_by=user.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code="rep1",
            title="Launch",
            destination_url="https://example.com/launch",
        )
        db.add(link)
        db.flush()
        db.add_all(
            [
                Click(
                    event_id=f"rep-click-{i}",
                    link_id=link.id,
                    timestamp=datetime.now(timezone.utc),
                    referrer="https://news.ycombinator.com",
                    ip_hash=f"{i:064x}",
                )
                for i in range(3)
            ]
        )
        db.commit()
        return create_token(user.id), ws.id, link.id


def _cleanup(monkeypatch_dir: Path | None = None) -> None:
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
    if monkeypatch_dir and monkeypatch_dir.exists():
        for p in monkeypatch_dir.iterdir():
            p.unlink()
        monkeypatch_dir.rmdir()


class _InMemoryBroker:
    """Minimal in-memory RabbitMQ broker simulating quorum DLX + TTL retry queues."""

    def __init__(self):
        self.queues: dict[str, deque[tuple[object, bytes]]] = {}
        self.queue_args: dict[str, dict] = {}
        self.dlx_targets: dict[str, str] = {}
        self.publish_history: list[str] = []
        self.next_tag = 1

    def channel(self):
        return _InMemoryChannel(self)


class _InMemoryChannel:
    def __init__(self, broker: _InMemoryBroker):
        self.broker = broker
        self.is_open = True
        self.in_flight: dict[int, tuple[str, object, bytes]] = {}

    def queue_declare(self, queue: str, durable: bool = True, arguments: dict | None = None, passive: bool = False):
        if not passive and queue not in self.broker.queues:
            self.broker.queues[queue] = deque()
        if arguments is not None:
            self.broker.queue_args[queue] = dict(arguments)
            if "x-dead-letter-routing-key" in arguments:
                self.broker.dlx_targets[queue] = arguments["x-dead-letter-routing-key"]
        return SimpleNamespace(method=SimpleNamespace(message_count=len(self.broker.queues.get(queue, ()))))

    def confirm_delivery(self, _cb):
        pass

    def basic_qos(self, **_kwargs):
        pass

    def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False, on_publish=None):
        self.broker.publish_history.append(routing_key)
        args = self.broker.queue_args.get(routing_key, {})
        # Fast-forward TTL retry queues back to their target queue in unit tests.
        dest = self.broker.dlx_targets[routing_key] if "x-message-ttl" in args else routing_key
        self.broker.queues.setdefault(dest, deque()).append((properties, body))
        if on_publish is not None:
            on_publish(1)

    def consume(self, queue: str, **_kwargs):
        q = self.broker.queues.setdefault(queue, deque())
        while q:
            props, body = q.popleft()
            tag = self.broker.next_tag
            self.broker.next_tag += 1
            self.in_flight[tag] = (queue, props, body)
            yield SimpleNamespace(delivery_tag=tag), props, body
        yield None, None, b""

    def basic_ack(self, delivery_tag: int, multiple: bool = False):
        self.in_flight.pop(delivery_tag, None)

    def basic_nack(self, delivery_tag: int, requeue: bool = False):
        item = self.in_flight.pop(delivery_tag, None)
        if item is None:
            return
        queue, props, body = item
        if requeue:
            self.broker.queues[queue].appendleft((props, body))
        elif queue in self.broker.dlx_targets:
            dlq = self.broker.dlx_targets[queue]
            self.broker.queues.setdefault(dlq, deque()).append((props, body))


def _wire_fake_minio(monkeypatch) -> dict[tuple[str, str], tuple[bytes, str]]:
    store: dict[tuple[str, str], tuple[bytes, str]] = {}

    def _put(bucket: str, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        store[(bucket, key)] = (data, content_type)

    def _get(bucket: str, key: str) -> bytes | None:
        entry = store.get((bucket, key))
        return entry[0] if entry is not None else None

    monkeypatch.setattr(report_storage_mod, "put_bytes", _put)
    monkeypatch.setattr(report_storage_mod, "get_bytes", _get)
    return store


def test_post_reports_202_under_200ms_transitions_queued_running_ready_and_downloads(monkeypatch):
    store = _wire_fake_minio(monkeypatch)
    monkeypatch.setattr(reports_mod, "publish_report_job", lambda _id: False)
    token, ws_id, link_id = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    entered_running = threading.Event()
    release_running = threading.Event()
    orig_build = report_worker_mod._build_report_payload

    def _paused_build(*args, **kwargs):
        entered_running.set()
        assert release_running.wait(timeout=5.0)
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(report_worker_mod, "_build_report_payload", _paused_build)

    client = TestClient(app)
    try:
        assert client.get("/reports", headers=headers).status_code == 200
        t0 = time.perf_counter()
        create_resp = client.post("/reports", headers=headers, json={"workspace_id": ws_id, "format": "csv"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert create_resp.status_code == 202
        assert elapsed_ms < 200.0, f"POST /reports took {elapsed_ms:.1f} ms (expected < 200 ms)"
        created = create_resp.json()
        assert created["status"] == "queued"
        assert created["download_url"] is None
        report_id = created["id"]
        assert create_resp.headers["location"] == f"/reports/{report_id}"

        # Status moves queued -> running
        assert entered_running.wait(timeout=5.0)
        running_resp = client.get(f"/reports/{report_id}", headers=headers)
        assert running_resp.status_code == 200
        assert running_resp.json()["status"] == "running"

        # Downloading while still running returns 409
        not_ready = client.get(f"/reports/{report_id}/download", headers=headers)
        assert not_ready.status_code == 409

        # Release worker -> status moves running -> ready
        release_running.set()
        ready_data = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            r = client.get(f"/reports/{report_id}", headers=headers)
            assert r.status_code == 200
            body = r.json()
            if body["status"] == "ready":
                ready_data = body
                break
            time.sleep(0.02)

        assert ready_data is not None
        assert ready_data["status"] == "ready"
        assert ready_data["download_url"] is not None
        assert ready_data["expires_at"] is not None

        # Download via returned download_url (without needing extra auth headers)
        dl_resp = client.get(ready_data["download_url"])
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-type"].startswith("text/csv")
        rows = list(csv.DictReader(io.StringIO(dl_resp.text)))
        assert len(rows) == 1
        assert int(rows[0]["link_id"]) == link_id
        assert rows[0]["code"] == "rep1"
        assert int(rows[0]["click_count"]) == 3

        # Authenticated download without ?token= also works
        dl_auth = client.get(f"/reports/{report_id}/download", headers=headers)
        assert dl_auth.status_code == 200
        assert dl_auth.text == dl_resp.text
        assert len(store) == 1
        (bucket, key), (_, ctype) = next(iter(store.items()))
        assert bucket == settings.minio_reports_bucket
        assert key.endswith(".csv")
        assert ctype == "text/csv; charset=utf-8"
    finally:
        release_running.set()
        _cleanup()


def test_report_download_returns_410_after_7_days(monkeypatch):
    _wire_fake_minio(monkeypatch)
    monkeypatch.setattr(reports_mod, "publish_report_job", lambda _id: False)
    token, _, _ = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    client = TestClient(app)
    try:
        create_resp = client.post("/reports", headers=headers, json={"format": "json"})
        assert create_resp.status_code == 202
        report_id = create_resp.json()["id"]

        ready_data = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            r = client.get(f"/reports/{report_id}", headers=headers)
            if r.json()["status"] == "ready":
                ready_data = r.json()
                break
            time.sleep(0.02)
        assert ready_data is not None

        # Before 7 days: download succeeds
        ok_resp = client.get(ready_data["download_url"])
        assert ok_resp.status_code == 200
        assert ok_resp.json()["total_links"] == 1
        assert ok_resp.json()["total_clicks"] == 3

        # Freeze clock > 7 days in the future and confirm download returns 410
        future_now = datetime.now(timezone.utc) + timedelta(days=7, seconds=2)
        monkeypatch.setattr(reports_mod, "utc_now", lambda: future_now)

        expired_via_link = client.get(ready_data["download_url"])
        assert expired_via_link.status_code == 410

        expired_via_auth = client.get(f"/reports/{report_id}/download", headers=headers)
        assert expired_via_auth.status_code == 410
    finally:
        _cleanup()


def test_report_worker_throws_3_times_marks_failed_and_routes_to_dlq(monkeypatch):
    _wire_fake_minio(monkeypatch)
    token, _, _ = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    broker = _InMemoryBroker()

    class _ConfirmingPublishChannel(_InMemoryChannel):
        def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False, on_publish=None):
            super().basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=body,
                properties=properties,
                mandatory=mandatory,
                on_publish=on_publish,
            )
            report_queue_mod._on_confirm(
                SimpleNamespace(method=report_queue_mod.pika.spec.Basic.Ack(delivery_tag=1, multiple=False))
            )

    class _FakeBlockingConn:
        is_closed = False

        def channel(self):
            return broker.channel()

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(report_queue_mod, "_get_channel", lambda: _ConfirmingPublishChannel(broker))
    monkeypatch.setattr(report_worker_mod.pika, "BlockingConnection", lambda _params: _FakeBlockingConn())

    calls = 0

    def _always_throws(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError(f"boom #{calls}")

    monkeypatch.setattr(report_worker_mod, "_build_report_payload", _always_throws)

    client = TestClient(app)
    try:
        # Declare queues & enqueue via POST /reports
        pub_ch = broker.channel()
        report_queue_mod.declare_report_queues(pub_ch)

        resp = client.post("/reports", headers=headers)
        assert resp.status_code == 202
        report_id = resp.json()["id"]
        assert len(broker.queues[settings.reports_queue_name]) == 1

        # Consume with worker that throws 3 times via TTL retry queues
        consume_reports(once=True)

        assert calls == 3
        assert broker.publish_history == [
            settings.reports_queue_name,
            report_queue_mod.report_retry_queue_name(settings.report_retry_delays_seconds[0]),
            report_queue_mod.report_retry_queue_name(settings.report_retry_delays_seconds[1]),
        ]
        assert broker.queue_args[settings.reports_queue_name]["x-queue-type"] == "quorum"
        assert broker.queue_args[settings.reports_queue_name]["x-delivery-limit"] == 3
        assert broker.queue_args[settings.reports_queue_name]["x-dead-letter-routing-key"] == settings.reports_dlq_name
        assert broker.queue_args["reports.build.retry.5s"]["x-message-ttl"] == 5000
        assert broker.queue_args["reports.build.retry.30s"]["x-message-ttl"] == 30000
        assert len(broker.queues[settings.reports_queue_name]) == 0
        assert len(broker.queues[settings.reports_dlq_name]) == 1

        dlq_props, dlq_body = broker.queues[settings.reports_dlq_name][0]
        assert json.loads(dlq_body)["report_id"] == report_id
        assert dlq_props.headers["x-attempt"] == 3

        status_resp = client.get(f"/reports/{report_id}", headers=headers)
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["status"] == "failed"
        assert body["attempts"] == 3
        assert "boom #3" in body["error"]
    finally:
        _cleanup()


def test_report_worker_recovers_if_3rd_attempt_succeeds(monkeypatch):
    _wire_fake_minio(monkeypatch)
    token, _, _ = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    broker = _InMemoryBroker()

    class _ConfirmingPublishChannel(_InMemoryChannel):
        def basic_publish(self, *, exchange, routing_key, body, properties, mandatory=False, on_publish=None):
            super().basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=body,
                properties=properties,
                mandatory=mandatory,
                on_publish=on_publish,
            )
            report_queue_mod._on_confirm(
                SimpleNamespace(method=report_queue_mod.pika.spec.Basic.Ack(delivery_tag=1, multiple=False))
            )

    class _FakeBlockingConn:
        is_closed = False

        def channel(self):
            return broker.channel()

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(report_queue_mod, "_get_channel", lambda: _ConfirmingPublishChannel(broker))
    monkeypatch.setattr(report_worker_mod.pika, "BlockingConnection", lambda _params: _FakeBlockingConn())

    orig_build = report_worker_mod._build_report_payload
    calls = 0

    def _flaky_build(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError(f"transient #{calls}")
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(report_worker_mod, "_build_report_payload", _flaky_build)

    client = TestClient(app)
    try:
        report_queue_mod.declare_report_queues(broker.channel())
        resp = client.post("/reports", headers=headers)
        assert resp.status_code == 202
        report_id = resp.json()["id"]

        consume_reports(once=True)

        assert calls == 3
        assert len(broker.queues[settings.reports_queue_name]) == 0
        assert len(broker.queues[settings.reports_dlq_name]) == 0

        status_resp = client.get(f"/reports/{report_id}", headers=headers)
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["status"] == "ready"
        assert body["attempts"] == 3
        assert client.get(body["download_url"]).status_code == 200
    finally:
        _cleanup()


def test_report_download_token_and_tenant_isolation(monkeypatch):
    _wire_fake_minio(monkeypatch)
    monkeypatch.setattr(reports_mod, "publish_report_job", lambda _id: False)
    token, _, _ = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    with SessionLocal() as db:
        other_tenant = Tenant(name="Other", domain="other.test")
        db.add(other_tenant)
        db.flush()
        other_user = User(
            tenant_id=other_tenant.id,
            name="OtherAdmin",
            email="o@other.test",
            role="admin",
            status="active",
        )
        db.add(other_user)
        db.commit()
        other_token = create_token(other_user.id)

    client = TestClient(app)
    try:
        create_resp = client.post("/reports", headers=headers)
        assert create_resp.status_code == 202
        report_id = create_resp.json()["id"]

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.get(f"/reports/{report_id}", headers=headers).json()["status"] == "ready":
                break
            time.sleep(0.02)

        # Cross-tenant user cannot read or download report
        other_headers = {"Authorization": f"Bearer {other_token}"}
        assert client.get(f"/reports/{report_id}", headers=other_headers).status_code == 404
        assert client.get(f"/reports/{report_id}/download", headers=other_headers).status_code == 404

        # Bad download token rejected with 403; unauthenticated without token is 401
        assert client.get(f"/reports/{report_id}/download?token=wrong").status_code == 403
        assert client.get(f"/reports/{report_id}/download").status_code == 401
    finally:
        _cleanup()


def test_report_worker_reclaims_stale_running_report_and_respects_delivery_count(monkeypatch):
    _wire_fake_minio(monkeypatch)
    token, _, _ = _seed_data()
    headers = {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(reports_mod, "publish_report_job", lambda _id: True)
    broker = _InMemoryBroker()
    pub_ch = broker.channel()
    report_queue_mod.declare_report_queues(pub_ch)

    client = TestClient(app)
    try:
        resp = client.post("/reports", headers=headers)
        assert resp.status_code == 202
        report_id = resp.json()["id"]

        # Simulate a crashed worker that left the report stuck in "running" past its lease.
        stale_started = datetime.now(timezone.utc) - timedelta(seconds=settings.report_running_lease_seconds + 10)
        with SessionLocal() as db:
            report = db.get(Report, report_id)
            report.status = "running"
            report.started_at = stale_started
            report.attempts = 2
            db.commit()

        # Simulate RabbitMQ quorum queue redelivery on the 3rd delivery (x-delivery-count=2, x-attempt=1).
        monkeypatch.setattr(
            report_worker_mod,
            "_build_report_payload",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("crash loop")),
        )
        ch = broker.channel()
        body = json.dumps({"report_id": report_id}).encode()
        props = report_queue_mod.pika.BasicProperties(headers={"x-attempt": 1, "x-delivery-count": 2})
        ch.in_flight[99] = (settings.reports_queue_name, props, body)

        outcome = report_worker_mod.handle_report_delivery(ch, SimpleNamespace(delivery_tag=99), props, body)
        assert outcome == "dead_lettered"
        assert len(broker.queues[settings.reports_dlq_name]) == 1

        with SessionLocal() as db:
            report = db.get(Report, report_id)
            assert report.status == "failed"
            assert report.attempts == 3
            assert "crash loop" in report.error
    finally:
        _cleanup()


def test_post_reports_idempotency_key_replay_conflict_expiry_and_isolation(monkeypatch):
    from app.models import IdempotencyRecord

    _wire_fake_minio(monkeypatch)
    published: list[int] = []
    monkeypatch.setattr(reports_mod, "publish_report_job", lambda rid: (published.append(rid) or True))
    token, ws_id, link_id = _seed_data()

    with SessionLocal() as db:
        tenant_id = db.query(Tenant.id).scalar()
        other_user = User(
            tenant_id=tenant_id,
            name="Coord2",
            email="c2@report.test",
            role="coordinator",
            status="active",
        )
        db.add(other_user)
        db.commit()
        other_token = create_token(other_user.id)

    client = TestClient(app)
    try:
        h1 = {"Authorization": f"Bearer {token}", "Idempotency-Key": "rep-key-1"}
        payload = {"workspace_id": ws_id, "link_id": link_id, "format": "csv"}

        r1 = client.post("/reports", headers=h1, json=payload)
        r2 = client.post("/reports", headers=h1, json=payload)
        assert r1.status_code == 202
        assert r2.status_code == 202
        assert r1.json()["id"] == r2.json()["id"]
        assert r2.headers["location"] == f"/reports/{r1.json()['id']}"
        assert published == [r1.json()["id"]]

        with SessionLocal() as db:
            assert db.query(Report).count() == 1

        # Same key with different payload -> 422
        r_diff = client.post("/reports", headers=h1, json={"workspace_id": ws_id, "link_id": link_id, "format": "json"})
        assert r_diff.status_code == 422

        # Different user with same key -> isolated, creates separate report
        h2 = {"Authorization": f"Bearer {other_token}", "Idempotency-Key": "rep-key-1"}
        r_other = client.post("/reports", headers=h2, json=payload)
        assert r_other.status_code == 202
        assert r_other.json()["id"] != r1.json()["id"]
        assert len(published) == 2

        # After 24h expiry -> treated as new request
        with SessionLocal() as db:
            rec = (
                db.query(IdempotencyRecord)
                .filter(IdempotencyRecord.key == "rep-key-1", IdempotencyRecord.report_id == r1.json()["id"])
                .one()
            )
            rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()

        r_new = client.post("/reports", headers=h1, json=payload)
        assert r_new.status_code == 202
        assert r_new.json()["id"] != r1.json()["id"]
        assert len(published) == 3
    finally:
        _cleanup()
