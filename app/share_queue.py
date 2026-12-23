"""RabbitMQ publisher for link-sharing events."""

import json

import pika

from .config import settings
from .rabbit import RabbitPublisher, declare_retry_queues, retry_queue_name


def share_retry_queue_name(delay_seconds: float) -> str:
    """Return the durable retry queue name for a given share-event TTL delay."""
    return retry_queue_name(settings.share_events_queue_name, delay_seconds)


def declare_share_queues(
    channel,
    *,
    retry_delays: tuple[float, ...] | list[float] | None = None,
) -> None:
    """Declare durable DLQ, main link-share queue, and TTL retry queues."""
    delays = (
        tuple(retry_delays)
        if retry_delays is not None
        else tuple(settings.share_event_retry_delays_seconds)
    )
    channel.queue_declare(queue=settings.share_events_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.share_events_queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.share_events_dlq_name,
        },
    )
    declare_retry_queues(
        channel,
        prefix=settings.share_events_queue_name,
        target_queue=settings.share_events_queue_name,
        delays=delays,
    )


_publisher = RabbitPublisher(declare_share_queues, "share event")
_on_confirm = _publisher.on_confirm
_get_channel = _publisher.get_channel
close_thread_channel = _publisher.close


def publish_share_event(event: dict) -> bool:
    """Publish a link-share event to RabbitMQ with publisher confirms."""
    event_id = str(event["event_id"])
    payload = json.dumps(event, separators=(",", ":")).encode()
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        message_id=event_id,
        headers={"x-attempt": 1},
    )
    return _publisher.publish(
        exchange="",
        routing_key=settings.share_events_queue_name,
        body=payload,
        properties=props,
        item_label=event_id,
        channel_getter=lambda: _get_channel(),
    )
