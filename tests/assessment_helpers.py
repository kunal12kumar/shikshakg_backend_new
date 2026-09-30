"""Shared setup for test-engine tests: a published paper turned into a published test, and an
entitlement for a student, all through the real admin API."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.commerce_helpers import create_active_product
from tests.helpers import bearer
from tests.question_helpers import failed_items, import_records, pyq_record

Sessions = async_sessionmaker[AsyncSession]
PAPER = "SSC_CGL_2024_T1_S1"
CORRECT = "D"  # the answer key of every question pyq_record builds by default
WRONG = "A"
FORBIDDEN_BEFORE_SUBMIT = {"correct_options", "explanation", "answer", "correct_answer"}


def paper_records(code: str, year: int, count: int) -> list[dict[str, Any]]:
    """`count` bilingual PYQs: odd numbers are History, even numbers Polity."""
    records: list[dict[str, Any]] = []
    for n in range(1, count + 1):
        history = n % 2 == 1
        kwargs: dict[str, Any] = (
            {"subject": "history", "topic": "mauryan_empire", "subtopic": "mauryan_capital"}
            if history
            else {"subject": "polity", "topic": "fundamental_rights", "subtopic": None}
        )
        for language in ("hi", "en"):
            records.append(pyq_record(n, language=language, paper=code, year=year, **kwargs))
    return records


async def import_paper(
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
    code: str = PAPER,
    *,
    year: int = 2024,
    count: int = 6,
    publish_paper: bool = True,
) -> None:
    job = await import_records(
        client, staff, session_factory, paper_records(code, year, count), publish=True
    )
    assert job["failed_count"] == 0, [
        i["error"] for i in await failed_items(client, staff, job["id"])
    ][:3]
    if publish_paper:
        published = await client.post(f"/api/v1/admin/papers/{code}/publish", headers=bearer(staff))
        assert published.status_code == 200, published.text


async def build_test(
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
    *,
    code: str = PAPER,
    year: int = 2024,
    count: int = 6,
    free: bool = False,
    publish: bool = True,
    max_attempts: int | None = None,
    with_series: bool = True,
) -> dict[str, Any]:
    """Import a paper, build a full-paper test from it and (by default) publish it in a series."""
    await import_paper(client, staff, session_factory, code, year=year, count=count)
    series_id = None
    if with_series:
        series = await client.post(
            "/api/v1/admin/test-series",
            headers=bearer(staff),
            json={
                "exam_slug": "ssc-cgl",
                "slug": f"series-{code.lower()}".replace("_", "-"),
                "title": "CGL series",
            },
        )
        assert series.status_code == 201, series.text
        series_id = series.json()["id"]
        published = await client.patch(
            f"/api/v1/admin/test-series/{series_id}",
            headers=bearer(staff),
            json={"status": "published"},
        )
        assert published.status_code == 200, published.text
    created = await client.post(
        "/api/v1/admin/tests/from-paper",
        headers=bearer(staff),
        json={
            "paper_code": code,
            "test_series_id": series_id,
            "is_free_preview": free,
            "max_attempts": max_attempts,
            "publish": publish,
        },
    )
    assert created.status_code == 201, created.text
    body: dict[str, Any] = created.json()
    return body


async def give_test_series_access(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    product = await create_active_product(
        client,
        staff,
        product_type="TEST_SERIES",
        entitlement_type="TEST_SERIES_ACCESS",
        code="TS_ACCESS",
    )
    granted = await client.post(
        "/api/v1/admin/entitlements/grant",
        headers=bearer(staff),
        json={
            "user_email": student["user"]["email"],
            "product_code": product["code"],
            "reason": "test fixture",
        },
    )
    assert granted.status_code in (200, 201), granted.text


async def start(
    client: AsyncClient, user: dict[str, Any], test_id: str, **body: Any
) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/tests/{test_id}/attempts", headers=bearer(user), json=body or None
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def answers(attempt: dict[str, Any], picks: dict[int, str], seq: int = 1) -> list[dict[str, Any]]:
    """A save body answering question positions (1-based) with the given option letters."""
    by_position = {q["position"]: q["question_id"] for q in attempt["questions"]}
    return [
        {
            "question_id": by_position[position],
            "selected_options": [option] if option else [],
            "time_spent_ms": 1500,
            "client_seq": seq,
        }
        for position, option in picks.items()
    ]


def walk_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        keys = set(value)
        for child in value.values():
            keys |= walk_keys(child)
        return keys
    if isinstance(value, list):
        return set().union(*(walk_keys(child) for child in value)) if value else set()
    return set()
