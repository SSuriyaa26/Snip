"""Idempotent worker for link-share notifications, email delivery, and audit logs."""

import argparse
from datetime import datetime
import json
import logging
import smtplib

import pika

from .config import settings
from .database import SessionLocal, insert_ignore_stmt
from .email import build_link_shared_email, format_link_label
from .email_queue import publish_email_event
from .email_worker import email_delivery_values, run_email_fallback
from .models import AuditLog, EmailDelivery, Notification
from .rabbit import publish_retry_message, run_consumer
from .share_queue import declare_share_queues, share_retry_queue_name

logger = logging.getLogger(__name__)


def process_share_event(event: dict) -> dict[str, bool]:
    """Process a link-share event idempotently by event_id.

    Creates at most one Notification, one AuditLog, and one EmailDelivery/email
    even if the same event is delivered multiple times. Outgoing emails are
    dispatched onto email.send so they inherit 10s/1m/10m TTL retries,
    email.dlq, priority ordering, and Admin Retry support.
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

    label = format_link_label(link_code, link_title)
    exp_note = f" (until {exp_iso[:10]})" if exp_iso else ""
    link_url = f"{settings.base_url.rstrip('/')}/links/{link_id}"
    email_subject, email_body = build_link_shared_email(
        name=target_name,
        sharer_name=actor_name,
        link_code=link_code,
        link_title=link_title,
        link_url=link_url,
        expires_at=parsed_exp,
    )
    email_event = {
        "event_id": event_id,
        "type": "email.link_shared",
        "tenant_id": tenant_id,
        "template": "link_shared",
        "to": target_email,
        "subject": email_subject,
        "body": email_body,
        "priority": 5,
    }

    with SessionLocal() as db:
        dialect = db.get_bind().dialect.name
        notif_res = db.execute(
            insert_ignore_stmt(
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
                ["event_id"],
            )
        )
        audit_res = db.execute(
            insert_ignore_stmt(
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
                ["event_id"],
            )
        )
        email_res = db.execute(
            insert_ignore_stmt(
                dialect,
                EmailDelivery,
                email_delivery_values(
                    tenant_id=tenant_id,
                    event_id=event_id,
                    template="link_shared",
                    to=target_email,
                    subject=email_subject,
                    body=email_body,
                    priority=5,
                    routing_key="email.link_shared",
                    status="pending_dispatch",
                ),
                ["event_id"],
            )
        )
        db.commit()
        created_notif = (notif_res.rowcount or 0) > 0
        created_audit = (audit_res.rowcount or 0) > 0
        claimed_email = (email_res.rowcount or 0) > 0
        needs_dispatch = claimed_email
        if not claimed_email:
            # Recover if a previous worker committed the row and crashed before publishing to email.send.
            cur_status = db.query(EmailDelivery.status).filter(EmailDelivery.event_id == event_id).scalar()
            needs_dispatch = cur_status == "pending_dispatch"

    sent_email = False
    if needs_dispatch:
        if publish_email_event(email_event, routing_key="email.link_shared", attempt=1):
            with SessionLocal() as status_db:
                status_db.query(EmailDelivery).filter(
                    EmailDelivery.event_id == event_id,
                    EmailDelivery.status == "pending_dispatch",
                ).update({"status": "queued"}, synchronize_session=False)
                status_db.commit()
            sent_email = True
        else:
            try:
                sent_email = run_email_fallback(email_event, raise_on_error=True) == "sent"
            except Exception:
                # Release claim so links.shared retry can re-attempt without conflating with email.dlq failures.
                with SessionLocal() as cleanup_db:
                    cleanup_db.query(EmailDelivery).filter(
                        EmailDelivery.event_id == event_id,
                        EmailDelivery.status == "failed",
                    ).delete(synchronize_session=False)
                    cleanup_db.commit()
                raise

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
    retry_delays: tuple[float, ...] | list[float] | None = None,
    max_attempts: int | None = None,
) -> str:
    """Consume one link-share event delivery with exponential backoff TTL retries and DLQ."""
    delays = (
        tuple(retry_delays)
        if retry_delays is not None
        else tuple(settings.share_event_retry_delays_seconds)
    )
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
        if attempt < limit and (attempt - 1) < len(delays):
            delay_s = delays[attempt - 1]
            publish_retry_message(
                channel,
                method,
                props,
                body,
                routing_key=share_retry_queue_name(delay_s),
                next_attempt=attempt + 1,
                message_id=str(event["event_id"]),
            )
            return "retried"

        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"


def consume_share_events(*, once: bool = False) -> None:
    """Consume link-share events from RabbitMQ."""
    run_consumer(
        queue_name=settings.share_events_queue_name,
        declare_fn=declare_share_queues,
        on_message=handle_share_delivery,
        once=once,
        pika_module=pika,
        connection_name="snip-share-worker",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ share event worker")
    parser.add_argument("--once", action="store_true", help="Drain queued share events and exit")
    args = parser.parse_args()
    consume_share_events(once=args.once)


if __name__ == "__main__":
    main()
