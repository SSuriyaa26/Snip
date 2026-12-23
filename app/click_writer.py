"""RabbitMQ consumer worker that batch-inserts click events into PostgreSQL."""

import argparse
import hashlib
import json
import logging
import signal
import time
from datetime import datetime

import pika
from pika.exceptions import AMQPError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from .config import settings
from .database import SessionLocal, init_db
from .models import Click

logger = logging.getLogger(__name__)

_INSERT_CHUNK_SIZE = 1000


def _parse_click(body: bytes, props=None) -> dict:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("Click payload must be a JSON object")
    event_id = data.get("event_id") or (getattr(props, "message_id", None) if props is not None else None)
    if not event_id:
        event_id = hashlib.sha256(body).hexdigest()
    return {
        "event_id": str(event_id)[:64],
        "link_id": int(data["link_id"]),
        "timestamp": datetime.fromisoformat(data["timestamp"]),
        "referrer": data.get("referrer"),
        "ip_hash": str(data["ip_hash"]),
    }


def _insert_clicks_stmt(dialect_name: str, rows: list[dict]):
    if dialect_name == "postgresql":
        return pg_insert(Click).values(rows).on_conflict_do_nothing(index_elements=["event_id"])
    if dialect_name == "sqlite":
        return sqlite_insert(Click).values(rows).on_conflict_do_nothing(index_elements=["event_id"])
    raise ValueError(f"Unsupported SQL dialect for idempotent click insert: {dialect_name}")


def _flush_batch(channel, batch: list[tuple[int, dict]]) -> int:
    """Persist a batch of clicks idempotently and ack them in RabbitMQ. Returns inserted count."""
    if not batch:
        return 0
    mappings = [row for _, row in batch]
    try:
        inserted = 0
        with SessionLocal() as db:
            dialect_name = db.get_bind().dialect.name
            for start in range(0, len(mappings), _INSERT_CHUNK_SIZE):
                res = db.execute(_insert_clicks_stmt(dialect_name, mappings[start : start + _INSERT_CHUNK_SIZE]))
                inserted += max(res.rowcount or 0, 0)
            db.commit()
        channel.basic_ack(delivery_tag=batch[-1][0], multiple=True)
        return inserted
    except IntegrityError:
        logger.warning("Batch insert hit IntegrityError; falling back to per-row insert")

    inserted = 0
    for tag, row in batch:
        try:
            with SessionLocal() as db:
                res = db.execute(_insert_clicks_stmt(db.get_bind().dialect.name, [row]))
                db.commit()
            channel.basic_ack(delivery_tag=tag)
            inserted += max(res.rowcount or 0, 0)
        except IntegrityError as exc:
            logger.warning("Dropping invalid click message (delivery_tag=%s): %s", tag, exc)
            channel.basic_nack(delivery_tag=tag, requeue=False)
    return inserted


def consume_clicks(*, once: bool = False) -> None:
    """Consume click messages from RabbitMQ and write them to the DB in batches."""
    init_db()
    batch_size = settings.click_writer_batch_size
    flush_seconds = settings.click_writer_flush_seconds
    running = True

    def _stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while running:
        conn = None
        try:
            params = pika.URLParameters(settings.rabbitmq_url)
            conn = pika.BlockingConnection(params)
            ch = conn.channel()
            ch.queue_declare(queue=settings.clicks_queue_name, durable=True)
            ch.basic_qos(prefetch_count=batch_size)

            batch: list[tuple[int, dict]] = []
            batch_started = 0.0

            for method, _props, body in ch.consume(
                settings.clicks_queue_name,
                inactivity_timeout=flush_seconds,
            ):
                if method is not None:
                    try:
                        parsed = _parse_click(body, _props)
                    except (ValueError, KeyError, TypeError) as exc:
                        logger.warning("Dropping malformed click message: %s", exc)
                        ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
                        continue
                    if not batch:
                        batch_started = time.monotonic()
                    batch.append((method.delivery_tag, parsed))

                should_flush = bool(batch) and (
                    len(batch) >= batch_size
                    or method is None
                    or (time.monotonic() - batch_started) >= flush_seconds
                    or not running
                )
                if should_flush:
                    _flush_batch(ch, batch)
                    batch.clear()

                if not running:
                    break
                if once and method is None:
                    # Confirm queue has no more ready messages before exiting --once mode.
                    q = ch.queue_declare(queue=settings.clicks_queue_name, passive=True)
                    if q.method.message_count == 0:
                        break

            if batch:
                _flush_batch(ch, batch)
                batch.clear()

            if once or not running:
                break
        except AMQPError as exc:
            if not running:
                break
            logger.warning("RabbitMQ connection error (%s); reconnecting in 2s", exc)
            time.sleep(2)
        finally:
            if conn is not None and not conn.is_closed:
                try:
                    conn.close()
                except AMQPError:
                    pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ click writer worker")
    parser.add_argument("--once", action="store_true", help="Drain queued clicks and exit")
    args = parser.parse_args()
    consume_clicks(once=args.once)


if __name__ == "__main__":
    main()
