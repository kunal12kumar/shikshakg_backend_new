import asyncio
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.core.errors import install_exception_handlers
from app.core.rate_limit import RateLimiter, RateLimitRule, rate_limit
from app.core.redis import create_redis


async def test_allows_the_burst_then_blocks_with_retry_after(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    rule = RateLimitRule(limit=5, period_seconds=60)
    decisions = [await limiter.hit("auth.login", "student@example.com", rule) for _ in range(6)]
    assert [d.allowed for d in decisions] == [True] * 5 + [False]
    assert [d.remaining for d in decisions[:5]] == [4, 3, 2, 1, 0]
    assert 0 < decisions[5].retry_after_seconds <= 12  # one slot frees every 60 / 5 seconds


async def test_identities_and_scopes_are_independent(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    rule = RateLimitRule(limit=1, period_seconds=60)
    assert (await limiter.hit("auth.login", "a@example.com", rule)).allowed
    assert (await limiter.hit("auth.login", "b@example.com", rule)).allowed
    assert (await limiter.hit("auth.reset", "a@example.com", rule)).allowed
    assert not (await limiter.hit("auth.login", "a@example.com", rule)).allowed


async def test_is_atomic_under_concurrency(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    rule = RateLimitRule(limit=10, period_seconds=60)
    decisions = await asyncio.gather(
        *(limiter.hit("ai.generate", "user-1", rule) for _ in range(50))
    )
    assert sum(d.allowed for d in decisions) == 10


async def test_identities_are_not_stored_in_plain_text(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    await limiter.hit("auth.login", "student@example.com", RateLimitRule(5, 60))
    keys = [key async for key in redis_client.scan_iter("rl:*")]
    assert keys
    assert all("student@example.com" not in key for key in keys)


def _app_with_limit(limiter: RateLimiter) -> FastAPI:
    app = FastAPI()
    install_exception_handlers(app)
    app.state.settings = SimpleNamespace(TRUSTED_PROXY_HOPS=0)
    app.state.rate_limiter = limiter

    @app.get("/limited", dependencies=[Depends(rate_limit("test.limited", RateLimitRule(2, 60)))])
    async def limited() -> dict[str, bool]:
        return {"ok": True}

    return app


async def test_dependency_returns_429_envelope_with_retry_after(redis_client: Redis) -> None:
    transport = ASGITransport(app=_app_with_limit(RateLimiter(redis_client)))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        statuses = [(await client.get("/limited")).status_code for _ in range(2)]
        blocked = await client.get("/limited")
    assert statuses == [200, 200]
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limited"
    assert int(blocked.headers["Retry-After"]) >= 1


async def test_fails_open_when_redis_is_down() -> None:
    unreachable = create_redis("redis://127.0.0.1:1/0")
    try:
        transport = ASGITransport(app=_app_with_limit(RateLimiter(unreachable)))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/limited")
        assert response.status_code == 200
    finally:
        await unreachable.aclose()
