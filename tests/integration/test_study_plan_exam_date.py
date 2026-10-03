"""A study plan can take its exam date from the exam's published exam dates (Phase 13): where the
date comes from is recorded, an explicit date always wins, and a plan says when the official date
has since moved."""

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.examevents.service import today_ist
from app.modules.studyplan.models import StudyPlan
from tests.helpers import bearer
from tests.integration.test_exam_events import act, day, fields, make

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

PLANS = "/api/v1/study-plans"


def plan_request(
    client: AsyncClient,
    user: dict[str, Any],
    key: str = "k1",
    slug: str = "ssc-cgl",
    **body: Any,
) -> Any:
    return client.post(
        PLANS,
        headers=bearer(user) | {"Idempotency-Key": key},
        json={"exam_slug": slug, **body},
    )


def suggestion(client: AsyncClient, user: dict[str, Any], slug: str = "ssc-cgl") -> Any:
    return client.get(f"{PLANS}/exam-date?exam_slug={slug}", headers=bearer(user))


async def publish_exam_date(
    client: AsyncClient, staff: dict[str, Any], days: int, **kw: Any
) -> dict[str, Any]:
    return await make(
        client, staff, kind="exam_date", title=f"Exam in {days} days", starts_on=day(days), **kw
    )


async def test_without_a_published_date_and_without_one_in_the_request_the_student_is_told(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    suggested = (await suggestion(client, student)).json()
    assert suggested["official"] is None
    assert "stage" in suggested["note"]

    response = await plan_request(client, student)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "exam_date_required"


async def test_a_plan_with_no_date_uses_the_exams_next_official_date_and_says_so(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    event = await publish_exam_date(client, staff, 45, certainty="confirmed")

    suggested = (await suggestion(client, student)).json()
    assert suggested["official"]["event_id"] == event["id"]
    assert suggested["official"]["exam_date"] == day(45)
    assert suggested["official"]["certainty"] == "confirmed"
    assert suggested["official"]["source_url"].startswith("https://")

    response = await plan_request(client, student)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["exam_date"] == day(45)
    assert plan["exam_date_source"] == "official"
    assert plan["exam_date_certainty"] == "confirmed"
    assert plan["official_exam_date"]["event_id"] == event["id"]
    assert plan["official_date_differs"] is False
    assert plan["days"][-1]["day"] == (today_ist() + timedelta(days=44)).isoformat()

    async with session_factory() as session:
        row = (await session.scalars(select(StudyPlan))).one()
        assert str(row.exam_event_id) == event["id"]
    verify = await client.get(f"{PLANS}/{plan['plan_id']}/verify", headers=bearer(student))
    assert verify.json()["reproducible"] is True


async def test_a_tentative_official_date_is_used_and_labelled_tentative(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await publish_exam_date(client, staff, 60, certainty="tentative")
    plan = (await plan_request(client, student)).json()
    assert (plan["exam_date_source"], plan["exam_date_certainty"]) == ("official", "tentative")


async def test_a_date_the_student_sends_always_wins_and_the_difference_is_reported(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await publish_exam_date(client, staff, 45)
    own = (await plan_request(client, student, "own", exam_date=day(90))).json()
    assert own["exam_date"] == day(90)
    assert own["exam_date_source"] == "request"
    assert own["exam_date_certainty"] is None
    assert own["official_exam_date"]["exam_date"] == day(45)
    assert own["official_date_differs"] is True  # the app can ask "use the official date?"

    same = (await plan_request(client, student, "same", exam_date=day(45))).json()
    assert same["exam_date_source"] == "request"
    assert same["official_date_differs"] is False


async def test_the_soonest_upcoming_uncancelled_published_exam_date_is_chosen(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await publish_exam_date(client, staff, -10)  # already over
    await publish_exam_date(client, staff, 20, certainty="cancelled")
    await make(client, staff, publish=False, kind="exam_date", title="Draft", starts_on=day(25))
    retired = await publish_exam_date(client, staff, 26)
    await act(client, staff, retired["id"], "retire")
    await make(client, staff, kind="admit_card", title="Not an exam", starts_on=day(27))
    later = await publish_exam_date(client, staff, 120)
    sooner = await publish_exam_date(client, staff, 50)

    official = (await suggestion(client, student)).json()["official"]
    assert official["event_id"] == sooner["id"]
    assert official["event_id"] != later["id"]


async def test_another_exams_dates_are_never_used(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    other = await client.post(
        "/api/v1/admin/exams/ssc-chsl/events",
        headers=bearer(staff),
        json={
            "kind": "exam_date",
            "title": "CHSL exam",
            "starts_on": day(30),
            "source_url": "https://ssc.gov.in/chsl",
        },
    )
    await act(client, staff, other.json()["id"], "publish")
    assert (await suggestion(client, student)).json()["official"] is None
    assert (await suggestion(client, student, "ssc-chsl")).json()["official"]["exam_date"] == day(
        30
    )
    assert (await plan_request(client, student)).status_code == 400


async def test_a_plan_is_a_snapshot_but_says_when_the_official_date_moves(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    event = await publish_exam_date(client, staff, 45, certainty="tentative")
    plan = (await plan_request(client, student)).json()
    assert plan["official_date_differs"] is False

    revision = (
        await client.post(
            f"/api/v1/admin/exam-events/{event['id']}/revise",
            headers=bearer(staff),
            json=fields(title="Moved", starts_on=day(70), certainty="confirmed"),
        )
    ).json()
    await act(client, staff, revision["id"], "publish")

    current = (
        await client.get(f"{PLANS}/current?exam_slug=ssc-cgl", headers=bearer(student))
    ).json()
    assert current["plan_id"] == plan["plan_id"]
    assert current["exam_date"] == day(45)  # the plan did not change under the student
    assert current["official_exam_date"]["exam_date"] == day(70)
    assert current["official_date_differs"] is True

    rebuilt = (await plan_request(client, student, "again")).json()
    assert rebuilt["exam_date"] == day(70)
    assert rebuilt["exam_date_certainty"] == "confirmed"
    assert rebuilt["official_date_differs"] is False


async def test_a_retry_returns_the_same_plan_even_if_the_official_date_changed_meanwhile(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    event = await publish_exam_date(client, staff, 45)
    first = await plan_request(client, student, "retry")
    revision = (
        await client.post(
            f"/api/v1/admin/exam-events/{event['id']}/revise",
            headers=bearer(staff),
            json=fields(title="Moved", starts_on=day(70)),
        )
    ).json()
    await act(client, staff, revision["id"], "publish")

    second = await plan_request(client, student, "retry")
    assert second.status_code == 200
    assert second.json()["reused"] is True
    assert second.json()["plan_id"] == first.json()["plan_id"]
    assert second.json()["exam_date"] == day(45)


async def test_an_official_date_too_far_ahead_is_refused_like_any_other(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await publish_exam_date(client, staff, 800)
    response = await plan_request(client, student)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_exam_date"


async def test_the_suggestion_needs_sign_in_and_a_known_exam(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(f"{PLANS}/exam-date?exam_slug=ssc-cgl")).status_code == 401
    missing = await suggestion(client, student, "no-such-exam")
    assert missing.status_code == 404
    assert (await client.get(f"{PLANS}/exam-date", headers=bearer(student))).status_code == 422


async def test_the_database_requires_a_certainty_exactly_when_the_date_is_official(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    created = await plan_request(client, student, exam_date=day(30))
    assert created.status_code == 201
    for values in (
        {"exam_date_source": "official", "exam_date_certainty": None},
        {"exam_date_source": "request", "exam_date_certainty": "confirmed"},
        {"exam_date_source": "guess", "exam_date_certainty": None},
    ):
        async with session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(update(StudyPlan).values(**values))
