"""Products list exactly what they grant: one test series, one course, PYQs, or any mix.

A grant scoped to one series or course must open that item only; all-access and PYQ access keep
their wider meaning."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.assessment_helpers import build_test
from tests.course_helpers import build_course
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


async def _product(
    client: AsyncClient,
    staff: dict[str, Any],
    code: str,
    components: list[dict[str, Any]],
    **extra: Any,
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/admin/products",
        headers=bearer(staff),
        json={
            "code": code,
            "exam_slug": "ssc-cgl",
            "title": f"Product {code}",
            "validity_type": "FIXED_DAYS",
            "validity_days": 365,
            "components": components,
            "amount": "499.00",
            **extra,
        },
    )
    assert response.status_code == 201, response.text
    activated = await client.patch(
        f"/api/v1/admin/products/{code}", headers=bearer(staff), json={"status": "active"}
    )
    assert activated.status_code == 200, activated.text
    body: dict[str, Any] = activated.json()
    return body


async def _grant(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], code: str
) -> None:
    granted = await client.post(
        "/api/v1/admin/entitlements/grant",
        headers=bearer(staff),
        json={"user_email": student["user"]["email"], "product_code": code, "reason": "test"},
    )
    assert granted.status_code in (200, 201), granted.text


async def _attempt(client: AsyncClient, user: dict[str, Any], test_id: str) -> int:
    response = await client.post(
        f"/api/v1/tests/{test_id}/attempts", headers=bearer(user), json=None
    )
    return response.status_code


async def test_a_series_product_unlocks_only_that_series(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    first = await build_test(client, staff, session_factory, code="SSC_CGL_2024_T1_S1")
    second = await build_test(client, staff, session_factory, code="SSC_CGL_2023_T1_S1", year=2023)

    product = await _product(
        client,
        staff,
        "ONE_SERIES",
        [{"entitlement_type": "TEST_SERIES_ACCESS", "test_series_id": first["test_series_id"]}],
    )
    assert product["product_type"] == "TEST_SERIES"
    assert product["components"][0]["title"] == "CGL series"
    assert product["components"][0]["detail"] == "1 test"
    await _grant(client, staff, student, "ONE_SERIES")

    assert await _attempt(client, student, first["id"]) == 200
    assert await _attempt(client, student, second["id"]) == 403

    mine = await client.get("/api/v1/entitlements", headers=bearer(student))
    assert [(e["title"], e["test_series_id"]) for e in mine.json()] == [
        ("CGL series", first["test_series_id"])
    ]


async def test_all_access_still_opens_every_series(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    first = await build_test(client, staff, session_factory, code="SSC_CGL_2024_T1_S1")
    second = await build_test(client, staff, session_factory, code="SSC_CGL_2023_T1_S1", year=2023)
    await _product(client, staff, "ALL_TESTS", [{"entitlement_type": "TEST_SERIES_ACCESS"}])
    await _grant(client, staff, student, "ALL_TESTS")

    assert await _attempt(client, student, first["id"]) == 200
    assert await _attempt(client, student, second["id"]) == 200


async def test_a_course_product_unlocks_only_that_course(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    owned = await build_course(client, staff, slug="cgl-maths")
    other = await build_course(client, staff, slug="cgl-english")

    product = await _product(
        client,
        staff,
        "ONE_COURSE",
        [{"entitlement_type": "COURSE_ACCESS", "course_id": owned["course"]["id"]}],
    )
    assert product["product_type"] == "COURSE"
    assert product["components"][0]["detail"] == "2 lectures"
    await _grant(client, staff, student, "ONE_COURSE")

    ok = await client.get(f"/api/v1/lectures/{owned['lectures'][0]}", headers=bearer(student))
    denied = await client.get(f"/api/v1/lectures/{other['lectures'][0]}", headers=bearer(student))
    assert ok.status_code == 200
    assert denied.status_code == 403


async def test_pyq_product_opens_papers_but_not_series_tests(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    built = await build_test(client, staff, session_factory, code="SSC_CGL_2024_T1_S1")
    product = await _product(client, staff, "PYQ_ONLY", [{"entitlement_type": "PYQ_ACCESS"}])
    assert product["product_type"] == "PYQ"
    assert product["components"][0]["title"] == "All previous-year papers"

    before = await client.get(
        "/api/v1/exams/ssc-cgl/pyq/papers/SSC_CGL_2024_T1_S1/questions?view=practice",
        headers=bearer(student),
    )
    assert before.status_code == 403
    await _grant(client, staff, student, "PYQ_ONLY")
    after = await client.get(
        "/api/v1/exams/ssc-cgl/pyq/papers/SSC_CGL_2024_T1_S1/questions?view=practice",
        headers=bearer(student),
    )
    assert after.status_code == 200
    assert after.json()["access"] == "full"
    assert await _attempt(client, student, built["id"]) == 403


async def test_a_mixed_product_is_a_combo_and_lists_every_item(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    built = await build_test(client, staff, session_factory, code="SSC_CGL_2024_T1_S1")
    course = await build_course(client, staff)
    product = await _product(
        client,
        staff,
        "BUNDLE",
        [
            {"entitlement_type": "TEST_SERIES_ACCESS", "test_series_id": built["test_series_id"]},
            {"entitlement_type": "COURSE_ACCESS", "course_id": course["course"]["id"]},
            {"entitlement_type": "PYQ_ACCESS"},
        ],
    )
    assert product["product_type"] == "COMBO"
    assert len(product["components"]) == 3

    public = await client.get("/api/v1/products/BUNDLE")
    assert public.status_code == 200
    assert [c["title"] for c in public.json()["components"]] == [
        c["title"] for c in product["components"]
    ]


async def test_an_item_from_another_exam_is_rejected(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    course = await build_course(client, staff)
    response = await client.post(
        "/api/v1/admin/products",
        headers=bearer(staff),
        json={
            "code": "WRONG_EXAM",
            "exam_slug": "upsc-cse",
            "title": "Wrong exam",
            "validity_type": "FIXED_DAYS",
            "validity_days": 30,
            "components": [
                {"entitlement_type": "COURSE_ACCESS", "course_id": course["course"]["id"]}
            ],
            "amount": "10.00",
        },
    )
    assert response.status_code in (400, 404), response.text


async def test_invalid_item_shapes_are_rejected(client: AsyncClient, staff: dict[str, Any]) -> None:
    for components in (
        [{"entitlement_type": "PYQ_ACCESS", "course_id": "0198a000-0000-7000-8000-000000000000"}],
        [{"entitlement_type": "PYQ_ACCESS"}, {"entitlement_type": "PYQ_ACCESS"}],
    ):
        response = await client.post(
            "/api/v1/admin/products",
            headers=bearer(staff),
            json={
                "code": "BAD_SHAPE",
                "exam_slug": "ssc-cgl",
                "title": "Bad",
                "validity_type": "FIXED_DAYS",
                "validity_days": 30,
                "components": components,
                "amount": "10.00",
            },
        )
        assert response.status_code == 422, response.text
