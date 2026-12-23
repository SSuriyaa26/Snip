from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError

from ..click_queue import publish_click
from ..database import SessionLocal
from ..link_cache import cache_link, get_cached_link
from ..link_helpers import extract_referrer, hash_client_ip
from ..models import Click, Link
from ..rate_limit import check_redirect_rate_limit

router = APIRouter(tags=["redirect"])


def _load_link_from_db(code: str) -> tuple[int, str, bool]:
    with SessionLocal() as db:
        link = db.query(Link.id, Link.destination_url, Link.deleted_at).filter(Link.code == code).first()
    if link is None:
        raise HTTPException(404, "Link not found")
    deleted = link.deleted_at is not None
    cache_link(link_id=link.id, code=code, destination_url=link.destination_url, deleted=deleted)
    return link.id, link.destination_url, deleted


@router.get("/{code}")
def redirect_to_destination(code: str, request: Request):
    check_redirect_rate_limit(request)

    cached = get_cached_link(code)
    link_id, destination_url, deleted = cached if cached is not None else _load_link_from_db(code)
    if deleted:
        raise HTTPException(410, "This link has been deleted")

    now = datetime.now(timezone.utc)
    referrer = extract_referrer(request)
    ip_hash = hash_client_ip(request)
    event_id = uuid.uuid4().hex
    if not publish_click(
        event_id=event_id,
        link_id=link_id,
        timestamp=now,
        referrer=referrer,
        ip_hash=ip_hash,
    ):
        with SessionLocal() as db:
            db.add(Click(event_id=event_id, link_id=link_id, timestamp=now, referrer=referrer, ip_hash=ip_hash))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()

    return RedirectResponse(
        url=destination_url,
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
