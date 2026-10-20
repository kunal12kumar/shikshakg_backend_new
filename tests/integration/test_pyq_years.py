"""PYQs by exam and year: the public year list, year-wise questions (own exam only, paid or
free), a timed test of a whole year, and the staff year overview with bulk publish / free."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.platform.audit import AdminAuditLog
from tests.helpers import bearer
from tests.question_helpers import failed_items, import_records, pyq_record

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

# BSSC 2012 is split over two partial papers (as the compilation books do), 2013 is one paper,
# 2011's only question is unclassified so it stays in review. Bihar Police shares PYQs with BSSC
# through the seeded pool, and has a 2012 paper of its own.
A_2012, B_2012, C_2013, D_2011 = (
    "BSSC_2012_10_07",
    "BSSC_2012_03_11",
    "BSSC_2013_07_23",
    "BSSC_2011_05_01",
)
POLICE_2012 = "CSBC_2012_06_10"


def _record(code: str, n: int, year: int, *, exam: str = "bssc", **extra: Any) -> dict[str, Any]:
    record = pyq_record(
        n,
        paper=code,
        year=year,
        subtopic=None,
        exam_id=exam,
        exam_stage="written",
        date=f"{year}-{code[-5:-3]}-{code[-2:]}",
        question_number=None,
        paper_is_partial=True,
        paper_title=f"{code} sitting",
        **extra,
    )
    record["question_id"] = f"{code.lower()}-{n}"
    return record


@pytest.fixture
async def years_bank(
    seeded: None, client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    records = (
        [_record(A_2012, n, 2012) for n in (1, 2, 3)]
        + [_record(B_2012, n, 2012) for n in (1, 2)]
        + [_record(C_2013, n, 2013) for n in (1, 2)]
        + [_record(D_2011, 1, 2011, topic=None)]
        + [_record(POLICE_2012, n, 2012, exam="bihar_police") for n in (1, 2)]
    )
    job = await import_records(client, staff, session_factory, records, publish=True)
    assert job["failed_count"] == 0, [
        i["error"] for i in await failed_items(client, staff, job["id"])
    ][:3]
    for code in (A_2012, B_2012, C_2013, POLICE_2012):
        published = await client.post(f"/api/v1/admin/papers/{code}/publish", headers=bearer(staff))
        assert published.status_code == 200, published.text
    free = await client.patch(
        f"/api/v1/admin/papers/{C_2013}", json={"is_free_preview": True}, headers=bearer(staff)
    )
    assert free.status_code == 200


async def _all(client: AsyncClient, url: str, headers: dict[str, str]) -> list[Any]:
    items: list[Any] = []
    cursor = None
    while True:
        response = await client.get(
            url, params={"limit": 2, **({"cursor": cursor} if cursor else {})}, headers=headers
        )
        assert response.status_code == 200, response.text
        items += response.json()["items"]
        if not response.json()["has_more"]:
            return items
        cursor = response.json()["next_cursor"]


@pytest.mark.usefixtures("years_bank")
async def test_public_year_list_groups_papers_by_year(client: AsyncClient) -> None:
    response = await client.get("/api/v1/exams/bssc/pyq/years")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "public, max-age=60"
    body = response.json()
    assert (body["exam_slug"], body["total_questions"]) == ("bssc", 7)
    # 2011 has no published question in a published paper; pooled Bihar Police is not counted.
    assert [(y["year"], y["questions"], y["sittings"], y["is_free"]) for y in body["years"]] == [
        (2013, 2, 1, True),
        (2012, 5, 2, False),
    ]
    assert body["years"][1]["first_date"] == "2012-03-11"
    assert body["years"][1]["last_date"] == "2012-10-07"
    assert (await client.get("/api/v1/exams/nope/pyq/years")).status_code == 404


@pytest.mark.usefixtures("years_bank")
async def test_year_questions_are_the_exams_own_and_follow_access(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    url = "/api/v1/exams/bssc/pyq/years/2012/questions"
    assert (await client.get(url)).status_code == 401
    locked = await client.get(url, headers=bearer(student))
    assert locked.status_code == 403
    assert locked.json()["error"]["code"] == "entitlement_required"
    assert locked.json()["error"]["details"] == {"exam_slug": "bssc", "year": 2012}

    items = await _all(client, url, bearer(staff))
    assert len(items) == 5  # both 2012 sittings, across pages
    assert {q["source"]["exam_slug"] for q in items} == {"bssc"}  # no pooled Bihar Police
    assert {q["source"]["paper_code"] for q in items} == {A_2012, B_2012}

    free = await client.get("/api/v1/exams/bssc/pyq/years/2013/questions", headers=bearer(student))
    assert free.status_code == 200
    assert (free.json()["access"], len(free.json()["items"])) == ("free_preview", 2)
    practice = await client.get(
        "/api/v1/exams/bssc/pyq/years/2013/questions",
        params={"view": "practice"},
        headers=bearer(student),
    )
    assert "correct_options" not in practice.json()["items"][0]
    bad_year = await client.get("/api/v1/exams/bssc/pyq/years/12/questions", headers=bearer(staff))
    assert bad_year.status_code == 422


@pytest.mark.usefixtures("years_bank")
async def test_a_whole_year_as_a_timed_test(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    url = "/api/v1/exams/bssc/pyq/practice"
    year = {"years": [2012], "count": 100, "own_exam_only": True}
    made = await client.post(url, json=year, headers=bearer(staff))
    assert made.status_code == 201, made.text
    assert made.json()["total_questions"] == 5
    assert made.json()["title"] == "BSSC (Bihar SSC) Exams 2012 PYQs"

    # The older behaviour is unchanged: without own_exam_only the pool's questions join in.
    pooled = await client.post(url, json={"years": [2012], "count": 100}, headers=bearer(staff))
    assert pooled.json()["total_questions"] == 7

    locked = await client.post(url, json=year, headers=bearer(student))
    assert locked.status_code == 403
    assert locked.json()["error"]["details"]["years"] == [2012]
    free = await client.post(url, json={**year, "years": [2013]}, headers=bearer(student))
    assert free.status_code == 201, free.text
    assert free.json()["total_questions"] == 2
    attempt = await client.post(
        f"/api/v1/tests/{free.json()['id']}/attempts", headers=bearer(student)
    )
    assert attempt.status_code in (200, 201), attempt.text


@pytest.mark.usefixtures("years_bank")
async def test_staff_year_overview_and_bulk_actions(
    client: AsyncClient,
    student: dict[str, Any],
    staff: dict[str, Any],
    session_factory: Sessions,
) -> None:
    base = "/api/v1/admin/pyq/years"
    assert (await client.get(base, headers=bearer(student))).status_code == 403
    rows = (await client.get(base, params={"exam": "bssc"}, headers=bearer(staff))).json()
    by_year = {r["year"]: r for r in rows}
    assert sorted(by_year) == [2011, 2012, 2013]
    expected = {
        "papers": 2,
        "papers_published": 2,
        "papers_partial": 2,
        "questions": 5,
        "published": 5,
        "visible_to_students": 5,
        "is_free": False,
    }
    assert {k: by_year[2012][k] for k in expected} == expected
    assert (by_year[2011]["in_review"], by_year[2011]["papers_published"]) == (1, 0)
    assert by_year[2013]["is_free"] is True
    everything = (await client.get(base, headers=bearer(staff))).json()
    assert {r["exam_slug"] for r in everything} >= {"bssc", "bihar-police"}

    # 2011's paper has no published question yet: publishing the year skips it.
    skipped = await client.post(f"{base}/bssc/2011/publish", headers=bearer(staff))
    assert skipped.status_code == 200, skipped.text
    assert (skipped.json()["changed"], skipped.json()["skipped"]) == ([], [D_2011])

    # Making 2012 free opens it to students without a purchase.
    made_free = await client.put(
        f"{base}/bssc/2012/free", json={"is_free": True}, headers=bearer(staff)
    )
    assert sorted(made_free.json()["changed"]) == sorted([A_2012, B_2012])
    assert made_free.json()["summary"]["is_free"] is True
    opened = await client.get(
        "/api/v1/exams/bssc/pyq/years/2012/questions", headers=bearer(student)
    )
    assert opened.status_code == 200
    again = await client.put(
        f"{base}/bssc/2012/free", json={"is_free": True}, headers=bearer(staff)
    )
    assert again.json()["changed"] == []

    # Unpublishing 2013 hides the year from students.
    hidden = await client.post(f"{base}/bssc/2013/unpublish", headers=bearer(staff))
    assert hidden.json()["changed"] == [C_2013]
    years = (await client.get("/api/v1/exams/bssc/pyq/years")).json()["years"]
    assert [y["year"] for y in years] == [2012]
    republished = await client.post(f"{base}/bssc/2013/publish", headers=bearer(staff))
    assert republished.json()["changed"] == [C_2013]

    missing = await client.post(f"{base}/bssc/1999/publish", headers=bearer(staff))
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "pyq_year_not_found"

    async with session_factory() as session:
        actions = list(
            await session.scalars(
                select(AdminAuditLog.action)
                .where(AdminAuditLog.entity_type == "pyq_year")
                .order_by(AdminAuditLog.id)
            )
        )
    assert actions == [
        "questions.pyq_year_free",
        "questions.pyq_year_unpublished",
        "questions.pyq_year_published",
    ]
