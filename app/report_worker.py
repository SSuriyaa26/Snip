"""RabbitMQ consumer worker and job executor for asynchronous report generation."""

import argparse
import csv
from datetime import timedelta
import io
import json
import logging
import signal
import time

import pika
from pika.exceptions import AMQPError
from sqlalchemy.orm import Session

from .config import settings
from .database import SessionLocal, init_db
from .link_helpers import click_counts_by_link, scoped_links_query
from .models import Link, Report, User
from .report_queue import declare_report_queues
from .report_storage import save_report
from .tokens import as_utc, utc_now

logger = logging.getLogger(__name__)


def _build_report_payload(
    db: Session,
    creator: User,
    *,
    report_id: int,
    workspace_id: int | None,
    link_id: int | None,
    fmt: str,
) -> bytes:
    query = scoped_links_query(db, creator, workspace_id).filter(Link.deleted_at.is_(None))
    if link_id is not None:
        query = query.filter(Link.id == link_id)
    rows = query.order_by(Link.id.desc()).all()

    counts = click_counts_by_link(db, [link.id for link, _ in rows])
    base = settings.short_base_url.rstrip("/")
    records = [
        {
            "link_id": link.id,
            "code": link.code,
            "short_url": f"{base}/{link.code}",
            "title": link.title or "",
            "destination_url": link.destination_url,
            "workspace_id": link.workspace_id,
            "workspace_name": ws_name,
            "click_count": counts.get(link.id, 0),
            "created_at": as_utc(link.created_at).isoformat() if link.created_at else "",
        }
        for link, ws_name in rows
    ]

    if fmt == "json":
        payload = {
            "report_id": report_id,
            "generated_at": utc_now().isoformat(),
            "total_links": len(records),
            "total_clicks": sum(r["click_count"] for r in records),
            "links": records,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "link_id",
            "code",
            "short_url",
            "title",
            "destination_url",
            "workspace_id",
            "workspace_name",
            "click_count",
            "created_at",
        ]
    )
    for r in records:
        writer.writerow(
            [
                r["link_id"],
                r["code"],
                r["short_url"],
                r["title"],
                r["destination_url"],
                r["workspace_id"],
                r["workspace_name"],
                r["click_count"],
                r["created_at"],
            ]
        )
    return buf.getvalue().encode("utf-8")


def generate_report(report_id: int, *, attempt: int | None = None) -> str:
    """Execute one attempt of report generation. Raises on generation errors."""
    with SessionLocal() as db:
        report = db.get(Report, report_id)
        if report is None:
            raise LookupError(f"Report {report_id} not found")
        if report.status == "ready":
            return "ready"
        creator = db.get(User, report.created_by)
        if creator is None:
            raise LookupError(f"Report creator {report.created_by} not found")

        report.status = "running"
        if report.started_at is None:
            report.started_at = utc_now()
        report.attempts = attempt if attempt is not None else (report.attempts + 1)
        db.commit()

        workspace_id = report.workspace_id
        link_id = report.link_id
        fmt = report.format
        token = report.download_token

        try:
            payload = _build_report_payload(
                db,
                creator,
                report_id=report_id,
                workspace_id=workspace_id,
                link_id=link_id,
                fmt=fmt,
            )
            storage_key = f"report_{report_id}_{token[:12]}.{fmt}"
            save_report(storage_key, payload)
            now = utc_now()
            report.status = "ready"
            report.storage_key = storage_key
            report.error = None
            report.completed_at = now
            report.expires_at = now + timedelta(days=settings.report_ttl_days)
            db.commit()
            return "ready"
        except Exception:
            db.rollback()
            raise


def _mark_report_failed(report_id: int, exc: Exception, *, attempt: int) -> None:
    with SessionLocal() as db:
        report = db.get(Report, report_id)
        if report is None:
            return
        report.status = "failed"
        report.attempts = max(report.attempts, attempt)
        report.error = str(exc)[:500]
        report.completed_at = utc_now()
        db.commit()


def run_report_with_retries(report_id: int, *, max_attempts: int | None = None) -> str:
    """In-process fallback runner that retries up to max_attempts before failing."""
    limit = max_attempts or settings.report_max_attempts
    for attempt in range(1, limit + 1):
        try:
            return generate_report(report_id, attempt=attempt)
        except Exception as exc:
            logger.warning("Report %s attempt %s/%s failed: %s", report_id, attempt, limit, exc)
            if attempt >= limit:
                _mark_report_failed(report_id, exc, attempt=attempt)
                return "failed"
    return "failed"


def _parse_report_message(body: bytes, props) -> tuple[int, int]:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("Report payload must be a JSON object")
    report_id = int(data["report_id"])
    headers = getattr(props, "headers", None) or {}
    raw_attempt = headers.get("x-attempt", data.get("attempt", 1))
    attempt = max(1, int(raw_attempt))
    return report_id, attempt


def handle_report_delivery(
    channel,
    method,
    props,
    body: bytes,
    *,
    max_attempts: int | None = None,
) -> str:
    """Process one RabbitMQ delivery with up to max_attempts before dead-lettering."""
    limit = max_attempts or settings.report_max_attempts
    try:
        report_id, attempt = _parse_report_message(body, props)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Dead-lettering malformed report message: %s", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"

    try:
        generate_report(report_id, attempt=attempt)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        return "ready"
    except Exception as exc:
        logger.warning("Report %s attempt %s/%s threw: %s", report_id, attempt, limit, exc)
        if attempt < limit:
            next_headers = dict(getattr(props, "headers", None) or {})
            next_headers["x-attempt"] = attempt + 1
            retry_props = pika.BasicProperties(
                content_type="application/json",
                delivery_mode=pika.DeliveryMode.Persistent,
                message_id=getattr(props, "message_id", None) or f"report-{report_id}",
                headers=next_headers,
            )
            channel.basic_publish(
                exchange="",
                routing_key=settings.reports_queue_name,
                body=body,
                properties=retry_props,
                mandatory=True,
            )
            channel.basic_ack(delivery_tag=method.delivery_tag)
            return "retried"

        _mark_report_failed(report_id, exc, attempt=attempt)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"


def consume_reports(*, once: bool = False) -> None:
    """Consume report jobs from RabbitMQ, retrying up to 3 times before DLQ."""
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
            declare_report_queues(ch)
            ch.basic_qos(prefetch_count=1)

            for method, props, body in ch.consume(
                settings.reports_queue_name,
                inactivity_timeout=0.5,
            ):
                if method is not None:
                    handle_report_delivery(ch, method, props, body)

                if not running:
                    break
                if once and method is None:
                    q = ch.queue_declare(queue=settings.reports_queue_name, passive=True)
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
    parser = argparse.ArgumentParser(description="Snip RabbitMQ report worker")
    parser.add_argument("--once", action="store_true", help="Drain queued reports and exit")
    args = parser.parse_args()
    consume_reports(once=args.once)


if __name__ == "__main__":
    main()
