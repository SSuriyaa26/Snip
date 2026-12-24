"""RabbitMQ consumer worker for 30-day delayed Trash link erasure (trash.erase)."""

import argparse
from datetime import datetime
import json
import logging
import time

import pika
from sqlalchemy.exc import OperationalError

from .config import settings
from .database import SessionLocal
from .link_cache import delete_cached_link
from .minio_storage import minio
from .models import AuditLog, Click, Link, LinkShare, Notification, Report
from .rabbit import run_consumer
from .tokens import as_utc
from .trash_queue import declare_trash_queues

logger = logging.getLogger(__name__)


def _delete_qr_object(code: str) -> None:
    try:
        minio.remove_object(settings.minio_bucket, f"{code}.png")
    except Exception as exc:
        logger.warning("Could not delete QR object for %s: %s", code, exc)


def erase_trashed_link(
    link_id: int,
    expected_deleted_at: datetime | None = None,
    expected_delete_version: int | None = None,
) -> str:
    """Hard-delete a trashed link unless it was restored or deleted again more recently."""
    code_to_uncache: str | None = None
    with SessionLocal() as db:
        link = db.get(Link, link_id)
        if link is None:
            return "already_gone"
        if link.deleted_at is None:
            return "skipped_restored"

        if expected_delete_version is not None:
            if (link.delete_version or 0) != expected_delete_version:
                return "skipped_newer_delete"
        elif expected_deleted_at is not None:
            actual_ts = as_utc(link.deleted_at)
            expected_ts = as_utc(expected_deleted_at)
            if abs((actual_ts - expected_ts).total_seconds()) > 1.0:
                return "skipped_newer_delete"

        code_to_uncache = link.code
        db.query(LinkShare).filter(LinkShare.link_id == link_id).delete(synchronize_session=False)
        db.query(Click).filter(Click.link_id == link_id).delete(synchronize_session=False)
        db.query(Report).filter(Report.link_id == link_id).update({"link_id": None}, synchronize_session=False)
        db.query(Notification).filter(Notification.link_id == link_id).update(
            {"link_id": None}, synchronize_session=False
        )
        db.query(AuditLog).filter(AuditLog.link_id == link_id).update({"link_id": None}, synchronize_session=False)
        db.delete(link)
        db.commit()

    if code_to_uncache:
        delete_cached_link(code_to_uncache)
        _delete_qr_object(code_to_uncache)
    return "erased"


def _parse_trash_message(body: bytes) -> tuple[int, datetime | None, int | None]:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("Trash erase payload must be a JSON object")
    link_id = int(data["link_id"])
    raw_deleted_at = data.get("deleted_at")
    expected_deleted_at = datetime.fromisoformat(raw_deleted_at) if raw_deleted_at else None
    raw_version = data.get("delete_version")
    expected_delete_version = int(raw_version) if raw_version is not None else None
    return link_id, expected_deleted_at, expected_delete_version


def handle_trash_delivery(channel, method, _props, body: bytes) -> str:
    """Consume one expired trash.erase message: skip if restored, else hard-delete."""
    try:
        link_id, expected_deleted_at, expected_delete_version = _parse_trash_message(body)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Dead-lettering malformed trash.erase message: %s", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"

    try:
        result = erase_trashed_link(link_id, expected_deleted_at, expected_delete_version)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        return result
    except OperationalError as exc:
        logger.warning("Transient DB error erasing trashed link %s; requeueing: %s", link_id, exc)
        time.sleep(1.0)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
        return "requeued"
    except Exception as exc:
        logger.warning("Failed erasing trashed link %s: %s", link_id, exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return "dead_lettered"


def consume_trash_erase(*, once: bool = False) -> None:
    """Consume expired trash erasure messages from trash.erase."""
    run_consumer(
        queue_name=settings.trash_erase_queue_name,
        declare_fn=declare_trash_queues,
        on_message=handle_trash_delivery,
        once=once,
        pika_module=pika,
        connection_name="snip-trash-worker",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Snip RabbitMQ trash erase worker")
    parser.add_argument("--once", action="store_true", help="Drain expired trash.erase messages and exit")
    args = parser.parse_args()
    consume_trash_erase(once=args.once)


if __name__ == "__main__":
    main()
