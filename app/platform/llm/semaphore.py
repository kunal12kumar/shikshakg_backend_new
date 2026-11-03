"""Cross-process concurrency limit for Bedrock calls (plan §12.2: "global Bedrock concurrency
semaphore (Redis)").

A sorted set holds one member per live holder, scored by lease expiry. Expired members are swept
on every acquire, so a worker that dies while holding a slot frees it when its lease runs out.
Redis' own clock is used, so workers never disagree about time.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis

_ACQUIRE_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[1]) then
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) * 2)
  return 1
end
return 0
"""


class SemaphoreTimeoutError(Exception):
    """No slot became free within the wait budget."""


class DistributedSemaphore:
    def __init__(
        self, redis: Redis, *, name: str = "bedrock", limit: int, lease_seconds: float = 120.0
    ) -> None:
        if limit < 1 or lease_seconds <= 0:
            raise ValueError("limit must be >= 1 and lease_seconds > 0")
        self._redis = redis
        self._key = f"semaphore:{name}"
        self._limit = limit
        self._lease_ms = int(lease_seconds * 1000)

    async def try_acquire(self) -> str | None:
        token = uuid.uuid4().hex
        granted = await self._redis.eval(  # type: ignore[misc]
            _ACQUIRE_LUA, 1, self._key, str(self._limit), str(self._lease_ms), token
        )
        return token if int(granted) == 1 else None

    async def release(self, token: str) -> None:
        await self._redis.zrem(self._key, token)

    @asynccontextmanager
    async def slot(self, *, wait_seconds: float = 30.0) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        token = await self.try_acquire()
        while token is None:
            if loop.time() >= deadline:
                raise SemaphoreTimeoutError(f"no {self._key} slot within {wait_seconds}s")
            await asyncio.sleep(0.05 + random.random() * 0.05)  # noqa: S311 — jitter only
            token = await self.try_acquire()
        try:
            yield
        finally:
            await self.release(token)
