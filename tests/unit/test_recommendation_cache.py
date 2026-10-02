"""The recommendation cache: version-based invalidation, fail-open behaviour, and event routing."""

import uuid
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.modules.recommendations.cache import RecommendationCache
from app.platform.outbox.registry import EVENT_ROUTES
from app.workers.celery_app import celery_app

USER = uuid.UUID(int=1)
OTHER = uuid.UUID(int=2)


class FakePipeline:
    def __init__(self, store: dict[str, Any]) -> None:
        self._store = store
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    async def __aenter__(self) -> "FakePipeline":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def get(self, key: str) -> None:
        self._ops.append(("get", (key,)))

    def incr(self, key: str) -> None:
        self._ops.append(("incr", (key,)))

    def expire(self, key: str, seconds: int) -> None:
        self._ops.append(("expire", (key, seconds)))

    async def execute(self) -> list[Any]:
        out: list[Any] = []
        for op, args in self._ops:
            if op == "get":
                value = self._store.get(args[0])
                out.append(value.encode() if isinstance(value, str) else value)
            elif op == "incr":
                self._store[args[0]] = int(self._store.get(args[0], 0)) + 1
                out.append(self._store[args[0]])
            else:
                out.append(True)
        return out


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self.store)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex


class BrokenRedis:
    def pipeline(self, transaction: bool = True) -> Any:
        raise RedisConnectionError("down")

    async def set(self, *_: Any, **__: Any) -> None:
        raise RedisConnectionError("down")


async def test_a_stored_list_is_returned_while_the_version_is_unchanged() -> None:
    cache = RecommendationCache(FakeRedis(), ttl_seconds=60)  # type: ignore[arg-type]
    version, miss = await cache.lookup(USER, "ssc-cgl", "en", 8)
    assert (version, miss) == (0, None)
    await cache.store(USER, "ssc-cgl", "en", 8, version, '{"items": []}')
    assert await cache.lookup(USER, "ssc-cgl", "en", 8) == (0, '{"items": []}')


async def test_bumping_the_version_retires_every_cached_list_of_that_student_only() -> None:
    redis = FakeRedis()
    cache = RecommendationCache(redis, ttl_seconds=60)  # type: ignore[arg-type]
    for user in (USER, OTHER):
        await cache.store(user, "ssc-cgl", "en", 8, 0, "A")
        await cache.store(user, "bpsc", "hi", 5, 0, "B")
    await cache.invalidate(USER)
    assert (await cache.lookup(USER, "ssc-cgl", "en", 8))[1] is None
    assert (await cache.lookup(USER, "bpsc", "hi", 5))[1] is None  # another exam, same student
    assert (await cache.lookup(OTHER, "ssc-cgl", "en", 8))[1] == "A"  # other students untouched


async def test_a_list_computed_before_an_invalidation_cannot_overwrite_it() -> None:
    cache = RecommendationCache(FakeRedis(), ttl_seconds=60)  # type: ignore[arg-type]
    version, _ = await cache.lookup(USER, "ssc-cgl", "en", 8)  # reader sees version 0 ...
    await cache.invalidate(USER)  # ... a change lands while it computes ...
    await cache.store(USER, "ssc-cgl", "en", 8, version, "STALE")  # ... then it stores
    assert (await cache.lookup(USER, "ssc-cgl", "en", 8))[1] is None  # the stale list is not served


async def test_language_and_limit_have_separate_entries_and_the_ttl_is_applied() -> None:
    redis = FakeRedis()
    cache = RecommendationCache(redis, ttl_seconds=123)  # type: ignore[arg-type]
    await cache.store(USER, "ssc-cgl", "en", 8, 0, "EN")
    assert (await cache.lookup(USER, "ssc-cgl", "hi", 8))[1] is None
    assert (await cache.lookup(USER, "ssc-cgl", "en", 3))[1] is None
    assert list(redis.ttls.values()) == [123]


async def test_redis_failures_degrade_to_a_miss_and_never_raise() -> None:
    cache = RecommendationCache(BrokenRedis(), ttl_seconds=60)  # type: ignore[arg-type]
    assert await cache.lookup(USER, "ssc-cgl", "en", 8) == (0, None)
    await cache.store(USER, "ssc-cgl", "en", 8, 0, "x")
    await cache.invalidate(USER)


async def test_no_redis_at_all_is_a_permanent_miss() -> None:
    cache = RecommendationCache(None)
    await cache.store(USER, "ssc-cgl", "en", 8, 0, "x")
    await cache.invalidate(USER)
    assert await cache.lookup(USER, "ssc-cgl", "en", 8) == (0, None)


@pytest.mark.parametrize(
    ("event", "task"),
    [
        ("courses.lecture_completed", "recommendations.handle_lecture_completed"),
        ("commerce.entitlement_changed", "recommendations.handle_entitlement_changed"),
    ],
)
def test_the_invalidating_events_are_routed_to_registered_tasks(event: str, task: str) -> None:
    assert EVENT_ROUTES[event].task == task
    celery_app.loader.import_default_modules()
    assert task in celery_app.tasks


def test_the_purge_is_scheduled_and_registered() -> None:
    celery_app.loader.import_default_modules()
    assert "recommendations.purge_impressions" in celery_app.tasks
    assert any(
        entry["task"] == "recommendations.purge_impressions"
        for entry in celery_app.conf.beat_schedule.values()
    )
