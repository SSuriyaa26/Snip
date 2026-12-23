import logging
import time

from fastapi import HTTPException, Request
from redis import Redis
from redis.exceptions import RedisError

from .config import settings
from .link_helpers import client_ip

logger = logging.getLogger(__name__)

# Atomic O(1) multi-layer sliding-window counter: checks every active layer
# (per-IP, per-IP-per-link, per-link) before incrementing any key so a blocked
# request never burns quota in the other layers.
SLIDING_WINDOW_LUA = """
local window = tonumber(ARGV[1])
local now_ms = tonumber(ARGV[2])

local window_ms = window * 1000
local elapsed_ms = now_ms % window_ms
local weight = (window_ms - elapsed_ms) / window_ms
local remaining = (window_ms - elapsed_ms) / 1000

local layers = math.floor(#KEYS / 2)
local blocked = false
local max_retry_after = 0
local blocked_idx = 0

for i = 1, layers do
    local curr_key = KEYS[(i - 1) * 2 + 1]
    local prev_key = KEYS[(i - 1) * 2 + 2]
    local limit = tonumber(ARGV[2 + i])

    local prev_count = tonumber(redis.call("GET", prev_key) or "0")
    local curr_count = tonumber(redis.call("GET", curr_key) or "0")
    local effective = prev_count * weight + curr_count

    if effective + 1 > limit then
        local retry_after = math.max(1, math.ceil(remaining))
        if prev_count > 0 and curr_count < limit then
            local dt = math.ceil((effective + 1 - limit) * window / prev_count)
            retry_after = math.max(1, math.min(retry_after, dt))
        end
        if not blocked then
            blocked = true
            blocked_idx = i
        end
        if retry_after > max_retry_after then
            max_retry_after = retry_after
        end
    end
end

if blocked then
    return {0, max_retry_after, blocked_idx}
end

for i = 1, layers do
    local curr_key = KEYS[(i - 1) * 2 + 1]
    local new_count = redis.call("INCR", curr_key)
    if new_count == 1 then
        redis.call("EXPIRE", curr_key, window * 2)
    end
end

return {1, 0, 0}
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


def _resolve_limit(override: int | None, default: int | None) -> int | None:
    effective = override if override is not None else default
    return effective if effective is not None and effective > 0 else None


def check_redirect_rate_limit(
    request: Request,
    *,
    code: str | None = None,
    per_link_limit: int | None = None,
    per_ip_link_limit: int | None = None,
    check_ip: bool = True,
    now_ms: int | None = None,
) -> None:
    """Enforce atomic sliding-window redirect rate limits (per-IP, per-IP-per-link, per-link)."""
    if not settings.redirect_rate_limit_enabled:
        return

    window = settings.redirect_rate_window_seconds
    ts_ms = int(time.time() * 1000) if now_ms is None else now_ms
    bucket = ts_ms // (window * 1000)
    ip = client_ip(request)

    keys: list[str] = []
    limits: list[int] = []
    labels: list[str] = []

    if check_ip:
        ip_limit = _resolve_limit(None, settings.redirect_rate_limit)
        if ip_limit is not None:
            keys.extend([f"rate_limits:redirect:{{{ip}}}:{bucket}", f"rate_limits:redirect:{{{ip}}}:{bucket - 1}"])
            limits.append(ip_limit)
            labels.append("ip")

    if code is not None:
        ip_link_limit = _resolve_limit(per_ip_link_limit, settings.redirect_ip_link_rate_limit)
        if ip_link_limit is not None:
            keys.extend(
                [
                    f"rate_limits:redirect_ip_link:{{{ip}:{code}}}:{bucket}",
                    f"rate_limits:redirect_ip_link:{{{ip}:{code}}}:{bucket - 1}",
                ]
            )
            limits.append(ip_link_limit)
            labels.append("ip_link")

        link_limit = _resolve_limit(per_link_limit, settings.redirect_per_link_rate_limit)
        if link_limit is not None:
            keys.extend(
                [
                    f"rate_limits:redirect_link:{{{code}}}:{bucket}",
                    f"rate_limits:redirect_link:{{{code}}}:{bucket - 1}",
                ]
            )
            limits.append(link_limit)
            labels.append("link")

    if not keys:
        return

    try:
        get_redis()
        res = _rate_limit_script(
            keys=keys,
            args=[window, ts_ms, *limits],
        )
        allowed, retry_after = int(res[0]), int(res[1])
        blocked_idx = int(res[2]) if len(res) > 2 else 0
    except RedisError as exc:
        logger.warning("Redis rate limiter unavailable, allowing request: %s", exc)
        return

    if not allowed:
        scope = labels[blocked_idx - 1] if 1 <= blocked_idx <= len(labels) else "redirect"
        raise HTTPException(
            status_code=429,
            detail=f"Too many redirect requests ({scope} limit exceeded). Try again later.",
            headers={"Retry-After": str(retry_after)},
        )
