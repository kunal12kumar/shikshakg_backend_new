import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core import ids
from app.core.ids import uuid7, uuid7_datetime
from app.core.time import utcnow


def test_version_and_variant_follow_rfc_9562() -> None:
    value = uuid7()
    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_ids_are_unique_and_monotonic_within_a_process() -> None:
    values = [uuid7() for _ in range(20_000)]
    assert len(set(values)) == len(values)
    assert values == sorted(values)


def test_embedded_timestamp_is_creation_time() -> None:
    before = utcnow()
    value = uuid7()
    after = utcnow()
    embedded = uuid7_datetime(value)
    # millisecond precision: allow for truncation below `before`
    assert before - timedelta(milliseconds=2) <= embedded <= after + timedelta(milliseconds=2)


def test_counter_overflow_within_one_millisecond_keeps_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen_ns = time.time_ns()
    monkeypatch.setattr(ids, "time", SimpleNamespace(time_ns=lambda: frozen_ns))
    monkeypatch.setattr(ids, "_last_ms", 0)
    monkeypatch.setattr(ids, "_counter", 0)
    values = [uuid7() for _ in range(10_000)]  # more than the 12-bit counter holds
    assert values == sorted(values)
    assert len(set(values)) == len(values)


def test_backwards_clock_step_keeps_order(monkeypatch: pytest.MonkeyPatch) -> None:
    now_ns = time.time_ns()
    clock = SimpleNamespace(time_ns=lambda: now_ns)
    monkeypatch.setattr(ids, "time", clock)
    monkeypatch.setattr(ids, "_last_ms", 0)
    first = uuid7()
    clock.time_ns = lambda: now_ns - 5_000_000_000  # clock jumps back five seconds
    second = uuid7()
    assert second > first


def test_uuid7_datetime_rejects_other_versions() -> None:
    with pytest.raises(ValueError, match="UUIDv7"):
        uuid7_datetime(uuid.uuid4())
