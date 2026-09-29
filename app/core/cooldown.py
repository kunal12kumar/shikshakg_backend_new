"""Short Redis cooldowns: "do X at most once per N seconds for this key", used to stop repeat
registrations or reset requests from flooding someone's inbox. Fails open: if Redis is down
the action proceeds (the per-endpoint rate limits still apply)."""

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)


async def acquire_cooldown(redis: Redis, key: str, seconds: int) -> bool:
    """True if the caller may proceed (the key was not set); sets it for `seconds`."""
    try:
        return bool(await redis.set(f"cooldown:{key}", "1", ex=seconds, nx=True))
    except RedisError:
        log.warning("cooldown.unavailable_fail_open", key=key)
        return True
