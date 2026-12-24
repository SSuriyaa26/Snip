"""RabbitMQ publisher for 30-day delayed Trash erasure (snip.delay -> trash.erase)."""

from datetime import datetime
import json
import uuid

import pika

from .config import settings
from .rabbit import RabbitPublisher
from .tokens import as_utc


def trash_ttl_ms(override_ms: int | None = None) -> int:
    if override_ms is not None:
        return max(1, int(override_ms))
    if settings.trash_delay_ttl_ms is not None:
        return max(1, int(settings.trash_delay_ttl_ms))
    return settings.trash_retention_days * 86_400_000


def declare_trash_queues(channel, *, ttl_ms: int | None = None) -> None:
    """Declare durable trash.erase.dlq, trash.erase, and 30-day TTL snip.delay."""
    channel.queue_declare(queue=settings.trash_erase_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.trash_erase_queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.trash_erase_dlq_name,
        },
    )
    channel.queue_declare(
        queue=settings.trash_delay_queue_name,
        durable=True,
        arguments={
            "x-message-ttl": trash_ttl_ms(ttl_ms),
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.trash_erase_queue_name,
        },
    )


_publisher = RabbitPublisher(declare_trash_queues, "trash delay")
_on_confirm = _publisher.on_confirm
_get_channel = _publisher.get_channel
close_thread_channel = _publisher.close


def publish_trash_delay(link_id: int, deleted_at: datetime, delete_version: int | None = None) -> bool:
    """Publish a delayed trash-erase message to snip.delay with publisher confirms."""
    event_id = uuid.uuid4().hex
    body: dict[str, object] = {
        "event_id": event_id,
        "link_id": link_id,
        "deleted_at": as_utc(deleted_at).isoformat(),
    }
    if delete_version is not None:
        body["delete_version"] = delete_version
    payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        message_id=event_id,
    )
    return _publisher.publish(
        exchange="",
        routing_key=settings.trash_delay_queue_name,
        body=payload,
        properties=props,
        item_label=str(link_id),
        channel_getter=lambda: _get_channel(),
    )
