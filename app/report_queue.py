"""RabbitMQ publisher for asynchronous report generation jobs."""

import json
import logging
import threading

import pika
from pika.exceptions import AMQPError

from .config import settings

logger = logging.getLogger(__name__)

_conn_lock = threading.Lock()
_confirm_lock = threading.Lock()
_conn: pika.Connection | None = None
_channel = None
_pending: dict[int, tuple[threading.Event, list[bool]]] = {}


def declare_report_queues(channel) -> None:
    """Declare the durable dead-letter queue and main report build queue."""
    channel.queue_declare(queue=settings.reports_dlq_name, durable=True)
    channel.queue_declare(
        queue=settings.reports_queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.reports_dlq_name,
        },
    )


def _fail_pending() -> None:
    with _confirm_lock:
        items = list(_pending.values())
        _pending.clear()
    for ev, status in items:
        status[0] = False
        ev.set()


def _on_confirm(method_frame) -> None:
    tag = method_frame.method.delivery_tag
    ok = isinstance(method_frame.method, pika.spec.Basic.Ack)
    multiple = method_frame.method.multiple
    with _confirm_lock:
        if multiple:
            tags = [k for k in _pending if k <= tag]
            entries = [_pending.pop(k) for k in tags]
        else:
            entry = _pending.pop(tag, None)
            entries = [entry] if entry is not None else []
    for ev, status in entries:
        status[0] = ok
        ev.set()


def _get_channel():
    global _conn, _channel
    with _conn_lock:
        if _conn is not None and not _conn.is_closed and _channel is not None and _channel.is_open:
            return _channel
        _fail_pending()
        params = pika.URLParameters(settings.rabbitmq_url)
        params.socket_timeout = 2
        _conn = pika.Connection(params, timeout=2)
        _channel = _conn.channel()
        declare_report_queues(_channel)
        _channel.confirm_delivery(_on_confirm)
        return _channel


def close_thread_channel() -> None:
    """Close the shared RabbitMQ report publisher connection, if open."""
    global _conn, _channel
    with _conn_lock:
        conn = _conn
        _conn = None
        _channel = None
    _fail_pending()
    if conn is not None and not conn.is_closed:
        try:
            conn.close()
        except AMQPError:
            pass


def publish_report_job(report_id: int) -> bool:
    """Publish a report build job to RabbitMQ with publisher confirms."""
    payload = json.dumps({"report_id": report_id}, separators=(",", ":")).encode()
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent,
        message_id=f"report-{report_id}",
        headers={"x-attempt": 1},
    )

    for attempt in range(2):
        ev = threading.Event()
        status = [False]

        def on_publish(tag: int) -> None:
            with _confirm_lock:
                _pending[tag] = (ev, status)

        try:
            ch = _get_channel()
            ch.basic_publish(
                exchange="",
                routing_key=settings.reports_queue_name,
                body=payload,
                properties=props,
                mandatory=True,
                on_publish=on_publish,
            )
            if ev.wait(timeout=2.0) and status[0]:
                return True
            raise AMQPError("Report publish confirm timed out or was nacked")
        except (AMQPError, TimeoutError, RuntimeError) as exc:
            close_thread_channel()
            if attempt == 1:
                logger.warning("RabbitMQ unavailable for report %s, falling back to local executor: %s", report_id, exc)
    return False
