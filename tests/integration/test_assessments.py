"""The test engine end to end over HTTP: access, start/resume, guarded saves, scoring, result,
history, timeouts, PYQ practice and the admin build/version flow."""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.assessments.models import AttemptStatus, SubmitSource, TestAttempt
from app.modules.assessments.submission import expired_attempt_ids, finalize_attempt
from app.modules.questions.models import ExamPaper, Question
from app.platform.outbox.models import OutboxEvent
from tests.assessment_helpers import (
    CORRECT,
    FORBIDDEN_BEFORE_SUBMIT,
    WRONG,
    answers,
    build_test,
    give_test_series_access,
    import_paper,
    start,
    walk_keys,
)
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
async def entitled(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    return student


@pytest.fixture
async def test_row(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> dict[str, Any]:
    return await build_test(client, staff, session_factory)


# ── catalogue & access ───────────────────────────────────────────────────────────────────────


async def test_the_series_list_is_public_and_shows_published_tests_only(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await build_test(client, staff, session_factory)
    await build_test(
        client,
        staff,
        session_factory,
        code="SSC_CGL_2023_T1_S1",
        year=2023,
        publish=False,
        with_series=False,
    )
    response = await client.get("/api/v1/exams/ssc-cgl/test-series")
    assert response.status_code == 200
    (series,) = response.json()
    assert [t["total_questions"] for t in series["tests"]] == [6]
    assert not walk_keys(response.json()) & FORBIDDEN_BEFORE_SUBMIT


async def test_a_paid_test_needs_an_entitlement_and_names_what_to_buy(
    client: AsyncClient, student: dict[str, Any], test_row: dict[str, Any]
) -> None:
    denied = await client.get(f"/api/v1/tests/{test_row['id']}", headers=bearer(student))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "entitlement_required"
    assert denied.json()["error"]["details"]["exam_slug"] == "ssc-cgl"
    start_denied = await client.post(
        f"/api/v1/tests/{test_row['id']}/attempts", headers=bearer(student)
    )
    assert start_denied.status_code == 403
    anonymous = await client.post(f"/api/v1/tests/{test_row['id']}/attempts")
    assert anonymous.status_code == 401


async def test_a_free_preview_test_needs_no_purchase(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    test = await build_test(client, staff, session_factory, free=True)
    attempt = await start(client, student, test["id"])
    assert attempt["resumed"] is False
    assert len(attempt["questions"]) == 6


async def test_an_unpublished_test_is_invisible_to_students(
    client: AsyncClient, staff: dict[str, Any], entitled: dict[str, Any], session_factory: Sessions
) -> None:
    draft = await build_test(client, staff, session_factory, publish=False)
    response = await client.get(f"/api/v1/tests/{draft['id']}", headers=bearer(entitled))
    assert response.status_code == 404


# ── start / resume ───────────────────────────────────────────────────────────────────────────


async def test_starting_returns_questions_without_answers_and_a_server_deadline(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    response = await client.post(
        f"/api/v1/tests/{test_row['id']}/attempts", headers=bearer(entitled)
    )
    assert response.status_code == 200
    attempt = response.json()
    assert response.headers["cache-control"] == "no-store"
    assert not walk_keys(attempt) & FORBIDDEN_BEFORE_SUBMIT
    assert [q["position"] for q in attempt["questions"]] == [1, 2, 3, 4, 5, 6]
    assert {t["language"] for t in attempt["questions"][0]["translations"]} == {"hi", "en"}
    assert 0 < attempt["remaining_seconds"] <= test_row["duration_seconds"]
    assert attempt["deadline_at"] > attempt["started_at"]
    assert [s["name"] for s in attempt["sections"]] == ["History", "Indian Polity"]


async def test_starting_twice_resumes_the_same_attempt_with_saved_answers(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    first = await start(client, entitled, test_row["id"])
    saved = await client.put(
        f"/api/v1/attempts/{first['attempt_id']}/answers",
        headers=bearer(entitled),
        json=answers(first, {1: CORRECT, 2: WRONG}),
    )
    assert saved.status_code == 200, saved.text
    second = await start(client, entitled, test_row["id"])
    assert second["attempt_id"] == first["attempt_id"]
    assert second["resumed"] is True
    assert {a["selected_options"][0] for a in second["answers"]} == {CORRECT, WRONG}
    again = await client.get(f"/api/v1/attempts/{first['attempt_id']}", headers=bearer(entitled))
    assert again.json()["answers"] == second["answers"]


async def test_the_first_attempt_locks_the_test(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any], staff: dict[str, Any]
) -> None:
    before = await client.get(f"/api/v1/admin/tests/{test_row['id']}", headers=bearer(staff))
    assert before.json()["locked_at"] is None
    await start(client, entitled, test_row["id"])
    after = await client.get(f"/api/v1/admin/tests/{test_row['id']}", headers=bearer(staff))
    assert after.json()["locked_at"] is not None


# ── saving answers ───────────────────────────────────────────────────────────────────────────


async def test_a_stale_client_seq_is_ignored_and_the_latest_wins(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    url = f"/api/v1/attempts/{attempt['attempt_id']}/answers"
    newer = await client.put(url, headers=bearer(entitled), json=answers(attempt, {1: CORRECT}, 5))
    assert newer.json()["accepted"] == 1
    older = await client.put(url, headers=bearer(entitled), json=answers(attempt, {1: WRONG}, 3))
    assert older.json() == {**older.json(), "accepted": 0, "ignored_stale": 1}
    state = (
        await client.get(f"/api/v1/attempts/{attempt['attempt_id']}", headers=bearer(entitled))
    ).json()
    assert state["answers"][0]["selected_options"] == [CORRECT]
    assert state["answers"][0]["client_seq"] == 5


async def test_a_question_from_another_test_is_rejected(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    body = answers(attempt, {1: CORRECT})
    body[0]["question_id"] = "0198d4a0-0000-7000-8000-000000000000"
    response = await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers", headers=bearer(entitled), json=body
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "question_not_in_test"


async def test_invalid_answer_payloads_are_422(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    url = f"/api/v1/attempts/{attempt['attempt_id']}/answers"
    bad_option = answers(attempt, {1: "Z"})
    assert (await client.put(url, headers=bearer(entitled), json=bad_option)).status_code == 422
    assert (await client.put(url, headers=bearer(entitled), json=[])).status_code == 422


# ── submit, scoring and result ───────────────────────────────────────────────────────────────


async def test_submit_scores_with_negative_marking_and_the_result_reveals_the_key(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    picks = {1: CORRECT, 2: CORRECT, 3: CORRECT, 4: WRONG, 5: WRONG, 6: ""}
    await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers",
        headers=bearer(entitled),
        json=answers(attempt, picks),
    )
    early = await client.get(
        f"/api/v1/attempts/{attempt['attempt_id']}/result", headers=bearer(entitled)
    )
    assert early.status_code == 409
    assert early.json()["error"]["code"] == "attempt_in_progress"

    submitted = await client.post(
        f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(entitled)
    )
    assert submitted.status_code == 200, submitted.text
    result = (
        await client.get(
            f"/api/v1/attempts/{attempt['attempt_id']}/result", headers=bearer(entitled)
        )
    ).json()

    marks = Decimal(attempt["questions"][0]["marks"])
    negative = Decimal(attempt["questions"][0]["negative_marks"])
    assert (result["correct"], result["incorrect"], result["skipped"]) == (3, 2, 1)
    assert result["attempted"] == 5
    assert Decimal(result["score"]) == 3 * marks - 2 * negative
    assert Decimal(result["max_score"]) == 6 * marks
    assert Decimal(result["negative_marks_total"]) == 2 * negative
    assert Decimal(result["accuracy_pct"]) == Decimal("60.00")
    assert result["status"] == "submitted"
    assert result["submit_source"] == "user"

    by_position = {q["position"]: q for q in result["questions"]}
    assert by_position[1]["outcome"] == "correct"
    assert by_position[1]["correct_options"] == [CORRECT]
    assert by_position[4]["outcome"] == "incorrect"
    assert by_position[4]["selected_options"] == [WRONG]
    assert by_position[6]["outcome"] == "skipped"
    assert by_position[1]["translations"][0]["explanation"]

    assert [(s["name"], s["correct"], s["incorrect"]) for s in result["sections"]] == [
        ("History", 2, 1),  # questions 1, 3, 5
        ("Indian Polity", 1, 1),  # questions 2, 4, 6 (6 skipped)
    ]
    topics = {t["topic_name"]: t for t in result["topics"]}
    assert sum(t["total"] for t in topics.values()) == 6
    assert sum(t["correct"] for t in topics.values()) == 3
    assert sum(Decimal(t["marks"]) for t in topics.values()) == Decimal(result["score"])


async def test_submitting_twice_is_idempotent_and_saves_after_submit_are_refused(
    client: AsyncClient,
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    url = f"/api/v1/attempts/{attempt['attempt_id']}"
    await client.put(
        f"{url}/answers", headers=bearer(entitled), json=answers(attempt, {1: CORRECT})
    )
    first = await client.post(f"{url}/submit", headers=bearer(entitled))
    second = await client.post(f"{url}/submit", headers=bearer(entitled))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    late = await client.put(
        f"{url}/answers", headers=bearer(entitled), json=answers(attempt, {2: CORRECT}, 9)
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "attempt_closed"
    reopened = await client.get(url, headers=bearer(entitled))
    assert reopened.status_code == 409
    async with session_factory() as session:
        events = await session.scalar(
            select(func.count()).where(OutboxEvent.event_type == "assessments.attempt_submitted")
        )
    assert events == 1


async def test_another_students_attempt_is_a_404(
    client: AsyncClient,
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    staff: dict[str, Any],
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    for method, path in (
        ("get", ""),
        ("get", "/result"),
        ("post", "/submit"),
        ("put", "/answers"),
    ):
        kwargs: dict[str, Any] = {"json": answers(attempt, {1: CORRECT})} if method == "put" else {}
        response = await client.request(
            method.upper(),
            f"/api/v1/attempts/{attempt['attempt_id']}{path}",
            headers=bearer(staff),
            **kwargs,
        )
        assert response.status_code == 404, (method, path, response.text)


async def test_history_lists_attempts_newest_first_and_attempt_numbers_increase(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    ids = []
    for _ in range(3):
        attempt = await start(client, entitled, test_row["id"])
        await client.post(
            f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(entitled)
        )
        ids.append(attempt["attempt_id"])
    page = await client.get(
        "/api/v1/users/me/attempts?exam=ssc-cgl&limit=2", headers=bearer(entitled)
    )
    body = page.json()
    assert [i["attempt_id"] for i in body["items"]] == ids[::-1][:2]
    assert body["has_more"] is True
    rest = await client.get(
        f"/api/v1/users/me/attempts?limit=2&cursor={body['next_cursor']}", headers=bearer(entitled)
    )
    assert [i["attempt_id"] for i in rest.json()["items"]] == [ids[0]]
    assert [i["attempt_no"] for i in body["items"]] == [3, 2]


async def test_max_attempts_is_enforced(
    client: AsyncClient,
    staff: dict[str, Any],
    entitled: dict[str, Any],
    session_factory: Sessions,
) -> None:
    test = await build_test(client, staff, session_factory, max_attempts=1)
    attempt = await start(client, entitled, test["id"])
    await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(entitled))
    again = await client.post(f"/api/v1/tests/{test['id']}/attempts", headers=bearer(entitled))
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "max_attempts_reached"


# ── deadlines ────────────────────────────────────────────────────────────────────────────────


async def _expire(session_factory: Sessions, attempt_id: str) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE test_attempts SET started_at = now() - interval '2 hours', "
                "deadline_at = now() - interval '1 hour' WHERE id = :id"
            ),
            {"id": attempt_id},
        )


async def test_a_save_after_the_deadline_closes_the_attempt_as_a_timeout(
    client: AsyncClient,
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    url = f"/api/v1/attempts/{attempt['attempt_id']}"
    await client.put(
        f"{url}/answers", headers=bearer(entitled), json=answers(attempt, {1: CORRECT})
    )
    await _expire(session_factory, attempt["attempt_id"])
    late = await client.put(
        f"{url}/answers", headers=bearer(entitled), json=answers(attempt, {2: CORRECT}, 2)
    )
    assert late.status_code == 409
    result = (await client.get(f"{url}/result", headers=bearer(entitled))).json()
    assert result["status"] == "auto_submitted"
    assert result["submit_source"] == "timeout"
    assert result["correct"] == 1  # only the answer saved in time counts
    fresh = await client.post(f"/api/v1/tests/{test_row['id']}/attempts", headers=bearer(entitled))
    assert fresh.status_code == 200
    assert fresh.json()["attempt_id"] != attempt["attempt_id"]


async def test_the_sweeper_closes_expired_attempts_and_scores_them_once(
    client: AsyncClient,
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    await client.put(
        f"/api/v1/attempts/{attempt['attempt_id']}/answers",
        headers=bearer(entitled),
        json=answers(attempt, {1: CORRECT, 2: WRONG}),
    )
    async with session_factory() as session:
        assert await expired_attempt_ids(session, grace_seconds=15, limit=10) == []
    await _expire(session_factory, attempt["attempt_id"])
    async with session_factory() as session:
        due = await expired_attempt_ids(session, grace_seconds=15, limit=10)
    assert [str(i) for i in due] == [attempt["attempt_id"]]
    first = await finalize_attempt(
        session_factory, due[0], user_id=None, source=SubmitSource.TIMEOUT
    )
    second = await finalize_attempt(
        session_factory, due[0], user_id=None, source=SubmitSource.TIMEOUT
    )
    assert (first.scored_now, second.scored_now) == (True, False)
    async with session_factory() as session:
        row = await session.get_one(TestAttempt, due[0])
        assert row.status == AttemptStatus.AUTO_SUBMITTED
        assert (row.correct, row.incorrect) == (1, 1)
        events = await session.scalar(
            select(func.count()).where(OutboxEvent.event_type == "assessments.attempt_submitted")
        )
    assert events == 1


# ── PYQ practice ─────────────────────────────────────────────────────────────────────────────


async def test_practice_builds_a_private_test_from_pyqs(
    client: AsyncClient,
    staff: dict[str, Any],
    entitled: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, count=6)
    created = await client.post(
        "/api/v1/exams/ssc-cgl/pyq/practice",
        headers=bearer(entitled),
        json={"count": 4, "order": "random", "seed": 7},
    )
    assert created.status_code == 201, created.text
    test = created.json()
    assert test["total_questions"] == 4
    assert test["test_type"] == "MIXED"
    assert test["duration_seconds"] == 4 * 60
    again = await client.post(
        "/api/v1/exams/ssc-cgl/pyq/practice",
        headers=bearer(entitled),
        json={"count": 4, "order": "random", "seed": 7},
    )
    first = await start(client, entitled, test["id"])
    second = await start(client, entitled, again.json()["id"])
    assert [q["question_id"] for q in first["questions"]] == [
        q["question_id"] for q in second["questions"]
    ], "the same seed must select the same questions"
    assert not walk_keys(first) & FORBIDDEN_BEFORE_SUBMIT


async def test_practice_tests_belong_to_their_owner(
    client: AsyncClient,
    staff: dict[str, Any],
    entitled: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory)
    test = (
        await client.post(
            "/api/v1/exams/ssc-cgl/pyq/practice", headers=bearer(entitled), json={"count": 3}
        )
    ).json()
    for method in ("GET", "POST"):
        path = f"/api/v1/tests/{test['id']}" + ("/attempts" if method == "POST" else "")
        stranger = await client.request(method, path, headers=bearer(staff))
        assert stranger.status_code == 404


async def test_practice_without_a_purchase_is_limited_to_free_preview_papers(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, "SSC_CGL_2024_T1_S1", year=2024, count=4)
    await import_paper(client, staff, session_factory, "SSC_CGL_2023_T1_S1", year=2023, count=2)
    nothing = await client.post(
        "/api/v1/exams/ssc-cgl/pyq/practice", headers=bearer(student), json={"count": 10}
    )
    assert nothing.status_code == 409
    assert nothing.json()["error"]["code"] == "no_questions_available"
    await client.patch(
        "/api/v1/admin/papers/SSC_CGL_2023_T1_S1",
        json={"is_free_preview": True},
        headers=bearer(staff),
    )
    free = await client.post(
        "/api/v1/exams/ssc-cgl/pyq/practice", headers=bearer(student), json={"count": 10}
    )
    assert free.status_code == 201
    assert free.json()["total_questions"] == 2


# ── admin: build, publish, version, lock ─────────────────────────────────────────────────────


async def test_building_the_same_paper_twice_conflicts_and_partial_papers_are_refused(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions, test_row: dict[str, Any]
) -> None:
    twice = await client.post(
        "/api/v1/admin/tests/from-paper",
        headers=bearer(staff),
        json={"paper_code": "SSC_CGL_2024_T1_S1"},
    )
    assert twice.status_code == 409
    assert twice.json()["error"]["code"] == "test_exists_for_paper"
    missing = await client.post(
        "/api/v1/admin/tests/from-paper", headers=bearer(staff), json={"paper_code": "NOPE_2000"}
    )
    assert missing.status_code == 404


async def test_a_locked_test_cannot_be_edited_but_a_new_version_can_replace_it(
    client: AsyncClient,
    staff: dict[str, Any],
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, "SSC_CGL_2023_T1_S1", year=2023, count=1)
    async with session_factory() as session:
        spare_id = str(
            await session.scalar(
                select(Question.id)
                .join(ExamPaper, ExamPaper.id == Question.paper_id)
                .where(ExamPaper.paper_code == "SSC_CGL_2023_T1_S1")
            )
        )
    url = f"/api/v1/admin/tests/{test_row['id']}"

    free_edit = await client.put(
        f"{url}/questions/1", headers=bearer(staff), json={"question_id": spare_id}
    )
    assert free_edit.status_code == 200, free_edit.text  # unlocked: editing is allowed

    await start(client, entitled, test_row["id"])
    locked = await client.put(
        f"{url}/questions/1", headers=bearer(staff), json={"question_id": spare_id}
    )
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "test_locked"

    version = await client.post(f"{url}/new-version", headers=bearer(staff))
    assert version.status_code == 201, version.text
    v2 = version.json()
    assert (v2["version"], v2["status"], v2["previous_version_id"]) == (2, "draft", test_row["id"])
    assert v2["locked_at"] is None
    published = await client.post(f"/api/v1/admin/tests/{v2['id']}/publish", headers=bearer(staff))
    assert published.status_code == 200
    old = await client.get(url, headers=bearer(staff))
    assert old.json()["status"] == "archived"


async def test_the_database_itself_rejects_changes_to_a_locked_tests_questions(
    client: AsyncClient,
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await start(client, entitled, test_row["id"])
    for statement in (
        "DELETE FROM test_questions WHERE test_id = :t AND position = 1",
        "UPDATE test_questions SET marks = 99 WHERE test_id = :t AND position = 2",
    ):
        async with session_factory() as session:
            with pytest.raises(DBAPIError, match="is locked"):
                await session.execute(text(statement), {"t": test_row["id"]})


async def test_admin_endpoints_reject_students(
    client: AsyncClient, entitled: dict[str, Any], test_row: dict[str, Any]
) -> None:
    for method, path in (
        ("POST", "/api/v1/admin/test-series"),
        ("GET", "/api/v1/admin/tests"),
        ("POST", "/api/v1/admin/tests/from-paper"),
        ("POST", f"/api/v1/admin/tests/{test_row['id']}/publish"),
        ("POST", f"/api/v1/admin/tests/{test_row['id']}/new-version"),
    ):
        response = await client.request(method, path, headers=bearer(entitled), json={})
        assert response.status_code == 403, (method, path)


async def test_revoking_the_entitlement_blocks_new_attempts_but_keeps_the_result(
    client: AsyncClient,
    staff: dict[str, Any],
    entitled: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    attempt = await start(client, entitled, test_row["id"])
    await client.post(f"/api/v1/attempts/{attempt['attempt_id']}/submit", headers=bearer(entitled))
    mine = (await client.get("/api/v1/entitlements", headers=bearer(entitled))).json()
    revoked = await client.post(
        f"/api/v1/admin/entitlements/{mine[0]['id']}/revoke",
        headers=bearer(staff),
        json={"reason": "test"},
    )
    assert revoked.status_code == 200, revoked.text
    blocked = await client.post(
        f"/api/v1/tests/{test_row['id']}/attempts", headers=bearer(entitled)
    )
    assert blocked.status_code == 403
    result = await client.get(
        f"/api/v1/attempts/{attempt['attempt_id']}/result", headers=bearer(entitled)
    )
    assert result.status_code == 200, "a student keeps their own past results"


async def test_admin_test_detail_lists_each_slot_and_the_list_does_not(
    client: AsyncClient,
    staff: dict[str, Any],
    test_row: dict[str, Any],
    session_factory: Sessions,
) -> None:
    """Staff replace a question by position, so reading one test shows what sits in each slot."""
    url = f"/api/v1/admin/tests/{test_row['id']}"
    detail = (await client.get(url, headers=bearer(staff))).json()
    slots = detail["questions"]
    assert [s["position"] for s in slots] == list(range(1, detail["total_questions"] + 1))
    assert all(s["status"] == "published" and s["preview"] for s in slots)
    assert {s["section_id"] for s in slots} <= {s["id"] for s in detail["sections"]}
    assert len({s["question_id"] for s in slots}) == len(slots)

    await import_paper(client, staff, session_factory, "SSC_CGL_2023_T1_S2", year=2023, count=1)
    async with session_factory() as session:
        spare_id = str(
            await session.scalar(
                select(Question.id)
                .join(ExamPaper, ExamPaper.id == Question.paper_id)
                .where(ExamPaper.paper_code == "SSC_CGL_2023_T1_S2")
            )
        )
    replaced = await client.put(
        f"{url}/questions/2", headers=bearer(staff), json={"question_id": spare_id}
    )
    assert replaced.status_code == 200, replaced.text
    assert {s["position"]: s["question_id"] for s in replaced.json()["questions"]}[2] == spare_id
    after = (await client.get(url, headers=bearer(staff))).json()["questions"]
    assert after[1]["question_id"] == spare_id and after[0]["question_id"] == slots[0]["question_id"]

    listed = (await client.get("/api/v1/admin/tests", headers=bearer(staff))).json()["items"]
    assert listed and all(t["questions"] is None for t in listed)
