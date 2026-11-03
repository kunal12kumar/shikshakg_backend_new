"""Distributed rate limiting with GCRA (generic cell rate algorithm) in one atomic Redis script.

A rule of `limit` requests per `period` allows a burst of `limit`, then one request every
`period / limit`. Redis' own clock is used, so API instances never disagree about time.

Keys combine a scope with an identity (user id, hashed email, client IP). IP-only limits must
stay generous: a whole campus or mobile carrier can share one address (plan §10).

When Redis is unavailable the limiter fails open and logs it: a short Redis outage should not
lock every student out.
"""

import hashlib
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.requests import Request

from app.core.errors import RateLimitedError
from app.core.logging import get_logger

log = get_logger(__name__)

_GCRA_LUA = """
local key = KEYS[1]
local interval = tonumber(ARGV[1])
local period = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local tat = tonumber(redis.call('GET', key))
if tat == nil or tat < now then
  tat = now
end
local new_tat = tat + interval * cost
local allow_at = new_tat - period
if allow_at > now then
  return {0, math.ceil(allow_at - now), 0}
end
redis.call('SET', key, tostring(new_tat), 'PX', math.max(math.ceil(new_tat - now), 1))
return {1, 0, math.floor((period - (new_tat - now)) / interval)}
"""


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    limit: int
    period_seconds: float

    def __post_init__(self) -> None:
        if self.limit < 1 or self.period_seconds <= 0:
            raise ValueError("limit must be >= 1 and period_seconds > 0")

    @property
    def period_ms(self) -> float:
        return self.period_seconds * 1000

    @property
    def interval_ms(self) -> float:
        return self.period_ms / self.limit


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: float
    remaining: int


class RateLimiter:
    def __init__(self, redis: Redis, *, prefix: str = "rl") -> None:
        self._prefix = prefix
        self._script = redis.register_script(_GCRA_LUA)

    def _key(self, scope: str, identity: str) -> str:
        # Hash identities so emails and IPs are not stored in Redis key names.
        digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
        return f"{self._prefix}:{scope}:{digest}"

    async def hit(
        self, scope: str, identity: str, rule: RateLimitRule, *, cost: int = 1
    ) -> RateLimitDecision:
        allowed, retry_ms, remaining = await self._script(
            keys=[self._key(scope, identity)],
            args=[rule.interval_ms, rule.period_ms, cost],
        )
        return RateLimitDecision(
            allowed=bool(allowed),
            retry_after_seconds=int(retry_ms) / 1000,
            remaining=int(remaining),
        )


def client_ip(request: Request) -> str:
    """The client address, trusting only as many X-Forwarded-For hops as are configured."""
    hops: int = request.app.state.settings.TRUSTED_PROXY_HOPS
    if hops > 0:
        forwarded = request.headers.get("x-forwarded-for", "")
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


_BASELINE_EXEMPT = ("/payments/webhooks/razorpay",)  # signed by the gateway, not a client


async def baseline_limit(request: Request) -> None:
    """The floor under every /api/v1 route (see `BASELINE_LIMIT_PER_*`). A request with no token
    only counts against its address; one with a token counts against both. Like the other limits
    it fails open when Redis is down."""
    if request.url.path.endswith(_BASELINE_EXEMPT):
        return
    settings = request.app.state.settings
    if settings.BASELINE_LIMIT_PER_IP:
        rule = RateLimitRule(limit=settings.BASELINE_LIMIT_PER_IP, period_seconds=60)
        await enforce_rate_limit(request, "baseline.ip", client_ip(request), rule)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if settings.BASELINE_LIMIT_PER_TOKEN and scheme.lower() == "bearer" and token.strip():
        rule = RateLimitRule(limit=settings.BASELINE_LIMIT_PER_TOKEN, period_seconds=60)
        await enforce_rate_limit(request, "baseline.token", token.strip(), rule)


def rate_limit(
    scope: str,
    rule: RateLimitRule,
    key: Callable[[Request], str] = client_ip,
) -> Callable[[Request], Awaitable[None]]:
    """FastAPI dependency factory: `Depends(rate_limit("auth.login", RateLimitRule(10, 60)))`."""

    async def dependency(request: Request) -> None:
        await enforce_rate_limit(request, scope, key(request), rule)

    return dependency


async def enforce_rate_limit(
    request: Request, scope: str, identity: str, rule: RateLimitRule
) -> None:
    """Raise RateLimitedError (429) when `identity` has used up `rule` in `scope`. For limits
    keyed by something in the request body (e.g. the email being signed in), call this from
    the handler after validation."""
    limiter: RateLimiter = request.app.state.rate_limiter
    try:
        decision = await limiter.hit(scope, identity, rule)
    except RedisError:
        log.warning("rate_limit.unavailable_fail_open", scope=scope)
        return
    if not decision.allowed:
        retry_after = max(1, math.ceil(decision.retry_after_seconds))
        raise RateLimitedError(
            details={"retry_after_seconds": retry_after},
            headers={"Retry-After": str(retry_after)},
        )
