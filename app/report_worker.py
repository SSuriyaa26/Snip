"""RabbitMQ consumer worker and job executor for asynchronous report generation."""

import argparse
import csv
from datetime import timedelta
import io
import json
import logging

import pika
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .config import settings
from .database import SessionLocal
from .link_helpers import click_counts_by_link, scoped_links_query
from .models import Link, LinkShare, Report, User, Workspace
from .rabbit import run_consumer
from .report_queue import declare_report_queues
from .report_storage import save_report
from .tokens import as_utc, utc_now

logger = logging.getLogger(__name__)


def _csv_cell(value):
    """Prefix leading formula characters so spreadsheet apps do not execute CSV text."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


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

    # Viewers can request a report for a single LinkShare'd link outside their workspaces.
    if not rows and creator.role == "viewer" and link_id is not None:
        now = utc_now()
        shared_q = (
            db.query(Link, Workspace.name)
            .join(Workspace, Workspace.id == Link.workspace_id)
            .join(LinkShare, LinkShare.link_id == Link.id)
            .filter(
                Link.id == link_id,
                Link.deleted_at.is_(None),
                Workspace.tenant_id == creator.tenant_id,
                LinkShare.user_id == creator.id,
                or_(LinkShare.expires_at.is_(None), LinkShare.expires_at > now),
            )
        )
        if workspace_id is not None:
            shared_q = shared_q.filter(Link.workspace_id == workspace_id)
        rows = shared_q.all()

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
                _csv_cell(r["link_id"]),
                _csv_cell(r["code"]),
                _csv_cell(r["short_url"]),
                _csv_cell(r["title"]),
                _csv_cell(r["destination_url"]),
                _csv_cell(r["workspace_id"]),
                _csv_cell(r["workspace_name"]),
                _csv_cell(r["click_count"]),
                _csv_cell(r["created_at"]),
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
        if creator.status in ("disabled", "invite_revoked"):
            raise PermissionError(f"Report creator {report.created_by} is disabled")

        # Atomically claim the queued report so two workers do not generate it concurrently.
        now = utc_now()
        claimed = (
            db.query(Report)
            .filter(Report.id == report_id, Report.status == "queued")
            .update(
                {
                    "status": "running",
                    "started_at": report.started_at if report.started_at is not None else now,
                    "attempts": attempt if attempt is not None else (report.attempts + 1),
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if claimed == 0:
            cur_status = db.query(Report.status).filter(Report.id == report_id).scalar()
            return cur_status or "running"

        db.refresh(report)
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
            # Reset to queued so the next retry attempt can claim it cleanly.
            db.query(Report).filter(Report.id == report_id, Report.status == "running").update(
                {"status": "queued"}, synchronize_session=False
            )
            db.commit()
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
    run_consumer(
        queue_name=settings.reports_queue_name,
        declare_fn=declare_report_queues,
        on_message=handle_report_delivery,
        once=once,
        pika_module=pika,
        connection_name="snip-report-worker",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ report worker")
    parser.add_argument("--once", action="store_true", help="Drain queued reports and exit")
    args = parser.parse_args()
    consume_reports(once=args.once)


if __name__ == "__main__":
    main()
