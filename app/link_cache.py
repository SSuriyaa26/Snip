import json
import logging

from redis.exceptions import RedisError

from .config import settings
from .rate_limit import get_redis

logger = logging.getLogger(__name__)


def _key(code: str) -> str:
    return f"link:{code}"


def get_cached_link(code: str) -> tuple[int, str, bool] | None:
    """Return (link_id, destination_url, deleted) from Redis, or None on miss/error."""
    try:
        raw = get_redis().get(_key(code))
    except RedisError as exc:
        logger.warning("Redis link cache read failed: %s", exc)
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return int(data["id"]), str(data["destination_url"]), bool(data["deleted"])
    except (ValueError, KeyError, TypeError):
        return None


def cache_link(*, link_id: int, code: str, destination_url: str, deleted: bool) -> None:
    """Write or refresh a link entry in Redis for cache-fill and dual writes."""
    payload = json.dumps(
        {"id": link_id, "destination_url": destination_url, "deleted": deleted},
        separators=(",", ":"),
    )
    try:
        get_redis().set(_key(code), payload, ex=settings.link_cache_ttl_seconds)
    except RedisError as exc:
        logger.warning("Redis link cache write failed for %s: %s", code, exc)


def delete_cached_link(code: str) -> None:
    """Delete a cached link entry from Redis."""
    try:
        get_redis().delete(_key(code))
    except RedisError as exc:
        logger.warning("Redis link cache delete failed for %s: %s", code, exc)
