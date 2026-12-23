import json
import logging

from redis.exceptions import RedisError

from .config import settings
from .rate_limit import get_redis

logger = logging.getLogger(__name__)


def _key(code: str) -> str:
    return f"link:{code}"


def _parse_optional_int(value) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (ValueError, TypeError):
        return None


def get_cached_link_entry(code: str) -> tuple[int, str, bool, int | None, int | None] | None:
    """Return (link_id, destination_url, deleted, rate_limit_per_link, rate_limit_per_ip_per_link) from Redis."""
    try:
        raw = get_redis().get(_key(code))
    except RedisError as exc:
        logger.warning("Redis link cache read failed: %s", exc)
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return (
            int(data["id"]),
            str(data["destination_url"]),
            bool(data["deleted"]),
            _parse_optional_int(data.get("rate_limit_per_link")),
            _parse_optional_int(data.get("rate_limit_per_ip_per_link")),
        )
    except (ValueError, KeyError, TypeError):
        return None


def get_cached_link(code: str) -> tuple[int, str, bool] | None:
    """Return (link_id, destination_url, deleted) from Redis, or None on miss/error."""
    entry = get_cached_link_entry(code)
    return entry[:3] if entry is not None else None


def cache_link(
    *,
    link_id: int,
    code: str,
    destination_url: str,
    deleted: bool,
    rate_limit_per_link: int | None = None,
    rate_limit_per_ip_per_link: int | None = None,
) -> None:
    """Write or refresh a link entry in Redis for cache-fill and dual writes."""
    payload = json.dumps(
        {
            "id": link_id,
            "destination_url": destination_url,
            "deleted": deleted,
            "rate_limit_per_link": rate_limit_per_link,
            "rate_limit_per_ip_per_link": rate_limit_per_ip_per_link,
        },
        separators=(",", ":"),
    )
    try:
        get_redis().set(_key(code), payload, ex=settings.link_cache_ttl_seconds)
    except RedisError as exc:
        logger.warning("Redis link cache write failed for %s: %s", code, exc)


def cache_link_out(out, *, deleted: bool = False) -> None:
    """Dual-write a serialized LinkOut into Redis."""
    cache_link(
        link_id=out.id,
        code=out.code,
        destination_url=out.destination_url,
        deleted=deleted,
        rate_limit_per_link=out.rate_limit_per_link,
        rate_limit_per_ip_per_link=out.rate_limit_per_ip_per_link,
    )


def delete_cached_link(code: str) -> None:
    """Delete a cached link entry from Redis."""
    try:
        get_redis().delete(_key(code))
    except RedisError as exc:
        logger.warning("Redis link cache delete failed for %s: %s", code, exc)
