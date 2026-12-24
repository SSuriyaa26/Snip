import json
import logging
import uuid
from datetime import datetime

import pika
from sqlalchemy.exc import IntegrityError, OperationalError

from .config import settings
from .database import SessionLocal
from .models import Click
from .rabbit import RabbitPublisher

logger = logging.getLogger(__name__)


def declare_clicks_queues(channel) -> None:
    """Declare durable clicks.dlq and clicks.write dead-lettering invalid drops to clicks.dlq."""
    channel.queue_declare(queue=settings.clicks_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.clicks_queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.clicks_dlq_name,
        },
    )


_publisher = RabbitPublisher(declare_clicks_queues, "click")
_on_confirm = _publisher.on_confirm
_get_channel = _publisher.get_channel
close_thread_channel = _publisher.close


def persist_click_fallback(
    *,
    event_id: str,
    link_id: int,
    timestamp: datetime,
    referrer: str | None,
    ip_hash: str,
) -> None:
    """Best-effort direct DB click write used when RabbitMQ publish fails."""
    try:
        with SessionLocal() as db:
            db.add(Click(event_id=event_id, link_id=link_id, timestamp=timestamp, referrer=referrer, ip_hash=ip_hash))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
    except OperationalError as exc:
        logger.warning("Click fallback DB write failed for link %s: %s", link_id, exc)


def publish_click(
    *,
    link_id: int,
    timestamp: datetime,
    referrer: str | None,
    ip_hash: str,
    event_id: str | None = None,
) -> bool:
    """Publish a click event to RabbitMQ without blocking the redirect on broker ack."""
    eid = event_id or uuid.uuid4().hex
    payload = json.dumps(
        {
            "event_id": eid,
            "link_id": link_id,
            "timestamp": timestamp.isoformat(),
            "referrer": referrer,
            "ip_hash": ip_hash,
        },
        separators=(",", ":"),
    ).encode()
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        message_id=eid,
    )
    return _publisher.publish(
        exchange="",
        routing_key=settings.clicks_queue_name,
        body=payload,
        properties=props,
        item_label=eid,
        channel_getter=lambda: _get_channel(),
        wait_for_confirm=False,
        on_async_fail=lambda: persist_click_fallback(
            event_id=eid,
            link_id=link_id,
            timestamp=timestamp,
            referrer=referrer,
            ip_hash=ip_hash,
        ),
    )
