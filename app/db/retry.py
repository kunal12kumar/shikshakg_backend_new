"""Retry for transient PostgreSQL failures: serialization failures (40001) and deadlocks (40P01).

Apply only to functions that run a *whole* transaction and are safe to repeat; the decorated
function must open its own transaction on each attempt.
"""

import asyncio
import functools
import random
from collections.abc import Awaitable, Callable

from sqlalchemy.exc import DBAPIError

from app.core.logging import get_logger

log = get_logger(__name__)

TRANSIENT_SQLSTATES = frozenset({"40001", "40P01"})


def is_transient(exc: BaseException) -> bool:
    if not isinstance(exc, DBAPIError):
        return False
    return getattr(exc.orig, "sqlstate", None) in TRANSIENT_SQLSTATES


def retry_on_transient[**P, R](
    *, attempts: int = 3, base_delay_seconds: float = 0.05
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    if attempts < 1:
        raise ValueError("attempts must be >= 1")

    def decorator(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            for attempt in range(1, attempts + 1):
                try:
                    return await func(*args, **kwargs)
                except DBAPIError as exc:
                    if not is_transient(exc) or attempt == attempts:
                        raise
                    delay = base_delay_seconds * 2 ** (attempt - 1) * (1 + random.random())  # noqa: S311 — jitter, not security
                    log.warning(
                        "db.transient_retry",
                        function=func.__qualname__,
                        attempt=attempt,
                        sqlstate=getattr(exc.orig, "sqlstate", None),
                    )
                    await asyncio.sleep(delay)
            raise AssertionError("unreachable")  # pragma: no cover

        return wrapper

    return decorator
