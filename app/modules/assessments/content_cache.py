"""Shared copy of a started test's content (sections, questions, translations, media keys).

A test's questions freeze at its first attempt (`locked_at`), so when thousands of students start
the same test the content is the same bytes for all of them. Reading and building it per student
would repeat the same four queries and the same serialisation thousands of times, all at the
second the test opens. This cache turns that into one load:

    process memory (seconds)  ->  Redis (minutes)  ->  PostgreSQL, loaded once

Stampede control, at both levels:
- inside a process, concurrent callers for one key share a single load (one task, many waiters);
- across processes, one holds a short Redis lock and loads, the others poll for the result and
  only load for themselves if it does not show up in time.

Invalidation: question edits (text, status, media) bump a Redis *epoch* that is part of every key,
which retires all cached copies at once; process memory is bounded by its own short TTL. Nothing
here holds per-student data or anything that expires (media URLs are signed per request from the
cached storage keys, never cached).

Redis trouble never fails a request: every Redis error falls back to loading from PostgreSQL.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from prometheus_client import Counter
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

EPOCH_KEY = "acontent:epoch"
_KEY_PREFIX = "acontent"

ATTEMPT_CONTENT_LOOKUPS = Counter(
    "shikshag_attempt_content_lookups_total",
    "Attempt content lookups by where the answer came from",
    ["source"],  # local | redis | loaded | waited | fallback | disabled
)

Loader = Callable[[], Awaitable[dict[str, Any]]]

_LOCAL_MAX_ENTRIES = 256
_LOCK_SECONDS = 15
_WAIT_STEP_SECONDS = 0.05


class AttemptContentCache:
    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int,
        local_ttl_seconds: float,
        wait_seconds: float = 3.0,
    ) -> None:
        self._redis = redis
        self._ttl = ttl_seconds
        self._local_ttl = local_ttl_seconds
        self._wait = wait_seconds
        self._local: dict[str, tuple[float, dict[str, Any]]] = {}
        self._inflight: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def get_or_load(self, name: str, loader: Loader) -> dict[str, Any]:
        """The content under `name`, loading it with `loader` at most once per cache lifetime
        (per process, and per Redis lock holder). `loader` returns JSON-compatible data."""
        if self._ttl == 0:
            ATTEMPT_CONTENT_LOOKUPS.labels("disabled").inc()
            return await loader()
        entry = self._local.get(name)
        if entry is not None and entry[0] > time.monotonic():
            ATTEMPT_CONTENT_LOOKUPS.labels("local").inc()
            return entry[1]
        task = self._inflight.get(name)
        if task is None:
            task = asyncio.create_task(self._fill(name, loader))
            self._inflight[name] = task
            task.add_done_callback(lambda _t: self._inflight.pop(name, None))
        # Shielded: one caller going away (client disconnect) must not cancel the shared load.
        return await asyncio.shield(task)

    async def invalidate_all(self) -> None:
        """Retire every cached copy (shared) and this process's memory. Never raises."""
        self._local.clear()
        try:
            await self._redis.incr(EPOCH_KEY)
        except RedisError:
            log.warning("attempt_content.invalidate_failed")

    async def _fill(self, name: str, loader: Loader) -> dict[str, Any]:
        value = await self._shared(name, loader)
        if self._local_ttl > 0:
            if len(self._local) >= _LOCAL_MAX_ENTRIES:
                self._local.pop(next(iter(self._local)))  # oldest inserted
            self._local[name] = (time.monotonic() + self._local_ttl, value)
        return value

    async def _shared(self, name: str, loader: Loader) -> dict[str, Any]:
        try:
            epoch = await self._redis.get(EPOCH_KEY) or "0"
            key = f"{_KEY_PREFIX}:v{epoch}:{name}"
            cached = await self._redis.get(key)
            if cached is not None:
                ATTEMPT_CONTENT_LOOKUPS.labels("redis").inc()
                return _decode(cached)
            lock = f"{key}:lock"
            if await self._redis.set(lock, "1", ex=_LOCK_SECONDS, nx=True):
                try:
                    value = await loader()
                    await self._store(key, value)
                finally:
                    await self._release(lock)
                ATTEMPT_CONTENT_LOOKUPS.labels("loaded").inc()
                return value
            deadline = time.monotonic() + self._wait
            while time.monotonic() < deadline:
                await asyncio.sleep(_WAIT_STEP_SECONDS)
                cached = await self._redis.get(key)
                if cached is not None:
                    ATTEMPT_CONTENT_LOOKUPS.labels("waited").inc()
                    return _decode(cached)
        except RedisError:
            log.warning("attempt_content.redis_unavailable")
        # No Redis, or the lock holder was too slow: load for ourselves rather than fail.
        ATTEMPT_CONTENT_LOOKUPS.labels("fallback").inc()
        return await loader()

    async def _store(self, key: str, value: dict[str, Any]) -> None:
        # Best effort: the value is already in hand, so a failed write only costs the next caller.
        try:
            await self._redis.set(key, json.dumps(value, separators=(",", ":")), ex=self._ttl)
        except RedisError:
            log.warning("attempt_content.store_failed")

    async def _release(self, lock: str) -> None:
        try:
            await self._redis.delete(lock)
        except RedisError:
            log.warning("attempt_content.unlock_failed")  # the lock expires on its own


def _decode(raw: str) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(raw)
    return value
