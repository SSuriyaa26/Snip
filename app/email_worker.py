"""RabbitMQ consumer worker for email delivery with 10s, 1m, 10m retries and email.dlq."""

import argparse
from datetime import timedelta
import json
import logging
import smtplib
import uuid

import pika

from .config import settings
from .database import SessionLocal, insert_ignore_stmt
from .email import send_email_with_response
from .email_queue import declare_email_topology, publish_email_event, retry_queue_name
from .models import EmailDelivery
from .rabbit import run_consumer
from .tokens import utc_now

logger = logging.getLogger(__name__)


def _format_smtp_error(exc: Exception) -> tuple[str, bool]:
    """Return (summary, is_permanent_550) for an SMTP delivery failure."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        first = next(iter(exc.recipients.values()), (550, b"Mailbox unavailable"))
        code, raw = first[0], first[1]
        msg = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        return f"{code} {msg}".strip()[:500], code == 550
    if isinstance(exc, smtplib.SMTPResponseException):
        msg = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return f"{exc.smtp_code} {msg}".strip()[:500], exc.smtp_code == 550
    if isinstance(exc, TimeoutError):
        return f"timeout after {int(settings.email_smtp_timeout_seconds)} s", False
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused", False
    text = str(exc).strip() or exc.__class__.__name__
    return text[:500], False


def enqueue_email(
    db,
    *,
    tenant_id: int | None,
    template: str,
    to: str,
    subject: str,
    body: str,
    priority: int = 5,
    routing_key: str = "email.send",
    event_id: str | None = None,
) -> tuple[dict, str]:
    """Create the queued EmailDelivery record and return (event_dict, routing_key)."""
    eid = event_id or uuid.uuid4().hex
    event = {
        "event_id": eid,
        "type": routing_key,
        "tenant_id": tenant_id,
        "template": template,
        "to": to,
        "subject": subject,
        "body": body,
        "priority": priority,
    }
    row = EmailDelivery(
        tenant_id=tenant_id,
        event_id=eid,
        template=template,
        recipient_email=to,
        subject=subject[:300],
        priority=priority,
        attempts=0,
        max_attempts=settings.email_max_attempts,
        payload_json=json.dumps(event, separators=(",", ":")),
        status="queued",
    )
    db.add(row)
    return event, routing_key


def dispatch_email_event(event: dict, routing_key: str = "email.send") -> None:
    """Publish email event to snip.events; fall back locally if RabbitMQ is unavailable."""
    if not publish_email_event(event, routing_key=routing_key, attempt=1):
        run_email_fallback(event)


def run_email_fallback(event: dict, *, raise_on_error: bool = False) -> str:
    """Single-attempt local fallback when RabbitMQ is down."""
    event_id = str(event["event_id"])[:64]
    with SessionLocal() as db:
        row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
        if row is not None and row.status == "sent":
            return "already_sent"
        if row is not None:
            row.status = "sending"
            row.attempts = max(row.attempts, 1)
            db.commit()

    try:
        resp = send_email_with_response(
            to=str(event["to"]),
            subject=str(event["subject"]),
            body=str(event["body"]),
        )
    except Exception as exc:
        err_msg, _ = _format_smtp_error(exc)
        logger.warning("Local email fallback failed for %s: %s", event_id, err_msg)
        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
            if row is not None and row.status != "sent":
                row.status = "failed"
                row.last_smtp_response = err_msg
                row.next_retry_at = None
                db.commit()
        if raise_on_error:
            raise
        return "failed"

    with SessionLocal() as db:
        row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
        if row is not None:
            row.status = "sent"
            row.sent_at = utc_now()
            row.last_smtp_response = resp
            row.next_retry_at = None
            db.commit()
    return "sent"


def _parse_email_delivery(body: bytes, props) -> tuple[dict, int]:
    event = json.loads(body)
    if not isinstance(event, dict) or not event.get("event_id"):
        raise ValueError("Invalid email event payload")
    for required in ("to", "subject", "body"):
        if required not in event:
            raise KeyError(required)
    headers = getattr(props, "headers", None) or {}
    attempt = max(1, int(headers.get("x-attempt", 1)))
    return event, attempt


def handle_email_delivery(
    channel,
    method,
    props,
    body: bytes,
    *,
    retry_delays: tuple[float, ...] | list[float] | None = None,
    max_attempts: int | None = None,
) -> str:
    """Process one email delivery with idempotency, TTL retries, and DLQ dead-lettering."""
    try:
        event, attempt = _parse_email_delivery(body, props)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Dead-lettering malformed email message: %s", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"

    delays = tuple(retry_delays) if retry_delays is not None else tuple(settings.email_retry_delays_seconds)
    limit = max_attempts or settings.email_max_attempts
    event_id = str(event["event_id"])[:64]
    priority = max(0, min(9, int(event.get("priority", 5))))

    with SessionLocal() as db:
        dialect = db.get_bind().dialect.name
        db.execute(
            insert_ignore_stmt(
                dialect,
                EmailDelivery,
                {
                    "tenant_id": event.get("tenant_id"),
                    "event_id": event_id,
                    "template": str(event.get("template") or "email")[:40],
                    "recipient_email": str(event["to"]),
                    "subject": str(event["subject"])[:300],
                    "priority": priority,
                    "attempts": 0,
                    "max_attempts": limit,
                    "payload_json": json.dumps(event, separators=(",", ":")),
                    "status": "queued",
                },
                ["event_id"],
            )
        )
        db.commit()

        row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
        if row is not None and row.status == "sent":
            channel.basic_ack(delivery_tag=method.delivery_tag)
            return "already_sent"

        if row is not None:
            row.status = "sending"
            row.attempts = max(row.attempts, attempt)
            row.max_attempts = limit
            row.next_retry_at = None
            db.commit()

    try:
        smtp_resp = send_email_with_response(
            to=str(event["to"]),
            subject=str(event["subject"]),
            body=str(event["body"]),
        )
    except Exception as exc:
        err_msg, permanent_550 = _format_smtp_error(exc)
        logger.warning(
            "Email %s (%s) attempt %s/%s failed: %s",
            event_id,
            event["to"],
            attempt,
            limit,
            err_msg,
        )
        can_retry = (not permanent_550) and (attempt < limit) and ((attempt - 1) < len(delays))
        if can_retry:
            delay_s = delays[attempt - 1]
            next_at = utc_now() + timedelta(seconds=delay_s)
            with SessionLocal() as db:
                row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
                if row is not None and row.status != "sent":
                    row.status = "retrying"
                    row.last_smtp_response = err_msg
                    row.next_retry_at = next_at
                    db.commit()

            next_headers = dict(getattr(props, "headers", None) or {})
            next_headers["x-attempt"] = attempt + 1
            retry_props = pika.BasicProperties(
                content_type="application/json",
                delivery_mode=pika.DeliveryMode.Persistent,
                priority=priority,
                message_id=event_id,
                headers=next_headers,
            )
            channel.basic_publish(
                exchange="",
                routing_key=retry_queue_name(delay_s),
                body=body,
                properties=retry_props,
                mandatory=True,
            )
            channel.basic_ack(delivery_tag=method.delivery_tag)
            return "retried"

        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
            if row is not None and row.status != "sent":
                row.status = "failed"
                if permanent_550:
                    row.max_attempts = attempt
                row.last_smtp_response = err_msg
                row.next_retry_at = None
                db.commit()

        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"

    with SessionLocal() as db:
        row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
        if row is not None:
            row.status = "sent"
            row.sent_at = utc_now()
            row.last_smtp_response = smtp_resp
            row.next_retry_at = None
            db.commit()

    channel.basic_ack(delivery_tag=method.delivery_tag)
    return "sent"


def consume_emails(*, once: bool = False) -> None:
    """Consume email delivery jobs from email.send."""
    run_consumer(
        queue_name=settings.email_queue_name,
        declare_fn=declare_email_topology,
        on_message=handle_email_delivery,
        once=once,
        pika_module=pika,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ email worker")
    parser.add_argument("--once", action="store_true", help="Drain queued emails and exit")
    args = parser.parse_args()
    consume_emails(once=args.once)


if __name__ == "__main__":
    main()
