"""The daily quiz (Phase 17): the rules staff are held to when they pick a test for a day, and what a
student sees and can do with today's quiz, including that it needs no purchase and counts toward the
streak like any other finished test."""

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.examevents.service import today_ist
from tests.assessment_helpers import answers, build_test, start
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

EXAM = "ssc-cgl"
ADMIN = f"/api/v1/admin/exams/{EXAM}/daily-quizzes"
STUDENT = f"/api/v1/exams/{EXAM}/daily-quiz"


def d(offset: int) -> str:
    return (today_ist() + timedelta(days=offset)).isoformat()


async def free_test(
    client: AsyncClient, staff: dict[str, Any], sessions: Sessions, n: int, **kw: Any
) -> dict[str, Any]:
    """A published, free-preview test of the exam, from its own paper."""
    kw.setdefault("free", True)
    return await build_test(client, staff, sessions, code=f"SSC_CGL_20{20 + n}_DQ_{n}", year=2020 + n, **kw)


async def put(client: AsyncClient, staff: dict[str, Any], day: str, test_id: str, exam: str = EXAM) -> Any:
    return await client.put(
        f"/api/v1/admin/exams/{exam}/daily-quizzes/{day}", headers=bearer(staff), json={"test_id": test_id}
    )


def code_of(response: Any) -> str:
    return str(response.json()["error"]["code"])


# ── staff: setting, replacing, listing, removing ────────────────────────────────────────────────


async def test_staff_can_schedule_replace_list_and_remove_a_day(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    a = await free_test(client, staff, session_factory, 1)
    b = await free_test(client, staff, session_factory, 2)
    h = bearer(staff)

    first = await put(client, staff, d(1), a["id"])
    assert first.status_code == 200, first.text
    assert first.json() == {"date": d(1), "test_id": a["id"], "test_title": a["title"], "test_status": "published"}
    assert (await put(client, staff, d(1), a["id"])).json() == first.json()  # setting it again changes nothing

    replaced = await put(client, staff, d(1), b["id"])
    assert replaced.status_code == 200 and replaced.json()["test_id"] == b["id"]
    await put(client, staff, d(3), a["id"])  # a is free again after being replaced

    listed = (await client.get(ADMIN, headers=h, params={"from": d(0), "to": d(5)})).json()
    assert [(x["date"], x["test_id"]) for x in listed] == [(d(1), b["id"]), (d(3), a["id"])]
    assert (await client.get(ADMIN, headers=h, params={"from": d(4), "to": d(5)})).json() == []

    assert (await client.delete(f"{ADMIN}/{d(1)}", headers=h)).status_code == 204
    gone = await client.delete(f"{ADMIN}/{d(1)}", headers=h)
    assert (gone.status_code, code_of(gone)) == (404, "not_scheduled")
    assert [x["date"] for x in (await client.get(ADMIN, headers=h, params={"from": d(0), "to": d(5)})).json()] == [d(3)]


async def test_a_test_can_be_the_quiz_of_one_day_only(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    a = await free_test(client, staff, session_factory, 3)
    assert (await put(client, staff, d(2), a["id"])).status_code == 200
    again = await put(client, staff, d(4), a["id"])
    assert (again.status_code, code_of(again)) == (409, "test_already_scheduled")
    assert again.json()["error"]["details"] == {"date": d(2)}
    assert d(2) in again.json()["error"]["message"]


async def test_the_test_must_be_a_published_free_test_of_this_exam(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    paid = await free_test(client, staff, session_factory, 4, free=False)
    draft = await free_test(client, staff, session_factory, 5, publish=False)
    free = await free_test(client, staff, session_factory, 6)
    cases = [
        (await put(client, staff, d(1), paid["id"]), 409, "test_not_free"),
        (await put(client, staff, d(1), draft["id"]), 409, "test_not_published"),
        (await put(client, staff, d(1), "00000000-0000-4000-8000-000000000000"), 404, "test_not_found"),
        (await put(client, staff, d(1), free["id"], exam="ssc-chsl"), 409, "test_exam_mismatch"),
        (await put(client, staff, d(1), free["id"], exam="no-such-exam"), 404, "exam_not_found"),
        (await put(client, staff, d(-1), free["id"]), 409, "date_in_past"),
    ]
    for response, status, code in cases:
        assert (response.status_code, code_of(response)) == (status, code), response.text
    assert (await client.get(ADMIN, headers=bearer(staff), params={"from": d(-2), "to": d(3)})).json() == []


async def test_today_and_earlier_days_cannot_be_removed(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    a = await free_test(client, staff, session_factory, 7)
    assert (await put(client, staff, d(0), a["id"])).status_code == 200  # today can be set
    locked = await client.delete(f"{ADMIN}/{d(0)}", headers=bearer(staff))
    assert (locked.status_code, code_of(locked)) == (409, "date_locked")
    assert len((await client.get(ADMIN, headers=bearer(staff), params={"from": d(0), "to": d(0)})).json()) == 1


async def test_a_day_students_have_attempted_cannot_be_swapped(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    a = await free_test(client, staff, session_factory, 8)
    b = await free_test(client, staff, session_factory, 9)
    await put(client, staff, d(0), a["id"])
    await start(client, student, a["id"])  # the first attempt locks the test
    refused = await put(client, staff, d(0), b["id"])
    assert (refused.status_code, code_of(refused)) == (409, "quiz_has_attempts")
    kept = (await client.get(ADMIN, headers=bearer(staff), params={"from": d(0), "to": d(0)})).json()
    assert kept[0]["test_id"] == a["id"]


async def test_the_list_range_is_checked(client: AsyncClient, staff: dict[str, Any]) -> None:
    backwards = await client.get(ADMIN, headers=bearer(staff), params={"from": d(3), "to": d(1)})
    assert (backwards.status_code, code_of(backwards)) == (400, "invalid_range")
    huge = await client.get(ADMIN, headers=bearer(staff), params={"from": d(0), "to": d(200)})
    assert (huge.status_code, code_of(huge)) == (400, "range_too_long")
    missing = await client.get(ADMIN, headers=bearer(staff), params={"from": d(0)})
    assert missing.status_code == 422
    junk = await client.put(f"{ADMIN}/not-a-date", headers=bearer(staff), json={"test_id": "x"})
    assert junk.status_code == 422


async def test_staff_routes_need_a_staff_account_and_editors_may_use_them(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    for call in (
        lambda h: client.get(ADMIN, headers=h, params={"from": d(0), "to": d(1)}),
        lambda h: client.put(f"{ADMIN}/{d(1)}", headers=h, json={"test_id": "00000000-0000-4000-8000-000000000000"}),
        lambda h: client.delete(f"{ADMIN}/{d(1)}", headers=h),
    ):
        assert (await call({})).status_code == 401
        assert (await call(bearer(student))).status_code == 403
    a = await free_test(client, staff, session_factory, 10)
    assert (await put(client, editor, d(1), a["id"])).status_code == 200  # an editor schedules the quiz


# ── students: today's quiz ──────────────────────────────────────────────────────────────────────


async def test_a_student_sees_todays_quiz_and_needs_no_purchase_to_take_it(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    h = bearer(student)
    none = await client.get(STUDENT, headers=h)
    assert (none.status_code, code_of(none)) == (404, "no_daily_quiz")

    quiz = await free_test(client, staff, session_factory, 11)
    await put(client, staff, d(1), quiz["id"])  # tomorrow's quiz is not today's
    assert (await client.get(STUDENT, headers=h)).status_code == 404
    today_test = await free_test(client, staff, session_factory, 12)
    assert (await put(client, staff, d(0), today_test["id"])).status_code == 200

    shown = await client.get(STUDENT, headers=h)
    assert shown.status_code == 200, shown.text
    assert shown.headers["Cache-Control"] == "private, no-store"
    body = shown.json()
    assert body["date"] == d(0)
    assert body["test_id"] == today_test["id"] and body["title"] == today_test["title"]
    assert body["question_count"] == today_test["total_questions"]
    assert body["duration_minutes"] == -(-today_test["duration_seconds"] // 60)
    assert (body["attempted"], body["in_progress_attempt_id"]) == (False, None)

    # The quiz is an ordinary free test: a student with no purchase can start it through the normal route.
    attempt = await start(client, student, today_test["id"])
    midway = (await client.get(STUDENT, headers=h)).json()
    assert (midway["attempted"], midway["in_progress_attempt_id"]) == (False, attempt["attempt_id"])

    await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers", headers=h, json=answers(attempt, {1: "A", 2: "B"})
    )
    done = await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=h)
    assert done.status_code == 200, done.text
    finished = (await client.get(STUDENT, headers=h)).json()
    assert (finished["attempted"], finished["in_progress_attempt_id"]) == (True, None)

    # ...and it counts toward the streak like any finished test (phase 16).
    streak = (await client.get("/api/v1/users/me/streak", headers=h)).json()
    assert streak["today"]["done"] == 2


async def test_another_student_has_not_attempted_it(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    quiz = await free_test(client, staff, session_factory, 13)
    await put(client, staff, d(0), quiz["id"])
    attempt = await start(client, student, quiz["id"])
    await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(student))
    assert (await client.get(STUDENT, headers=bearer(student))).json()["attempted"] is True
    assert (await client.get(STUDENT, headers=bearer(staff))).json()["attempted"] is False


async def test_an_archived_quiz_test_is_no_quiz_today_and_staff_can_see_why(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    quiz = await free_test(client, staff, session_factory, 14)
    await put(client, staff, d(0), quiz["id"])
    assert (await client.get(STUDENT, headers=bearer(student))).status_code == 200
    archived = await client.post(f"/api/v1/admin/tests/{quiz['id']}/archive", headers=bearer(staff))
    assert archived.status_code == 200, archived.text
    gone = await client.get(STUDENT, headers=bearer(student))
    assert (gone.status_code, code_of(gone)) == (404, "no_daily_quiz")
    row = (await client.get(ADMIN, headers=bearer(staff), params={"from": d(0), "to": d(0)})).json()[0]
    assert row["test_status"] == "archived"


async def test_the_student_route_needs_a_sign_in_and_a_real_exam(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    assert (await client.get(STUDENT)).status_code == 401
    missing = await client.get("/api/v1/exams/no-such-exam/daily-quiz", headers=bearer(student))
    assert (missing.status_code, code_of(missing)) == (404, "exam_not_found")
