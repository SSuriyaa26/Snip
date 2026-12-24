"""Shared RabbitMQ confirm-publisher and resilient consumer helpers."""

import logging
import signal
import threading
import time
from typing import Callable

import pika
from pika.exceptions import AMQPError

from .config import settings
from .database import init_db

logger = logging.getLogger(__name__)


def retry_queue_name(prefix: str, delay_seconds: float) -> str:
    """Return a durable TTL retry queue name such as '<prefix>.retry.10s' or '<prefix>.retry.1m'."""
    if delay_seconds < 1:
        return f"{prefix}.retry.{max(1, int(round(delay_seconds * 1000)))}ms"
    secs = int(round(delay_seconds))
    if secs >= 60 and secs % 60 == 0:
        return f"{prefix}.retry.{secs // 60}m"
    return f"{prefix}.retry.{secs}s"


def declare_retry_queues(
    channel,
    *,
    prefix: str,
    target_queue: str,
    delays: tuple[float, ...] | list[float],
) -> None:
    """Declare durable TTL retry queues that dead-letter back into target_queue."""
    for delay_s in delays:
        channel.queue_declare(
            queue=retry_queue_name(prefix, delay_s),
            durable=True,
            arguments={
                "x-message-ttl": max(1, int(round(delay_s * 1000))),
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": target_queue,
            },
        )


def publish_retry_message(
    channel,
    method,
    props,
    body: bytes,
    *,
    routing_key: str,
    next_attempt: int,
    message_id: str | None = None,
    priority: int | None = None,
) -> None:
    """Republish a failed message to a TTL retry queue with incremented x-attempt and ack the original."""
    next_headers = dict(getattr(props, "headers", None) or {})
    next_headers["x-attempt"] = next_attempt
    prop_kwargs = {
        "content_type": "application/json",
        "delivery_mode": pika.DeliveryMode.Persistent,
        "message_id": message_id,
        "headers": next_headers,
    }
    if priority is not None:
        prop_kwargs["priority"] = priority
    channel.basic_publish(
        exchange="",
        routing_key=routing_key,
        body=body,
        properties=pika.BasicProperties(**prop_kwargs),
        mandatory=True,
    )
    channel.basic_ack(delivery_tag=method.delivery_tag)


class RabbitPublisher:
    """Thread-safe persistent RabbitMQ publisher with publisher confirms."""

    def __init__(
        self,
        declare_fn: Callable[[object], None],
        label: str,
        connection_name: str | None = None,
    ) -> None:
        self._declare_fn = declare_fn
        self._label = label
        self._connection_name = connection_name or f"snip-{label.replace(' ', '-')}-publisher"
        self._conn_lock = threading.Lock()
        self._confirm_lock = threading.Lock()
        self._conn: pika.Connection | None = None
        self._channel = None
        self._pending: dict[int, tuple[threading.Event | None, list[bool], Callable[[], None] | None]] = {}

    def fail_pending(self) -> None:
        with self._confirm_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for ev, status, on_fail in items:
            status[0] = False
            if ev is not None:
                ev.set()
            elif on_fail is not None:
                try:
                    on_fail()
                except Exception as exc:
                    logger.warning("Async failure handler failed for %s: %s", self._label, exc)

    def on_confirm(self, method_frame) -> None:
        tag = method_frame.method.delivery_tag
        ok = isinstance(method_frame.method, pika.spec.Basic.Ack)
        multiple = method_frame.method.multiple
        with self._confirm_lock:
            if multiple:
                tags = [k for k in self._pending if k <= tag]
                entries = [self._pending.pop(k) for k in tags]
            else:
                entry = self._pending.pop(tag, None)
                entries = [entry] if entry is not None else []
        for ev, status, on_fail in entries:
            status[0] = ok
            if ev is not None:
                ev.set()
            elif not ok and on_fail is not None:
                try:
                    on_fail()
                except Exception as exc:
                    logger.warning("Async NACK handler failed for %s: %s", self._label, exc)

    def get_channel(self):
        with self._conn_lock:
            if self._conn is not None and not self._conn.is_closed and self._channel is not None and self._channel.is_open:
                return self._channel
            self.fail_pending()
            params = pika.URLParameters(settings.rabbitmq_url)
            params.socket_timeout = 2
            params.client_properties = {"connection_name": self._connection_name}
            self._conn = pika.Connection(params, timeout=2)
            self._channel = self._conn.channel()
            self._declare_fn(self._channel)
            self._channel.confirm_delivery(self.on_confirm)
            return self._channel

    def close(self) -> None:
        with self._conn_lock:
            conn = self._conn
            self._conn = None
            self._channel = None
        self.fail_pending()
        if conn is not None and not conn.is_closed:
            try:
                conn.close()
            except AMQPError:
                pass

    def publish(
        self,
        *,
        exchange: str,
        routing_key: str,
        body: bytes,
        properties: pika.BasicProperties,
        item_label: str,
        channel_getter: Callable[[], object] | None = None,
        wait_for_confirm: bool = True,
        on_async_fail: Callable[[], None] | None = None,
    ) -> bool:
        get_ch = channel_getter or self.get_channel
        for attempt in range(2):
            ev = threading.Event() if wait_for_confirm else None
            status = [False]

            def on_publish(tag: int) -> None:
                with self._confirm_lock:
                    self._pending[tag] = (ev, status, on_async_fail)

            try:
                ch = get_ch()
                ch.basic_publish(
                    exchange=exchange,
                    routing_key=routing_key,
                    body=body,
                    properties=properties,
                    mandatory=True,
                    on_publish=on_publish,
                )
                if not wait_for_confirm:
                    return True
                if ev.wait(timeout=2.0) and status[0]:
                    return True
                raise AMQPError(f"{self._label} publish confirm timed out or was nacked")
            except (AMQPError, TimeoutError, RuntimeError) as exc:
                self.close()
                if attempt == 1:
                    logger.warning("RabbitMQ unavailable for %s %s: %s", self._label, item_label, exc)
        return False


def run_consumer(
    *,
    queue_name: str,
    declare_fn: Callable[[object], None],
    on_message: Callable[[object, object, object, bytes], None],
    prefetch_count: int = 1,
    inactivity_timeout: float = 0.5,
    once: bool = False,
    pika_module=pika,
    on_idle_or_stop: Callable[[object, bool], None] | None = None,
    connection_name: str | None = None,
) -> None:
    """Run a resilient RabbitMQ consumer loop with graceful shutdown and --once drain."""
    init_db()
    running = True

    def _stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while running:
        conn = None
        try:
            params = pika_module.URLParameters(settings.rabbitmq_url)
            params.client_properties = {"connection_name": connection_name or f"snip-{queue_name}-worker"}
            conn = pika_module.BlockingConnection(params)
            ch = conn.channel()
            declare_fn(ch)
            ch.basic_qos(prefetch_count=prefetch_count)

            for method, props, body in ch.consume(
                queue_name,
                inactivity_timeout=inactivity_timeout,
            ):
                if method is not None:
                    on_message(ch, method, props, body)

                if on_idle_or_stop is not None:
                    on_idle_or_stop(ch, method is None or not running)

                if not running:
                    break
                if once and method is None:
                    q = ch.queue_declare(queue=queue_name, passive=True)
                    if q.method.message_count == 0:
                        break

            if on_idle_or_stop is not None:
                on_idle_or_stop(ch, True)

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
