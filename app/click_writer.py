"""RabbitMQ consumer worker that batch-inserts click events into PostgreSQL."""

import argparse
import json
import logging
import time
from datetime import datetime

import pika
from sqlalchemy.exc import IntegrityError, OperationalError

from .click_queue import declare_clicks_queues
from .config import settings
from .database import SessionLocal, insert_ignore_stmt
from .models import Click
from .rabbit import run_consumer

logger = logging.getLogger(__name__)

_INSERT_CHUNK_SIZE = 1000
_DB_RETRY_SLEEP_SECONDS = 1.0


def _parse_click(body: bytes, props=None) -> dict:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("Click payload must be a JSON object")
    raw_event_id = data.get("event_id") or (getattr(props, "message_id", None) if props is not None else None)
    event_id = str(raw_event_id).strip() if raw_event_id is not None else ""
    if not event_id:
        raise ValueError("missing event_id")
    return {
        "event_id": event_id[:64],
        "link_id": int(data["link_id"]),
        "timestamp": datetime.fromisoformat(data["timestamp"]),
        "referrer": data.get("referrer"),
        "ip_hash": str(data["ip_hash"]),
    }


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
                res = db.execute(
                    insert_ignore_stmt(dialect_name, Click, mappings[start : start + _INSERT_CHUNK_SIZE], ["event_id"])
                )
                inserted += max(res.rowcount or 0, 0)
            db.commit()
        channel.basic_ack(delivery_tag=batch[-1][0], multiple=True)
        return inserted
    except OperationalError as exc:
        logger.warning("Transient DB error persisting click batch of %s; requeueing: %s", len(batch), exc)
        time.sleep(_DB_RETRY_SLEEP_SECONDS)
        channel.basic_nack(delivery_tag=batch[-1][0], multiple=True, requeue=True)
        return 0
    except IntegrityError:
        logger.warning("Batch insert hit IntegrityError; falling back to per-row insert")

    inserted = 0
    for idx, (tag, row) in enumerate(batch):
        try:
            with SessionLocal() as db:
                res = db.execute(insert_ignore_stmt(db.get_bind().dialect.name, Click, [row], ["event_id"]))
                db.commit()
            channel.basic_ack(delivery_tag=tag)
            inserted += max(res.rowcount or 0, 0)
        except OperationalError as exc:
            logger.warning(
                "Transient DB error persisting click (delivery_tag=%s); requeueing remaining %s: %s",
                tag,
                len(batch) - idx,
                exc,
            )
            time.sleep(_DB_RETRY_SLEEP_SECONDS)
            for rem_tag, _ in batch[idx:]:
                channel.basic_nack(delivery_tag=rem_tag, requeue=True)
            break
        except IntegrityError as exc:
            logger.warning("Dead-lettering invalid click message (delivery_tag=%s): %s", tag, exc)
            channel.basic_nack(delivery_tag=tag, requeue=False)
    return inserted


def consume_clicks(*, once: bool = False) -> None:
    """Consume click messages from RabbitMQ and write them to the DB in batches."""
    batch_size = settings.click_writer_batch_size
    flush_seconds = settings.click_writer_flush_seconds
    batch: list[tuple[int, dict]] = []
    batch_started = 0.0

    def _on_message(ch, method, props, body: bytes) -> None:
        nonlocal batch_started
        try:
            parsed = _parse_click(body, props)
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("Dropping malformed click message: %s", exc)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return
        if not batch:
            batch_started = time.monotonic()
        batch.append((method.delivery_tag, parsed))
        if len(batch) >= batch_size or (time.monotonic() - batch_started) >= flush_seconds:
            _flush_batch(ch, batch)
            batch.clear()

    def _on_idle_or_stop(ch, force: bool) -> None:
        if batch and (force or (time.monotonic() - batch_started) >= flush_seconds):
            _flush_batch(ch, batch)
            batch.clear()

    run_consumer(
        queue_name=settings.clicks_queue_name,
        declare_fn=declare_clicks_queues,
        on_message=_on_message,
        prefetch_count=batch_size,
        inactivity_timeout=flush_seconds,
        once=once,
        pika_module=pika,
        on_idle_or_stop=_on_idle_or_stop,
        connection_name="snip-click-writer",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ click writer worker")
    parser.add_argument("--once", action="store_true", help="Drain queued clicks and exit")
    args = parser.parse_args()
    consume_clicks(once=args.once)


if __name__ == "__main__":
    main()
