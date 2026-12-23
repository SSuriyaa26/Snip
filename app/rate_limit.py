import logging
import time

from fastapi import HTTPException, Request
from redis import Redis
from redis.exceptions import RedisError

from .config import settings
from .link_helpers import client_ip

logger = logging.getLogger(__name__)

# Atomic O(1) sliding-window counter: blends the previous window's count by the
# remaining overlap with the current window to prevent boundary bursts.
SLIDING_WINDOW_LUA = """
local curr_key = KEYS[1]
local prev_key = KEYS[2]
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])

local window_ms = window * 1000
local elapsed_ms = now_ms % window_ms
local weight = (window_ms - elapsed_ms) / window_ms

local prev_count = tonumber(redis.call("GET", prev_key) or "0")
local curr_count = tonumber(redis.call("GET", curr_key) or "0")
local effective = prev_count * weight + curr_count

if effective + 1 > limit then
    local remaining = (window_ms - elapsed_ms) / 1000
    local retry_after = math.max(1, math.ceil(remaining))
    if prev_count > 0 and curr_count < limit then
        local dt = math.ceil((effective + 1 - limit) * window / prev_count)
        retry_after = math.max(1, math.min(retry_after, dt))
    end
    return {0, retry_after}
end

local new_count = redis.call("INCR", curr_key)
if new_count == 1 then
    redis.call("EXPIRE", curr_key, window * 2)
end
return {1, 0}
"""

_redis_client: Redis | None = None
_rate_limit_script = None


def get_redis() -> Redis:
    """Return a shared Redis client configured from settings."""
    global _redis_client, _rate_limit_script
    if _redis_client is None:
        _redis_client = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        _rate_limit_script = _redis_client.register_script(SLIDING_WINDOW_LUA)
    return _redis_client


def check_redirect_rate_limit(request: Request, now_ms: int | None = None) -> None:
    """Enforce an atomic sliding-window per-IP redirect rate limit via Redis Lua."""
    limit = settings.redirect_rate_limit
    window = settings.redirect_rate_window_seconds
    ts_ms = int(time.time() * 1000) if now_ms is None else now_ms
    bucket = ts_ms // (window * 1000)
    ip = client_ip(request)
    curr_key = f"rate_limits:redirect:{{{ip}}}:{bucket}"
    prev_key = f"rate_limits:redirect:{{{ip}}}:{bucket - 1}"

    try:
        get_redis()
        allowed, retry_after = _rate_limit_script(
            keys=[curr_key, prev_key],
            args=[limit, window, ts_ms],
        )
    except RedisError as exc:
        logger.warning("Redis rate limiter unavailable, allowing request: %s", exc)
        return

    if not int(allowed):
        raise HTTPException(
            status_code=429,
            detail="Too many redirect requests. Try again later.",
            headers={"Retry-After": str(int(retry_after))},
        )
