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
from .rabbit import publish_retry_message, run_consumer
from .tokens import utc_now

logger = logging.getLogger(__name__)

# Never persist plaintext OTPs, temp passwords, or auth links in Postgres.
# RabbitMQ still retries them normally; invite/invite_link re-mint fresh credentials on Admin Retry.
NON_REPLAYABLE_TEMPLATES = frozenset({"otp", "magic_link", "reset_link", "invite", "invite_link"})


def serialize_retry_payload(template: str, body: str, routing_key: str | None = None) -> str | None:
    """Store only the non-column fields needed for Admin replay (None for secret auth/invite templates)."""
    if template in NON_REPLAYABLE_TEMPLATES:
        return None
    payload: dict[str, str] = {"body": body}
    if routing_key:
        payload["type"] = routing_key
    return json.dumps(payload, separators=(",", ":"))


def _format_smtp_error(exc: Exception) -> tuple[str, bool]:
    """Return (summary, is_permanent_5xx) for an SMTP delivery failure."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        first = next(iter(exc.recipients.values()), (550, b"Mailbox unavailable"))
        code, raw = first[0], first[1]
        msg = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        return f"{code} {msg}".strip()[:500], 500 <= int(code) < 600
    if isinstance(exc, smtplib.SMTPResponseException):
        msg = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return f"{exc.smtp_code} {msg}".strip()[:500], 500 <= int(exc.smtp_code) < 600
    if isinstance(exc, TimeoutError):
        return f"timeout after {int(settings.email_smtp_timeout_seconds)} s", False
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused", False
    text = str(exc).strip() or exc.__class__.__name__
    return text[:500], False


def email_delivery_values(
    *,
    tenant_id: int | None,
    event_id: str,
    template: str,
    to: str,
    subject: str,
    body: str,
    priority: int = 5,
    routing_key: str | None = None,
    max_attempts: int | None = None,
    status: str = "queued",
) -> dict:
    """Build the canonical column dict for inserting an EmailDelivery row."""
    return {
        "tenant_id": tenant_id,
        "event_id": event_id[:64],
        "template": template[:40],
        "recipient_email": to,
        "subject": subject[:300],
        "priority": priority,
        "attempts": 0,
        "max_attempts": max_attempts or settings.email_max_attempts,
        "payload_json": serialize_retry_payload(template[:40], body, routing_key),
        "status": status,
    }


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
    db.add(
        EmailDelivery(
            **email_delivery_values(
                tenant_id=tenant_id,
                event_id=eid,
                template=template,
                to=to,
                subject=subject,
                body=body,
                priority=priority,
                routing_key=routing_key,
            )
        )
    )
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
            row.payload_json = None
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
                email_delivery_values(
                    tenant_id=event.get("tenant_id"),
                    event_id=event_id,
                    template=str(event.get("template") or "email"),
                    to=str(event["to"]),
                    subject=str(event["subject"]),
                    body=str(event["body"]),
                    priority=priority,
                    routing_key=str(event.get("type") or "") or None,
                    max_attempts=limit,
                ),
                ["event_id"],
            )
        )
        db.commit()

        # Atomically claim the row so concurrent workers/retries cannot send the same email twice.
        claimed = (
            db.query(EmailDelivery)
            .filter(
                EmailDelivery.event_id == event_id,
                EmailDelivery.status.in_(("pending_dispatch", "queued", "retrying", "failed")),
            )
            .update(
                {
                    "status": "sending",
                    "attempts": attempt,
                    "max_attempts": limit,
                    "next_retry_at": None,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if claimed == 0:
            row = db.query(EmailDelivery.status).filter(EmailDelivery.event_id == event_id).first()
            channel.basic_ack(delivery_tag=method.delivery_tag)
            if row is not None and row[0] == "sent":
                return "already_sent"
            return "already_sending"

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

            publish_retry_message(
                channel,
                method,
                props,
                body,
                routing_key=retry_queue_name(delay_s),
                next_attempt=attempt + 1,
                message_id=event_id,
                priority=priority,
            )
            return "retried"

        with SessionLocal() as db:
            row = db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).first()
            if row is not None and row.status != "sent":
                row.status = "failed"
                if permanent_550:
                    row.max_attempts = attempt
                    row.payload_json = None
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
            row.payload_json = None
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
        connection_name="snip-email-worker",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ email worker")
    parser.add_argument("--once", action="store_true", help="Drain queued emails and exit")
    args = parser.parse_args()
    consume_emails(once=args.once)


if __name__ == "__main__":
    main()
