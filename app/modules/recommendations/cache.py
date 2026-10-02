"""Redis cache for served recommendation lists, invalidated by events.

A list is cached per (student, exam, language, limit) for a few minutes. Invalidation never
searches for keys: each student has a **version counter**, every cached entry records the version
it was computed under, and an entry is valid only while the counter still equals that version.
Bumping the counter (an attempt analysed, a lecture completed, an entitlement changed, feedback
given) retires every cached list of that student at once, for every exam.

The version is read *before* the list is computed and stored with it, so a change that lands while
a list is being built makes that list stale on arrival instead of overwriting the invalidation.
Redis failures never break a request: a failed read is a miss, a failed write is skipped, a failed
bump is logged (the short TTL is the backstop).
"""

import uuid

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

log = get_logger(__name__)

_VERSION_TTL_SECONDS = 30 * 24 * 3600  # a counter nobody reads for a month can lapse safely


class RecommendationCache:
    def __init__(self, redis: Redis | None, *, ttl_seconds: int = 300) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    @staticmethod
    def _version_key(user_id: uuid.UUID) -> str:
        return f"rec:ver:{user_id}"

    @staticmethod
    def _entry_key(user_id: uuid.UUID, slug: str, language: str, limit: int) -> str:
        return f"rec:{user_id}:{slug}:{language}:{limit}"

    async def lookup(
        self, user_id: uuid.UUID, slug: str, language: str, limit: int
    ) -> tuple[int, str | None]:
        """(current version, cached JSON if it is still valid). One round trip."""
        if self._redis is None:
            return 0, None
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                pipe.get(self._version_key(user_id))
                pipe.get(self._entry_key(user_id, slug, language, limit))
                raw_version, raw_entry = await pipe.execute()
        except RedisError:
            log.warning("recommendations.cache_unavailable", op="lookup")
            return 0, None
        version = int(raw_version) if raw_version is not None else 0
        if raw_entry is None:
            return version, None
        text = raw_entry.decode() if isinstance(raw_entry, bytes) else str(raw_entry)
        stored, _, body = text.partition("|")
        return (version, body) if stored == str(version) else (version, None)

    async def store(
        self, user_id: uuid.UUID, slug: str, language: str, limit: int, version: int, body: str
    ) -> None:
        if self._redis is None:
            return
        try:
            await self._redis.set(
                self._entry_key(user_id, slug, language, limit),
                f"{version}|{body}",
                ex=self._ttl,
            )
        except RedisError:
            log.warning("recommendations.cache_unavailable", op="store")

    async def invalidate(self, user_id: uuid.UUID) -> None:
        """Retire every cached list of this student."""
        if self._redis is None:
            return
        try:
            key = self._version_key(user_id)
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, _VERSION_TTL_SECONDS)
                await pipe.execute()
        except RedisError:
            log.warning("recommendations.cache_unavailable", op="invalidate")
