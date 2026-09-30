"""Cursor (keyset) pagination shared by every list endpoint.

Cursors are opaque, versioned and strictly validated. Keyset pages need a deterministic
order whose last column is unique (usually `id`, which is time-ordered UUIDv7) and an index
matching that order. All key columns must sort in the same direction.
"""

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel
from sqlalchemy import ColumnElement, bindparam, tuple_
from sqlalchemy.orm import QueryableAttribute

from app.core.errors import InvalidCursorError

CURSOR_VERSION = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_CURSOR_LENGTH = 512

type CursorValue = UUID | datetime | int | str

_TAGS: dict[type, str] = {UUID: "u", datetime: "t", int: "i", str: "s"}


def _encode_value(value: CursorValue) -> list[Any]:
    if isinstance(value, bool):
        raise TypeError("booleans are not valid cursor keys")
    if isinstance(value, UUID):
        return ["u", str(value)]
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("cursor datetimes must be timezone-aware")
        return ["t", value.isoformat()]
    if isinstance(value, int):
        return ["i", value]
    if isinstance(value, str):
        return ["s", value]
    raise TypeError(f"unsupported cursor value type: {type(value).__name__}")


def encode_cursor(values: Sequence[CursorValue]) -> str:
    payload = {"v": CURSOR_VERSION, "k": [_encode_value(v) for v in values]}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_value(tag: object, raw: object, expected: type) -> CursorValue:
    if _TAGS.get(expected) != tag:
        raise InvalidCursorError()
    try:
        if expected is UUID and isinstance(raw, str):
            return UUID(raw)
        if expected is datetime and isinstance(raw, str):
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                raise InvalidCursorError()
            return parsed
        if expected is int and isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        if expected is str and isinstance(raw, str):
            return raw
    except ValueError as exc:
        raise InvalidCursorError() from exc
    raise InvalidCursorError()


def decode_cursor(token: str, expected: Sequence[type]) -> tuple[CursorValue, ...]:
    """Decode a cursor produced by `encode_cursor`, requiring exactly the `expected` key types."""
    if not token or len(token) > MAX_CURSOR_LENGTH:
        raise InvalidCursorError()
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(
            base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        )
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise InvalidCursorError() from exc
    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise InvalidCursorError()
    keys = payload.get("k")
    if not isinstance(keys, list) or len(keys) != len(expected):
        raise InvalidCursorError()
    values: list[CursorValue] = []
    for item, expected_type in zip(keys, expected, strict=True):
        if not isinstance(item, list) or len(item) != 2:
            raise InvalidCursorError()
        values.append(_decode_value(item[0], item[1], expected_type))
    return tuple(values)


class PageParams(BaseModel):
    limit: int
    cursor: str | None


def page_params(
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=MAX_CURSOR_LENGTH)] = None,
) -> PageParams:
    return PageParams(limit=limit, cursor=cursor)


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None
    has_more: bool = False


def keyset_after(
    columns: Sequence[ColumnElement[Any] | QueryableAttribute[Any]],
    values: Sequence[CursorValue],
    *,
    descending: bool = True,
) -> ColumnElement[bool]:
    """Row-value comparison `(c1, c2, …) < (v1, v2, …)` that PostgreSQL can answer from an index."""
    if len(columns) != len(values):
        raise ValueError("columns and values must have the same length")
    columns = [c.expression if isinstance(c, QueryableAttribute) else c for c in columns]
    bound = [
        bindparam(None, value, type_=col.type) for col, value in zip(columns, values, strict=True)
    ]
    left, right = tuple_(*columns), tuple_(*bound)
    return left < right if descending else left > right


def build_page[R](
    rows: Sequence[R],
    *,
    limit: int,
    cursor_key: Callable[[R], Sequence[CursorValue]],
) -> tuple[list[R], str | None, bool]:
    """Callers fetch `limit + 1` rows; the extra row only signals that another page exists."""
    has_more = len(rows) > limit
    page = list(rows[:limit])
    next_cursor = encode_cursor(cursor_key(page[-1])) if has_more and page else None
    return page, next_cursor, has_more
