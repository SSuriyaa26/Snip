"""RabbitMQ consumer worker that batch-inserts click events into PostgreSQL."""

import argparse
import json
import logging
import signal
import time
from datetime import datetime

import pika
from pika.exceptions import AMQPError
from sqlalchemy.exc import IntegrityError

from .config import settings
from .database import Base, SessionLocal, engine
from .models import Click

logger = logging.getLogger(__name__)


def _parse_click(body: bytes) -> dict:
    data = json.loads(body)
    return {
        "link_id": int(data["link_id"]),
        "timestamp": datetime.fromisoformat(data["timestamp"]),
        "referrer": data.get("referrer"),
        "ip_hash": str(data["ip_hash"]),
    }


def _flush_batch(channel, batch: list[tuple[int, dict]]) -> int:
    """Persist a batch of clicks and ack them in RabbitMQ. Returns inserted count."""
    if not batch:
        return 0
    mappings = [row for _, row in batch]
    try:
        with SessionLocal() as db:
            db.bulk_insert_mappings(Click, mappings)
            db.commit()
        channel.basic_ack(delivery_tag=batch[-1][0], multiple=True)
        return len(batch)
    except IntegrityError:
        logger.warning("Batch insert hit IntegrityError; falling back to per-row insert")

    inserted = 0
    for tag, row in batch:
        try:
            with SessionLocal() as db:
                db.add(Click(**row))
                db.commit()
            channel.basic_ack(delivery_tag=tag)
            inserted += 1
        except IntegrityError as exc:
            logger.warning("Dropping invalid click message (delivery_tag=%s): %s", tag, exc)
            channel.basic_nack(delivery_tag=tag, requeue=False)
    return inserted


def consume_clicks(*, once: bool = False) -> None:
    """Consume click messages from RabbitMQ and write them to the DB in batches."""
    Base.metadata.create_all(bind=engine)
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
                        parsed = _parse_click(body)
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
