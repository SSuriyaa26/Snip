import json
import logging
import threading
import uuid
from datetime import datetime

import pika
from pika.exceptions import AMQPError

from .config import settings

logger = logging.getLogger(__name__)

_conn_lock = threading.Lock()
_confirm_lock = threading.Lock()
_conn: pika.Connection | None = None
_channel = None
_pending: dict[int, tuple[threading.Event, list[bool]]] = {}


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
        _channel.queue_declare(queue=settings.clicks_queue_name, durable=True)
        _channel.confirm_delivery(_on_confirm)
        return _channel


def close_thread_channel() -> None:
    """Close the shared RabbitMQ publisher connection, if open."""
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


def publish_click(
    *,
    link_id: int,
    timestamp: datetime,
    referrer: str | None,
    ip_hash: str,
    event_id: str | None = None,
) -> bool:
    """Publish a click event to the durable RabbitMQ queue.

    Returns True when confirmed by RabbitMQ, False if RabbitMQ is unavailable
    so the caller can fall back to a synchronous DB insert.
    """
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
                routing_key=settings.clicks_queue_name,
                body=payload,
                properties=props,
                mandatory=True,
                on_publish=on_publish,
            )
            if ev.wait(timeout=2.0) and status[0]:
                return True
            raise AMQPError("Publish confirm timed out or was nacked")
        except (AMQPError, TimeoutError, RuntimeError) as exc:
            close_thread_channel()
            if attempt == 1:
                logger.warning("RabbitMQ unavailable, falling back to DB write: %s", exc)
    return False
