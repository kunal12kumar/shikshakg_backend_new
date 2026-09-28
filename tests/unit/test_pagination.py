import base64
import json
import string
import uuid
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.errors import InvalidCursorError
from app.core.pagination import (
    MAX_CURSOR_LENGTH,
    build_page,
    decode_cursor,
    encode_cursor,
)

cursor_values = st.one_of(
    st.uuids(),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.text(alphabet=string.ascii_letters + string.digits, max_size=20),
    st.datetimes(timezones=st.just(UTC)),
)


def _type_of(value: object) -> type:
    for candidate in (uuid.UUID, datetime, int, str):
        if isinstance(value, candidate):
            return candidate
    raise AssertionError(value)


@given(st.lists(cursor_values, min_size=1, max_size=4))
def test_encode_decode_roundtrip(values: list[object]) -> None:
    token = encode_cursor(values)  # type: ignore[arg-type]
    assert decode_cursor(token, [_type_of(v) for v in values]) == tuple(values)


def _raw_token(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()


@pytest.mark.parametrize(
    "token",
    [
        "",
        "!!!not-base64!!!",
        _raw_token(["not", "a", "dict"]),
        _raw_token({"v": 2, "k": [["i", 1]]}),  # unknown version
        _raw_token({"v": 1, "k": [["i", 1], ["i", 2]]}),  # wrong number of keys
        _raw_token({"v": 1, "k": [["s", "abc"]]}),  # wrong type tag
        _raw_token({"v": 1, "k": [["i", True]]}),  # bool is not an int key
        _raw_token({"v": 1, "k": [["i", "12"]]}),  # string posing as int
        "a" * (MAX_CURSOR_LENGTH + 1),
    ],
)
def test_rejects_malformed_or_tampered_cursors(token: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_cursor(token, [int])


def test_rejects_naive_datetimes_both_ways() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        encode_cursor([datetime(2026, 1, 1)])  # noqa: DTZ001 — deliberately naive
    with pytest.raises(InvalidCursorError):
        decode_cursor(_raw_token({"v": 1, "k": [["t", "2026-01-01T00:00:00"]]}), [datetime])


def test_rejects_malformed_uuid() -> None:
    with pytest.raises(InvalidCursorError):
        decode_cursor(_raw_token({"v": 1, "k": [["u", "not-a-uuid"]]}), [uuid.UUID])


def test_build_page_uses_the_extra_row_only_as_a_signal() -> None:
    rows = list(range(11))
    page, cursor, has_more = build_page(rows, limit=10, cursor_key=lambda row: [row])
    assert page == list(range(10))
    assert has_more is True
    assert cursor is not None
    assert decode_cursor(cursor, [int]) == (9,)


def test_build_page_last_page_has_no_cursor() -> None:
    page, cursor, has_more = build_page([1, 2], limit=10, cursor_key=lambda row: [row])
    assert (page, cursor, has_more) == ([1, 2], None, False)
