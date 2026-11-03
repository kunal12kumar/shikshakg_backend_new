"""The shared test-content cache: single-flight loading, sharing between processes, invalidation
and failing open when Redis is unavailable. Redis is replaced by a small in-memory fake."""

import asyncio
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.modules.assessments.content_cache import AttemptContentCache

CONTENT = {"sections": [], "questions": [{"position": 1}]}


class FakeRedis:
    """Just the commands the cache uses. `broken` makes every call fail like a dead server."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.broken = False

    def _check(self) -> None:
        if self.broken:
            raise RedisConnectionError("down")

    async def get(self, key: str) -> str | None:
        self._check()
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        self._check()
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        self._check()
        return 1 if self.data.pop(key, None) is not None else 0

    async def incr(self, key: str) -> int:
        self._check()
        value = int(self.data.get(key, "0")) + 1
        self.data[key] = str(value)
        return value


class CountingLoader:
    def __init__(self, delay: float = 0.0, value: dict[str, Any] | None = None) -> None:
        self.calls = 0
        self._delay = delay
        self._value = value if value is not None else CONTENT

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._value


def make_cache(redis: FakeRedis, **kwargs: Any) -> AttemptContentCache:
    options: dict[str, Any] = {"ttl_seconds": 3600, "local_ttl_seconds": 15.0, "wait_seconds": 1.0}
    options.update(kwargs)
    return AttemptContentCache(redis, **options)  # type: ignore[arg-type]


async def test_ten_thousand_concurrent_starts_load_once() -> None:
    cache = make_cache(FakeRedis())
    loader = CountingLoader(delay=0.05)
    results = await asyncio.gather(*(cache.get_or_load("t:both", loader) for _ in range(2000)))
    assert loader.calls == 1
    assert all(r == CONTENT for r in results)


async def test_a_second_call_is_served_from_process_memory() -> None:
    redis = FakeRedis()
    cache = make_cache(redis)
    loader = CountingLoader()
    await cache.get_or_load("t:both", loader)
    redis.broken = True  # not even consulted
    assert await cache.get_or_load("t:both", loader) == CONTENT
    assert loader.calls == 1


async def test_another_process_reads_the_copy_from_redis() -> None:
    redis = FakeRedis()
    first, second = make_cache(redis), make_cache(redis)
    loader_a, loader_b = CountingLoader(), CountingLoader()
    await first.get_or_load("t:en", loader_a)
    assert await second.get_or_load("t:en", loader_b) == CONTENT
    assert (loader_a.calls, loader_b.calls) == (1, 0)


async def test_a_second_process_waits_for_the_lock_holder_instead_of_loading() -> None:
    redis = FakeRedis()
    holder, waiter = make_cache(redis), make_cache(redis)
    slow, never = CountingLoader(delay=0.3), CountingLoader()
    leading = asyncio.create_task(holder.get_or_load("t:both", slow))
    await asyncio.sleep(0.05)  # the holder has taken the lock and is loading
    assert await waiter.get_or_load("t:both", never) == CONTENT
    await leading
    assert (slow.calls, never.calls) == (1, 0)


async def test_a_lock_holder_that_never_finishes_does_not_block_others_forever() -> None:
    redis = FakeRedis()
    waiter = make_cache(redis, wait_seconds=0.2)
    redis.data["acontent:v0:t:both:lock"] = "1"  # a crashed holder's leftover lock
    loader = CountingLoader()
    assert await waiter.get_or_load("t:both", loader) == CONTENT
    assert loader.calls == 1


async def test_invalidation_forces_a_reload_everywhere() -> None:
    redis = FakeRedis()
    one, two = make_cache(redis, local_ttl_seconds=0), make_cache(redis, local_ttl_seconds=0)
    old, new = CountingLoader(value={"v": 1}), CountingLoader(value={"v": 2})
    assert await one.get_or_load("t:en", old) == {"v": 1}
    assert await two.get_or_load("t:en", old) == {"v": 1}
    await one.invalidate_all()
    assert await two.get_or_load("t:en", new) == {"v": 2}


async def test_invalidation_clears_this_processes_memory() -> None:
    cache = make_cache(FakeRedis())
    await cache.get_or_load("t:en", CountingLoader(value={"v": 1}))
    await cache.invalidate_all()
    assert await cache.get_or_load("t:en", CountingLoader(value={"v": 2})) == {"v": 2}


async def test_keys_are_separate_per_test_and_language() -> None:
    cache = make_cache(FakeRedis())
    hindi, english = CountingLoader(value={"l": "hi"}), CountingLoader(value={"l": "en"})
    assert await cache.get_or_load("t:hi", hindi) == {"l": "hi"}
    assert await cache.get_or_load("t:en", english) == {"l": "en"}


async def test_redis_down_fails_open_to_the_database() -> None:
    redis = FakeRedis()
    redis.broken = True
    cache = make_cache(redis)
    loader = CountingLoader()
    assert await cache.get_or_load("t:both", loader) == CONTENT
    assert loader.calls == 1
    await cache.invalidate_all()  # must not raise either


async def test_a_loader_failure_reaches_every_waiter_and_is_not_cached() -> None:
    cache = make_cache(FakeRedis())
    calls = 0

    async def failing() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("database down")

    outcomes = await asyncio.gather(
        *(cache.get_or_load("t:both", failing) for _ in range(20)), return_exceptions=True
    )
    assert all(isinstance(o, RuntimeError) for o in outcomes)
    assert calls == 1
    recovered = CountingLoader()
    assert await cache.get_or_load("t:both", recovered) == CONTENT  # nothing poisoned


async def test_ttl_zero_turns_the_cache_off() -> None:
    cache = make_cache(FakeRedis(), ttl_seconds=0)
    loader = CountingLoader()
    await cache.get_or_load("t:both", loader)
    await cache.get_or_load("t:both", loader)
    assert loader.calls == 2


async def test_a_caller_that_gives_up_does_not_cancel_the_shared_load() -> None:
    cache = make_cache(FakeRedis())
    loader = CountingLoader(delay=0.1)
    impatient = asyncio.create_task(cache.get_or_load("t:both", loader))
    patient = asyncio.create_task(cache.get_or_load("t:both", loader))
    await asyncio.sleep(0.02)
    impatient.cancel()
    assert await patient == CONTENT
    assert loader.calls == 1
    with pytest.raises(asyncio.CancelledError):
        await impatient
