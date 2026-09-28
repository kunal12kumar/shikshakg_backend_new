"""UUIDv7 identifiers (RFC 9562), generated in the application.

Layout: 48-bit Unix milliseconds | version 7 | 12-bit counter | variant | 62 random bits.
The 12-bit field is a per-process counter seeded randomly each millisecond, so ids created by
one process are strictly increasing even within the same millisecond. Ids from different
processes are unique (62 random bits) but only roughly time-ordered, which is all keyset
pagination needs: `id` is a total order and a stable tiebreaker.
"""

import os
import threading
import time
import uuid
from datetime import UTC, datetime

_lock = threading.Lock()
_last_ms = 0
_counter = 0

_COUNTER_MAX = 0xFFF
_RAND_B_MASK = (1 << 62) - 1
_MS_MASK = (1 << 48) - 1


def uuid7() -> uuid.UUID:
    global _last_ms, _counter
    with _lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _last_ms:
            _last_ms = now_ms
            # Seed in the lower half so a burst in one millisecond has room before overflow.
            _counter = int.from_bytes(os.urandom(2)) & 0x7FF
        else:
            # Same millisecond, or the clock stepped backwards: keep the last timestamp and
            # count up so ordering stays monotonic.
            _counter += 1
            if _counter > _COUNTER_MAX:
                _last_ms += 1
                _counter = 0
        ms = _last_ms
        counter = _counter
    rand_b = int.from_bytes(os.urandom(8)) & _RAND_B_MASK
    value = ((ms & _MS_MASK) << 80) | (0x7 << 76) | (counter << 64) | (0b10 << 62) | rand_b
    return uuid.UUID(int=value)


def uuid7_datetime(value: uuid.UUID) -> datetime:
    """The creation time embedded in a UUIDv7 (millisecond precision)."""
    if value.version != 7:
        raise ValueError("not a UUIDv7")
    return datetime.fromtimestamp((value.int >> 80) / 1000, tz=UTC)
