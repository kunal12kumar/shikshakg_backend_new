"""Test-engine concurrency (plan §8 #9, #10, #11, #17; §15 item 4): 20-way races against the real
database, each asserting the resulting invariant rather than just "no exception".

Setup goes through the normal app; the races call the service of `pooled_app` directly (a pool
big enough that the database, not the connection pool, is what serialises them), which also
sidesteps the per-user HTTP rate limits."""

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.modules.assessments.models import (
    AttemptAnswer,
    AttemptStatus,
    Test,
    TestAttempt,
    TestQuestion,
)
from app.modules.assessments.schemas import AnswerIn, QuestionReplaceIn
from app.modules.identity.models import User
from app.modules.questions.models import ExamPaper, Question
from app.platform.outbox.models import OutboxEvent
from tests.assessment_helpers import (
    CORRECT,
    WRONG,
    build_test,
    give_test_series_access,
    import_paper,
)

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")
RACERS = 20


@pytest.fixture
async def arena(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
    pooled_app: FastAPI,
) -> dict[str, Any]:
    await give_test_series_access(client, staff, student)
    test = await build_test(client, staff, session_factory)
    # A second paper supplies a spare published question for the edit-vs-start race.
    await import_paper(client, staff, session_factory, "SSC_CGL_2023_T1_S1", year=2023, count=1)
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == student["user"]["email"]))
        staff_user = await session.scalar(select(User).where(User.email == staff["user"]["email"]))
    assert user is not None
    assert staff_user is not None
    return {
        "service": pooled_app.state.assessments,
        "admin": pooled_app.state.assessments_admin,
        "user": user,
        "staff": staff_user,
        "test_id": uuid.UUID(test["id"]),
    }


def _answer(question_id: uuid.UUID, option: str, seq: int) -> AnswerIn:
    return AnswerIn(question_id=question_id, selected_options=[option], client_seq=seq)


async def test_20_concurrent_starts_create_one_attempt(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    results = await asyncio.gather(
        *(
            arena["service"].start_attempt(arena["user"], arena["test_id"], None)
            for _ in range(RACERS)
        )
    )
    assert len({r.attempt_id for r in results}) == 1
    assert sum(1 for r in results if not r.resumed) == 1
    async with session_factory() as session:
        attempts = await session.scalar(select(func.count()).select_from(TestAttempt))
    assert attempts == 1


async def test_20_concurrent_saves_of_one_question_leave_the_highest_client_seq(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user = arena["service"], arena["user"]
    attempt = await service.start_attempt(user, arena["test_id"], None)
    question_id = attempt.questions[0].question_id
    options = "ABCD"
    outcomes = await asyncio.gather(
        *(
            service.save_answers(
                user, attempt.attempt_id, [_answer(question_id, options[seq % 4], seq)]
            )
            for seq in range(1, RACERS + 1)
        )
    )
    assert sum(o.accepted for o in outcomes) >= 1
    assert sum(o.accepted + o.ignored_stale for o in outcomes) == RACERS
    async with session_factory() as session:
        row = await session.get_one(AttemptAnswer, (attempt.attempt_id, question_id))
    assert row.client_seq == RACERS
    assert row.selected_options == [options[RACERS % 4]]


async def test_20_concurrent_submits_score_the_attempt_once(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user = arena["service"], arena["user"]
    attempt = await service.start_attempt(user, arena["test_id"], None)
    await service.save_answers(
        user,
        attempt.attempt_id,
        [_answer(q.question_id, CORRECT, 1) for q in attempt.questions[:4]]
        + [_answer(attempt.questions[4].question_id, WRONG, 1)],
    )
    results = await asyncio.gather(
        *(service.submit_attempt(user, attempt.attempt_id) for _ in range(RACERS))
    )
    assert len({(r.score, r.correct, r.incorrect, r.skipped) for r in results}) == 1
    assert (results[0].correct, results[0].incorrect, results[0].skipped) == (4, 1, 1)
    async with session_factory() as session:
        events = await session.scalar(
            select(func.count()).where(OutboxEvent.event_type == "assessments.attempt_submitted")
        )
        scored_rows = await session.scalar(
            select(func.count()).where(
                AttemptAnswer.attempt_id == attempt.attempt_id,
                AttemptAnswer.is_correct.is_not(None),
            )
        )
    assert events == 1
    assert scored_rows == 5


async def test_saves_racing_a_submit_are_either_scored_or_refused_never_lost(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user = arena["service"], arena["user"]
    attempt = await service.start_attempt(user, arena["test_id"], None)

    async def save(index: int) -> str:
        question = attempt.questions[index % len(attempt.questions)]
        try:
            await service.save_answers(
                user, attempt.attempt_id, [_answer(question.question_id, CORRECT, 10 + index)]
            )
        except AppError as exc:
            return exc.error_code
        return "saved"

    async def submit() -> str:
        await service.submit_attempt(user, attempt.attempt_id)
        return "submitted"

    outcomes = await asyncio.gather(*(save(i) for i in range(12)), *(submit() for _ in range(4)))
    assert outcomes.count("submitted") == 4
    assert set(outcomes) <= {"saved", "submitted", "attempt_closed", "attempt_expired"}

    async with session_factory() as session:
        row = await session.get_one(TestAttempt, attempt.attempt_id)
        answers = (
            await session.scalars(
                select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt.attempt_id)
            )
        ).all()
    assert row.status == AttemptStatus.SUBMITTED
    # Every accepted answer was scored in the submit's transaction: nothing is accepted-but-lost.
    assert all(a.is_correct is True for a in answers if a.selected_options)
    assert row.correct == len([a for a in answers if a.selected_options])
    assert outcomes.count("saved") >= len(answers)


async def test_editing_a_test_racing_its_first_attempt_never_desyncs_the_snapshot(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    """The row lock on the test serialises 'edit a question' against 'first attempt starts':
    whichever wins, the attempt's marking snapshot equals the test's final question set."""
    async with session_factory() as session:
        spare = await session.scalar(
            select(Question.id)
            .join(ExamPaper, ExamPaper.id == Question.paper_id)
            .where(ExamPaper.paper_code == "SSC_CGL_2023_T1_S1")
        )
    assert spare is not None

    async def edit() -> str:
        try:
            await arena["admin"].replace_question(
                arena["staff"].id, arena["test_id"], 1, QuestionReplaceIn(question_id=spare)
            )
        except AppError as exc:
            return exc.error_code
        return "replaced"

    async def begin() -> str:
        await arena["service"].start_attempt(arena["user"], arena["test_id"], None)
        return "started"

    outcomes = await asyncio.gather(*(edit() for _ in range(6)), *(begin() for _ in range(6)))
    assert "started" in outcomes
    async with session_factory() as session:
        test = await session.get_one(Test, arena["test_id"])
        current = set(
            await session.scalars(
                select(TestQuestion.question_id).where(TestQuestion.test_id == arena["test_id"])
            )
        )
        attempt = await session.scalar(select(TestAttempt))
    assert test.locked_at is not None
    assert attempt is not None
    assert {uuid.UUID(q) for q in attempt.scoring_snapshot["questions"]} == current
    assert outcomes.count("replaced") <= 1  # the first edit wins; a repeat is "already in test"
