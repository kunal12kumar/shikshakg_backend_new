"""Redis client factory. Redis holds cache, rate-limit state and the Celery broker, and is never
the source of truth for business data (plan §6, golden rule: PostgreSQL owns state)."""

from redis.asyncio import Redis


def create_redis(url: str) -> Redis:
    client: Redis = Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        health_check_interval=30,
    )
    return client
