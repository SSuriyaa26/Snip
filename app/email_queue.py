"""RabbitMQ publisher, topology declaration, and DLQ replay for emails."""

import json
import logging

import pika
from pika.exceptions import AMQPError

from .config import settings
from .rabbit import RabbitPublisher, declare_retry_queues, retry_queue_name as _retry_queue_name

logger = logging.getLogger(__name__)


def retry_queue_name(delay_seconds: float) -> str:
    """Return the durable email retry queue name for a given TTL delay."""
    return _retry_queue_name("email", delay_seconds)


def declare_email_topology(
    channel,
    *,
    retry_delays: tuple[float, ...] | list[float] | None = None,
) -> None:
    """Declare snip.events exchange, email.send, retry TTL queues, and email.dlq."""
    delays = tuple(retry_delays) if retry_delays is not None else tuple(settings.email_retry_delays_seconds)
    channel.exchange_declare(
        exchange=settings.email_exchange_name,
        exchange_type="topic",
        durable=True,
    )
    channel.queue_declare(queue=settings.email_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.email_queue_name,
        durable=True,
        arguments={
            "x-max-priority": 10,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.email_dlq_name,
        },
    )
    channel.queue_bind(
        queue=settings.email_queue_name,
        exchange=settings.email_exchange_name,
        routing_key="email.#",
    )
    channel.queue_bind(
        queue=settings.email_queue_name,
        exchange=settings.email_exchange_name,
        routing_key="user.invited",
    )
    declare_retry_queues(
        channel,
        prefix="email",
        target_queue=settings.email_queue_name,
        delays=delays,
    )


_publisher = RabbitPublisher(declare_email_topology, "email")
_on_confirm = _publisher.on_confirm
_get_channel = _publisher.get_channel
close_thread_channel = _publisher.close


def publish_email_event(
    event: dict,
    *,
    routing_key: str = "email.send",
    exchange: str | None = None,
    attempt: int = 1,
) -> bool:
    """Publish an email event to RabbitMQ with publisher confirms."""
    event_id = str(event["event_id"])
    payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        priority=max(0, min(9, int(event.get("priority", 5)))),
        message_id=event_id,
        headers={"x-attempt": attempt},
    )
    return _publisher.publish(
        exchange=settings.email_exchange_name if exchange is None else exchange,
        routing_key=routing_key,
        body=payload,
        properties=props,
        item_label=event_id,
        channel_getter=lambda: _get_channel(),
    )


def remove_from_email_dlq(event_id: str) -> bool:
    """Acknowledge and remove all matching event_id copies from email.dlq, requeueing others."""
    conn = None
    removed = False
    requeue_tags: list[int] = []
    try:
        params = pika.URLParameters(settings.rabbitmq_url)
        params.socket_timeout = 2
        params.client_properties = {"connection_name": "snip-email-dlq-cleanup"}
        conn = pika.BlockingConnection(params)
        ch = conn.channel()
        declare_email_topology(ch)
        q = ch.queue_declare(queue=settings.email_dlq_name, passive=True)
        for _ in range(q.method.message_count):
            method, props, body = ch.basic_get(queue=settings.email_dlq_name, auto_ack=False)
            if method is None:
                break
            msg_event_id = getattr(props, "message_id", None)
            if not msg_event_id:
                try:
                    msg_event_id = json.loads(body).get("event_id")
                except (ValueError, TypeError, AttributeError):
                    msg_event_id = None
            if msg_event_id == event_id:
                ch.basic_ack(delivery_tag=method.delivery_tag)
                removed = True
            else:
                requeue_tags.append(method.delivery_tag)
        for tag in requeue_tags:
            ch.basic_nack(delivery_tag=tag, requeue=True)
        return removed
    except AMQPError as exc:
        logger.warning("Could not inspect email.dlq for %s: %s", event_id, exc)
        return removed
    finally:
        if conn is not None and not conn.is_closed:
            try:
                conn.close()
            except AMQPError:
                pass


def retry_email_event(event: dict) -> bool:
    """Republish directly to email.send first, then clear any matching copy from email.dlq."""
    published = publish_email_event(
        event,
        routing_key=settings.email_queue_name,
        exchange="",
        attempt=1,
    )
    if published:
        remove_from_email_dlq(str(event["event_id"]))
    return published
