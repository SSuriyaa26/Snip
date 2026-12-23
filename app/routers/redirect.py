import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError

from ..click_queue import publish_click
from ..database import SessionLocal
from ..link_cache import cache_link, get_cached_link_entry
from ..link_helpers import extract_referrer, hash_client_ip
from ..models import Click, Link
from ..rate_limit import check_redirect_rate_limit
from ..tokens import utc_now

router = APIRouter(tags=["redirect"])


def _load_link_from_db(code: str) -> tuple[int, str, bool, int | None, int | None]:
    with SessionLocal() as db:
        link = (
            db.query(
                Link.id,
                Link.destination_url,
                Link.deleted_at,
                Link.rate_limit_per_link,
                Link.rate_limit_per_ip_per_link,
            )
            .filter(Link.code == code)
            .first()
        )
    if link is None:
        raise HTTPException(404, "Link not found")
    deleted = link.deleted_at is not None
    cache_link(
        link_id=link.id,
        code=code,
        destination_url=link.destination_url,
        deleted=deleted,
        rate_limit_per_link=link.rate_limit_per_link,
        rate_limit_per_ip_per_link=link.rate_limit_per_ip_per_link,
    )
    return (
        link.id,
        link.destination_url,
        deleted,
        link.rate_limit_per_link,
        link.rate_limit_per_ip_per_link,
    )


@router.get("/{code}")
def redirect_to_destination(code: str, request: Request):
    cached = get_cached_link_entry(code)
    if cached is not None:
        link_id, destination_url, deleted, rl_link, rl_ip_link = cached
        check_redirect_rate_limit(
            request,
            code=code,
            per_link_limit=rl_link,
            per_ip_link_limit=rl_ip_link,
        )
    else:
        # Enforce global per-IP limit before hitting Postgres on cache misses / 404 floods.
        check_redirect_rate_limit(request)
        link_id, destination_url, deleted, rl_link, rl_ip_link = _load_link_from_db(code)
        check_redirect_rate_limit(
            request,
            code=code,
            per_link_limit=rl_link,
            per_ip_link_limit=rl_ip_link,
            check_ip=False,
        )

    if deleted:
        raise HTTPException(410, "This link has been deleted")

    now = utc_now()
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
