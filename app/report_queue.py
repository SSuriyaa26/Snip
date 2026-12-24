"""RabbitMQ publisher for asynchronous report generation jobs."""

import json

import pika

from .config import settings
from .rabbit import RabbitPublisher, declare_retry_queues, retry_queue_name


def report_retry_queue_name(delay_seconds: float) -> str:
    """Return the durable TTL retry queue name for a report retry delay."""
    return retry_queue_name(settings.reports_queue_name, delay_seconds)


def declare_report_queues(channel) -> None:
    """Declare the DLQ, quorum report build queue (hard delivery limit), and TTL retry queues."""
    channel.queue_declare(queue=settings.reports_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.reports_queue_name,
        durable=True,
        arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": settings.report_max_attempts,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.reports_dlq_name,
        },
    )
    declare_retry_queues(
        channel,
        prefix=settings.reports_queue_name,
        target_queue=settings.reports_queue_name,
        delays=settings.report_retry_delays_seconds,
    )


_publisher = RabbitPublisher(declare_report_queues, "report")
_on_confirm = _publisher.on_confirm
_get_channel = _publisher.get_channel
close_thread_channel = _publisher.close


def publish_report_job(report_id: int) -> bool:
    """Publish a report build job to RabbitMQ with publisher confirms."""
    payload = json.dumps({"report_id": report_id}, separators=(",", ":")).encode()
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        message_id=f"report-{report_id}",
        headers={"x-attempt": 1},
    )
    return _publisher.publish(
        exchange="",
        routing_key=settings.reports_queue_name,
        body=payload,
        properties=props,
        item_label=str(report_id),
        channel_getter=lambda: _get_channel(),
    )
