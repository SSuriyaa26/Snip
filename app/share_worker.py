"""Idempotent worker for link-share notifications, email delivery, and audit logs."""

import argparse
from datetime import datetime
import json
import logging
import signal
import smtplib
import time

import pika
from pika.exceptions import AMQPError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .config import settings
from .database import SessionLocal, init_db
from .email import send_link_shared_email
from .models import AuditLog, EmailDelivery, Notification
from .share_queue import declare_share_queues
from .tokens import utc_now

logger = logging.getLogger(__name__)


def _insert_ignore(dialect_name: str, model, values: dict):
    if dialect_name == "postgresql":
        return pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=["event_id"])
    if dialect_name == "sqlite":
        return sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=["event_id"])
    raise ValueError(f"Unsupported SQL dialect: {dialect_name}")


def process_share_event(event: dict) -> dict[str, bool]:
    """Process a link-share event idempotently by event_id.

    Creates at most one Notification, one AuditLog, and one EmailDelivery/email
    even if the same event is delivered multiple times.
    """
    event_id = str(event["event_id"])[:64]
    tenant_id = int(event["tenant_id"])
    actor_id = int(event["actor_id"])
    actor_name = str(event["actor_name"])
    target_user_id = int(event["target_user_id"])
    target_email = str(event["target_email"])
    target_name = str(event["target_name"])
    link_id = int(event["link_id"])
    link_code = str(event["link_code"])
    link_title = event.get("link_title")
    expires_at_raw = event.get("expires_at")
    parsed_exp = (
        expires_at_raw
        if isinstance(expires_at_raw, datetime)
        else (datetime.fromisoformat(expires_at_raw) if expires_at_raw else None)
    )
    exp_iso = parsed_exp.isoformat() if parsed_exp is not None else None

    label = f"{link_title} (/{link_code})" if link_title else f"/{link_code}"
    exp_note = f" (until {exp_iso[:10]})" if exp_iso else ""
    email_subject = f"{actor_name} shared {label} with you on Snip"

    with SessionLocal() as db:
        dialect = db.get_bind().dialect.name
        notif_res = db.execute(
            _insert_ignore(
                dialect,
                Notification,
                {
                    "tenant_id": tenant_id,
                    "user_id": target_user_id,
                    "event_id": event_id,
                    "type": "link_shared",
                    "link_id": link_id,
                    "title": f"{actor_name} shared {label}",
                    "message": f"{actor_name} shared /{link_code} with you{exp_note}.",
                },
            )
        )
        audit_res = db.execute(
            _insert_ignore(
                dialect,
                AuditLog,
                {
                    "tenant_id": tenant_id,
                    "actor_id": actor_id,
                    "target_user_id": target_user_id,
                    "link_id": link_id,
                    "event_id": event_id,
                    "action": "link.shared",
                    "details": json.dumps(
                        {
                            "link_code": link_code,
                            "target_email": target_email,
                            "expires_at": exp_iso,
                        },
                        separators=(",", ":"),
                    ),
                },
            )
        )
        email_res = db.execute(
            _insert_ignore(
                dialect,
                EmailDelivery,
                {
                    "event_id": event_id,
                    "recipient_email": target_email,
                    "subject": email_subject,
                    "status": "sending",
                },
            )
        )
        db.commit()
        created_notif = (notif_res.rowcount or 0) > 0
        created_audit = (audit_res.rowcount or 0) > 0
        claimed_email = (email_res.rowcount or 0) > 0

    sent_email = False
    if claimed_email:
        try:
            link_url = f"{settings.base_url.rstrip('/')}/links/{link_id}"
            send_link_shared_email(
                to=target_email,
                name=target_name,
                sharer_name=actor_name,
                link_code=link_code,
                link_title=link_title,
                link_url=link_url,
                expires_at=parsed_exp,
            )
            sent_email = True
        except Exception:
            with SessionLocal() as cleanup_db:
                cleanup_db.query(EmailDelivery).filter(
                    EmailDelivery.event_id == event_id,
                    EmailDelivery.status == "sending",
                ).delete(synchronize_session=False)
                cleanup_db.commit()
            raise

        with SessionLocal() as done_db:
            done_db.query(EmailDelivery).filter(EmailDelivery.event_id == event_id).update(
                {"status": "sent", "sent_at": utc_now()},
                synchronize_session=False,
            )
            done_db.commit()

    return {
        "notification_created": created_notif,
        "audit_created": created_audit,
        "email_sent": sent_email,
    }


def run_share_event_fallback(event: dict) -> None:
    """Best-effort local fallback when RabbitMQ is unavailable."""
    try:
        process_share_event(event)
    except (OSError, smtplib.SMTPException) as exc:
        logger.warning("Share email delivery skipped/failed in local fallback: %s", exc)


def handle_share_delivery(
    channel,
    method,
    props,
    body: bytes,
    *,
    max_attempts: int | None = None,
) -> str:
    """Consume one link-share event delivery with retry and DLQ handling."""
    limit = max_attempts or settings.share_event_max_attempts
    try:
        event = json.loads(body)
        if not isinstance(event, dict) or not event.get("event_id"):
            raise ValueError("Invalid share event payload")
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Dead-lettering malformed share event: %s", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"

    headers = getattr(props, "headers", None) or {}
    attempt = max(1, int(headers.get("x-attempt", 1)))

    try:
        process_share_event(event)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        return "processed"
    except Exception as exc:
        logger.warning("Share event %s attempt %s/%s failed: %s", event["event_id"], attempt, limit, exc)
        if attempt < limit:
            next_headers = dict(headers)
            next_headers["x-attempt"] = attempt + 1
            retry_props = pika.BasicProperties(
                content_type="application/json",
                delivery_mode=pika.DeliveryMode.Persistent,
                message_id=str(event["event_id"]),
                headers=next_headers,
            )
            channel.basic_publish(
                exchange="",
                routing_key=settings.share_events_queue_name,
                body=body,
                properties=retry_props,
                mandatory=True,
            )
            channel.basic_ack(delivery_tag=method.delivery_tag)
            return "retried"

        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"


def consume_share_events(*, once: bool = False) -> None:
    """Consume link-share events from RabbitMQ."""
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
            params = pika.URLParameters(settings.rabbitmq_url)
            conn = pika.BlockingConnection(params)
            ch = conn.channel()
            declare_share_queues(ch)
            ch.basic_qos(prefetch_count=1)

            for method, props, body in ch.consume(
                settings.share_events_queue_name,
                inactivity_timeout=0.5,
            ):
                if method is not None:
                    handle_share_delivery(ch, method, props, body)

                if not running:
                    break
                if once and method is None:
                    q = ch.queue_declare(queue=settings.share_events_queue_name, passive=True)
                    if q.method.message_count == 0:
                        break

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


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ share event worker")
    parser.add_argument("--once", action="store_true", help="Drain queued share events and exit")
    args = parser.parse_args()
    consume_share_events(once=args.once)


if __name__ == "__main__":
    main()
