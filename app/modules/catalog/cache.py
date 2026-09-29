"""Versioned cache for public catalog reads (plan §6: cache public, non-authorization data only).

Keys embed a global catalog version. Every admin write bumps the version after its transaction
commits, which makes all older keys unreachable at once. The TTL is only a backstop for the
case where Redis was down during the bump. Redis failures never fail a read: the loader runs.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

VERSION_KEY = "catalog:version"


class CatalogCache:
    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def get_or_load(self, name: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        """`loader` must return JSON-compatible data (e.g. `model_dump(mode="json")`)."""
        if self._ttl == 0:
            return await loader()
        try:
            version = await self._redis.get(VERSION_KEY) or "0"
            key = f"catalog:v{version}:{name}"
            cached = await self._redis.get(key)
        except RedisError:
            log.warning("catalog.cache_unavailable")
            return await loader()
        if cached is not None:
            return json.loads(cached)
        value = await loader()
        try:
            await self._redis.set(key, json.dumps(value, separators=(",", ":")), ex=self._ttl)
        except RedisError:
            log.warning("catalog.cache_write_failed")
        return value

    async def invalidate(self) -> None:
        try:
            await self._redis.incr(VERSION_KEY)
        except RedisError:
            log.error("catalog.cache_invalidation_failed_ttl_backstop")
