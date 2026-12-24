"""Tests for idempotent click ingestion and 5,000-message replay safety."""

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

TEST_DB = Path("test_click_idempotency.sqlite3")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB}")

import app.click_queue as click_queue_mod
import app.click_writer as click_writer_mod
import app.routers.redirect as redirect_mod
from app.click_queue import publish_click
from app.click_writer import _flush_batch, _parse_click, consume_clicks
from app.config import settings
from app.database import Base, SessionLocal, engine, init_db
from app.main import app
from app.models import Click, Link, Tenant, User, Workspace


class _FakeChannel:
    def __init__(self, deliveries: list[tuple[object, object, bytes]] | None = None):
        self.deliveries = list(deliveries or [])
        self.acked: set[int] = set()
        self.nacked: set[int] = set()
        self.delivered_tags: list[int] = []

    def queue_declare(self, **_kwargs):
        return SimpleNamespace(method=SimpleNamespace(message_count=0))

    def basic_qos(self, **_kwargs):
        pass

    def consume(self, _queue, **_kwargs):
        for item in self.deliveries:
            method = item[0]
            if method is not None:
                self.delivered_tags.append(method.delivery_tag)
            yield item
        yield (None, None, b"")

    def basic_ack(self, delivery_tag: int, multiple: bool = False):
        if multiple:
            for tag in self.delivered_tags:
                if tag <= delivery_tag and tag not in self.nacked:
                    self.acked.add(tag)
        else:
            self.acked.add(delivery_tag)

    def basic_nack(self, delivery_tag: int, multiple: bool = False, requeue: bool = False):
        self.nacked.add(delivery_tag)
        self.last_nack = (delivery_tag, multiple, requeue)


def _seed_link() -> tuple[int, str]:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="IdemTest", domain="idem.test")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Tester", email="t@idem.test", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="Default", created_by=user.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code="idem1",
            destination_url="https://example.com",
        )
        db.add(link)
        db.commit()
        return link.id, link.code


def _table_row_counts() -> dict[str, int]:
    with SessionLocal() as db:
        return {
            "tenants": db.query(Tenant).count(),
            "users": db.query(User).count(),
            "workspaces": db.query(Workspace).count(),
            "links": db.query(Link).count(),
            "clicks": db.query(Click).count(),
        }


def _make_messages(link_id: int, count: int) -> list[tuple[SimpleNamespace, bytes]]:
    ts = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc).isoformat()
    messages = []
    for i in range(count):
        event_id = uuid.uuid4().hex
        body = json.dumps(
            {
                "event_id": event_id,
                "link_id": link_id,
                "timestamp": ts,
                "referrer": "https://ref.example.com" if i % 2 == 0 else None,
                "ip_hash": f"{i:064x}",
            },
            separators=(",", ":"),
        ).encode()
        props = SimpleNamespace(message_id=event_id)
        messages.append((props, body))
    return messages


def _cleanup_db() -> None:
    engine.dispose()
    db_file = Path(engine.url.database) if engine.url.database else TEST_DB
    if db_file.exists():
        db_file.unlink()


def test_replaying_5000_already_processed_messages_changes_no_row_counts():
    link_id, _ = _seed_link()
    try:
        messages = _make_messages(link_id, 5000)
        batch_size = settings.click_writer_batch_size

        # 1. Process all 5,000 messages once
        ch1 = _FakeChannel()
        inserted_initial = 0
        for start in range(0, len(messages), batch_size):
            chunk = messages[start : start + batch_size]
            batch = []
            for offset, (props, body) in enumerate(chunk, start=1):
                tag = start + offset
                ch1.delivered_tags.append(tag)
                batch.append((tag, _parse_click(body, props)))
            inserted_initial += _flush_batch(ch1, batch)

        assert inserted_initial == 5000
        assert len(ch1.acked) == 5000
        assert not ch1.nacked

        counts_before_replay = _table_row_counts()
        assert counts_before_replay["clicks"] == 5000

        # 2. Replay all 5,000 already-processed messages
        ch2 = _FakeChannel()
        inserted_replay = 0
        for start in range(0, len(messages), batch_size):
            chunk = messages[start : start + batch_size]
            batch = []
            for offset, (props, body) in enumerate(chunk, start=1):
                tag = start + offset
                ch2.delivered_tags.append(tag)
                batch.append((tag, _parse_click(body, props)))
            inserted_replay += _flush_batch(ch2, batch)

        assert inserted_replay == 0
        assert len(ch2.acked) == 5000
        assert not ch2.nacked
        assert _table_row_counts() == counts_before_replay
    finally:
        _cleanup_db()


def test_consume_clicks_replay_5000_messages_end_to_end(monkeypatch):
    link_id, _ = _seed_link()
    try:
        messages = _make_messages(link_id, 5000)

        def _deliveries():
            return [
                (SimpleNamespace(delivery_tag=idx), props, body)
                for idx, (props, body) in enumerate(messages, start=1)
            ]

        channels: list[_FakeChannel] = []

        class _FakeConn:
            is_closed = False

            def channel(self):
                ch = _FakeChannel(_deliveries())
                channels.append(ch)
                return ch

            def close(self):
                self.is_closed = True

        monkeypatch.setattr(click_writer_mod.pika, "BlockingConnection", lambda _params: _FakeConn())

        # Initial consumption of 5,000 messages
        consume_clicks(once=True)
        assert len(channels[0].acked) == 5000
        assert not channels[0].nacked
        counts_before = _table_row_counts()
        assert counts_before["clicks"] == 5000

        # Replay all 5,000 messages through consume_clicks
        consume_clicks(once=True)
        assert len(channels[1].acked) == 5000
        assert not channels[1].nacked
        assert _table_row_counts() == counts_before
    finally:
        _cleanup_db()


def test_intrabatch_duplicates_missing_event_id_and_fk_fallback(monkeypatch):
    import pytest

    link_id, _ = _seed_link()
    try:
        ts = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc).isoformat()
        ch = _FakeChannel()
        ch.delivered_tags = [1, 2]

        # Tags 1 & 2 share the same event_id (intra-batch duplicate).
        dup_event_id = uuid.uuid4().hex
        batch = [
            (1, _parse_click(json.dumps({"event_id": dup_event_id, "link_id": link_id, "timestamp": ts, "ip_hash": "a" * 64}).encode())),
            (2, _parse_click(json.dumps({"event_id": dup_event_id, "link_id": link_id, "timestamp": ts, "ip_hash": "a" * 64}).encode())),
        ]
        inserted = _flush_batch(ch, batch)
        assert inserted == 1
        assert ch.acked == {1, 2}
        assert _table_row_counts()["clicks"] == 1

        # T16.4: Message with no event_id (neither in payload nor message_id) is rejected to DLQ, never processed.
        missing_body = json.dumps(
            {"link_id": link_id, "timestamp": ts, "referrer": None, "ip_hash": "b" * 64},
            separators=(",", ":"),
        ).encode()
        with pytest.raises(ValueError, match="missing event_id"):
            _parse_click(missing_body, SimpleNamespace(message_id=None))

        with pytest.raises(ValueError, match="missing event_id"):
            _parse_click(
                json.dumps({"event_id": "   ", "link_id": link_id, "timestamp": ts, "ip_hash": "b" * 64}).encode()
            )

        # Force FK enforcement on SQLite to test IntegrityError per-row fallback path
        from sqlalchemy.exc import IntegrityError

        orig_execute = click_writer_mod.SessionLocal

        class _FKCheckedSession:
            def __init__(self):
                self._s = orig_execute()
                self._s.execute(text("PRAGMA foreign_keys=ON"))

            def __enter__(self):
                return self._s

            def __exit__(self, exc_type, exc, tb):
                return self._s.__exit__(exc_type, exc, tb)

        monkeypatch.setattr(click_writer_mod, "SessionLocal", _FKCheckedSession)

        ch_fk = _FakeChannel()
        ch_fk.delivered_tags = [10, 11, 12]
        new_eid = uuid.uuid4().hex
        mixed_batch = [
            (10, _parse_click(json.dumps({"event_id": dup_event_id, "link_id": link_id, "timestamp": ts, "ip_hash": "a" * 64}).encode())),
            (11, _parse_click(json.dumps({"event_id": uuid.uuid4().hex, "link_id": 999999, "timestamp": ts, "ip_hash": "c" * 64}).encode())),
            (12, _parse_click(json.dumps({"event_id": new_eid, "link_id": link_id, "timestamp": ts, "ip_hash": "d" * 64}).encode())),
        ]
        try:
            inserted_mixed = _flush_batch(ch_fk, mixed_batch)
        except IntegrityError:
            raise AssertionError("IntegrityError should have been handled in per-row fallback")

        assert inserted_mixed == 1
        assert ch_fk.acked == {10, 12}
        assert ch_fk.nacked == {11}
        assert _table_row_counts()["clicks"] == 2
    finally:
        _cleanup_db()


def test_consume_clicks_dead_letters_missing_event_id(monkeypatch):
    link_id, _ = _seed_link()
    try:
        ts = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc).isoformat()
        missing_body = json.dumps(
            {"link_id": link_id, "timestamp": ts, "referrer": None, "ip_hash": "b" * 64},
            separators=(",", ":"),
        ).encode()
        ch = _FakeChannel([(SimpleNamespace(delivery_tag=1), SimpleNamespace(message_id=None), missing_body)])

        class _FakeConn:
            is_closed = False

            def channel(self):
                return ch

            def close(self):
                self.is_closed = True

        monkeypatch.setattr(click_writer_mod.pika, "BlockingConnection", lambda _params: _FakeConn())
        consume_clicks(once=True)

        assert ch.nacked == {1}
        assert ch.last_nack == (1, False, False)
        assert not ch.acked
        assert _table_row_counts()["clicks"] == 0
    finally:
        _cleanup_db()


def test_publish_click_includes_event_id_and_redirect_fallback_dedupes(monkeypatch):
    link_id, code = _seed_link()
    try:
        published = []

        class _FakePublishChannel:
            def basic_publish(self, *, exchange, routing_key, body, properties, mandatory, on_publish):
                on_publish(1)
                published.append((json.loads(body), properties.message_id))
                click_queue_mod._on_confirm(
                    SimpleNamespace(method=click_queue_mod.pika.spec.Basic.Ack(delivery_tag=1, multiple=False))
                )

        monkeypatch.setattr(click_queue_mod, "_get_channel", lambda: _FakePublishChannel())
        now = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc)
        ok = publish_click(link_id=link_id, timestamp=now, referrer=None, ip_hash="e" * 64, event_id="evt-fixed-1")
        assert ok is True
        assert len(published) == 1
        assert published[0][0]["event_id"] == "evt-fixed-1"
        assert published[0][1] == "evt-fixed-1"

        # Verify redirect fallback populates event_id and tolerates duplicate commit
        monkeypatch.setattr(redirect_mod, "check_redirect_rate_limit", lambda *_args, **_kw: None)
        monkeypatch.setattr(redirect_mod, "get_cached_link_entry", lambda _code: (link_id, "https://example.com", False, None, None))
        monkeypatch.setattr(redirect_mod, "publish_click", lambda **_: False)
        monkeypatch.setattr(redirect_mod.uuid, "uuid4", lambda: SimpleNamespace(hex="same-redirect-event"))

        client = TestClient(app)
        r1 = client.get(f"/{code}", follow_redirects=False)
        r2 = client.get(f"/{code}", follow_redirects=False)
        assert r1.status_code == 302
        assert r2.status_code == 302
        assert _table_row_counts()["clicks"] == 1
    finally:
        _cleanup_db()


def test_init_db_adds_event_id_to_legacy_clicks_table(tmp_path):
    legacy_db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        "CREATE TABLE clicks (id INTEGER PRIMARY KEY, link_id INTEGER NOT NULL, timestamp DATETIME NOT NULL, referrer VARCHAR, ip_hash VARCHAR(64) NOT NULL)"
    )
    conn.execute(
        "INSERT INTO clicks (link_id, timestamp, referrer, ip_hash) VALUES (1, '2026-12-23T00:00:00', NULL, 'abc')"
    )
    conn.commit()
    conn.close()

    legacy_engine = create_engine(f"sqlite:///{legacy_db}")
    try:
        init_db(legacy_engine)
        insp = inspect(legacy_engine)
        cols = {c["name"] for c in insp.get_columns("clicks")}
        assert "event_id" in cols
        unique_idx_cols = {tuple(idx["column_names"]) for idx in insp.get_indexes("clicks") if idx.get("unique")}
        assert ("event_id",) in unique_idx_cols
        with legacy_engine.connect() as c:
            assert c.execute(text("SELECT COUNT(*) FROM clicks")).scalar() == 1
    finally:
        legacy_engine.dispose()


def test_flush_batch_requeues_on_transient_operational_error(monkeypatch):
    from sqlalchemy.exc import OperationalError

    link_id, _ = _seed_link()
    try:
        class _FailingSession:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def get_bind(self):
                return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

            def execute(self, *_args, **_kwargs):
                raise OperationalError("INSERT", {}, Exception("database unavailable"))

        monkeypatch.setattr(click_writer_mod, "SessionLocal", lambda: _FailingSession())
        monkeypatch.setattr(click_writer_mod.time, "sleep", lambda _s: None)

        ch = _FakeChannel()
        ch.delivered_tags = [1, 2]
        ts = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc).isoformat()
        batch = [
            (1, _parse_click(json.dumps({"event_id": "op1", "link_id": link_id, "timestamp": ts, "ip_hash": "a" * 64}).encode())),
            (2, _parse_click(json.dumps({"event_id": "op2", "link_id": link_id, "timestamp": ts, "ip_hash": "b" * 64}).encode())),
        ]
        inserted = _flush_batch(ch, batch)
        assert inserted == 0
        assert not ch.acked
        assert ch.last_nack == (2, True, True)
    finally:
        _cleanup_db()
