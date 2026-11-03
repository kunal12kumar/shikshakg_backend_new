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


def _app_with_baseline(limiter: RateLimiter, *, per_token: int, per_ip: int, hops: int = 0) -> FastAPI:
    from fastapi import APIRouter

    from app.core.rate_limit import baseline_limit

    app = FastAPI()
    install_exception_handlers(app)
    app.state.settings = SimpleNamespace(
        TRUSTED_PROXY_HOPS=hops, BASELINE_LIMIT_PER_TOKEN=per_token, BASELINE_LIMIT_PER_IP=per_ip
    )
    app.state.rate_limiter = limiter
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(baseline_limit)])

    @router.get("/anything")
    async def anything() -> dict[str, bool]:
        return {"ok": True}

    @router.post("/payments/webhooks/razorpay")
    async def webhook() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(router)
    return app


async def test_the_baseline_limits_a_token_without_touching_other_tokens(redis_client: Redis) -> None:
    app = _app_with_baseline(RateLimiter(redis_client), per_token=3, per_ip=1000)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        mine = {"Authorization": "Bearer token-one"}
        codes = [(await client.get("/api/v1/anything", headers=mine)).status_code for _ in range(4)]
        theirs = await client.get("/api/v1/anything", headers={"Authorization": "Bearer token-two"})
        blocked = await client.get("/api/v1/anything", headers=mine)
    assert codes == [200, 200, 200, 429]
    assert theirs.status_code == 200
    assert blocked.json()["error"]["code"] == "rate_limited" and int(blocked.headers["Retry-After"]) >= 1


async def test_the_baseline_limits_an_address_and_reads_the_forwarded_one_behind_a_proxy(
    redis_client: Redis,
) -> None:
    app = _app_with_baseline(RateLimiter(redis_client), per_token=0, per_ip=3, hops=1)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        def via(ip: str) -> dict[str, str]:
            return {"X-Forwarded-For": f"203.0.113.9, {ip}"}  # the last entry is the balancer's view

        first = [(await client.get("/api/v1/anything", headers=via("198.51.100.1"))).status_code for _ in range(4)]
        other = await client.get("/api/v1/anything", headers=via("198.51.100.2"))
        forged = await client.get("/api/v1/anything", headers={"X-Forwarded-For": "198.51.100.2, 198.51.100.1"})
    assert first == [200, 200, 200, 429]
    assert other.status_code == 200  # another address has its own allowance
    assert forged.status_code == 429  # a client cannot pick its address by writing the header


async def test_the_baseline_can_be_turned_off_and_never_covers_the_gateway_webhook(
    redis_client: Redis,
) -> None:
    off = _app_with_baseline(RateLimiter(redis_client), per_token=0, per_ip=0)
    async with AsyncClient(transport=ASGITransport(app=off), base_url="http://test") as client:
        assert {(await client.get("/api/v1/anything")).status_code for _ in range(5)} == {200}
    tight = _app_with_baseline(RateLimiter(redis_client), per_token=1, per_ip=1)
    async with AsyncClient(transport=ASGITransport(app=tight), base_url="http://test") as client:
        codes = [(await client.post("/api/v1/payments/webhooks/razorpay")).status_code for _ in range(5)]
    assert codes == [200] * 5
