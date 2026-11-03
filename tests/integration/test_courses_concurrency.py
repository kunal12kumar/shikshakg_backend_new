"""Course concurrency (plan §8 #15): heartbeat storms and stale tabs against the real database.
Races call the service of `pooled_app` directly (a pool big enough that the database is what
serialises them, and no per-user HTTP rate limit in the way)."""

import asyncio
import random
import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.courses.models import Bookmark, CourseEnrollment, LectureProgress
from app.modules.courses.schemas import BookmarkIn, ProgressIn
from app.modules.identity.models import User
from tests.course_helpers import build_course, give_course_access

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
    await give_course_access(client, staff, student)
    built = await build_course(client, staff)
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == student["user"]["email"]))
    assert user is not None
    return {
        "service": pooled_app.state.courses,
        "user": user,
        "course_id": built["course"]["id"],
        "lectures": [uuid.UUID(i) for i in built["lectures"]],
    }


def _beat(position: int, watched: int, seq: int) -> ProgressIn:
    return ProgressIn(position_seconds=position, watched_seconds=watched, client_seq=seq)


async def test_20_concurrent_heartbeats_leave_the_latest_seq_and_the_most_watched(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user, (lecture, _) = arena["service"], arena["user"], arena["lectures"]
    order = list(range(1, RACERS + 1))
    random.Random(3).shuffle(order)
    outcomes = await asyncio.gather(
        *(service.save_progress(user, lecture, _beat(seq * 10, seq * 10, seq)) for seq in order)
    )
    assert sum(o.accepted for o in outcomes) >= 1
    async with session_factory() as session:
        row = await session.get_one(LectureProgress, (user.id, lecture))
    assert row.client_seq == RACERS
    assert row.position_seconds == RACERS * 10
    assert row.watched_seconds == RACERS * 10, "watched only ever grows"


async def test_watched_never_moves_backwards_when_a_stale_tab_reports_less(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user, (lecture, _) = arena["service"], arena["user"], arena["lectures"]
    await service.save_progress(user, lecture, _beat(300, 300, 5))
    outcomes = await asyncio.gather(
        *(service.save_progress(user, lecture, _beat(1, 1, seq)) for seq in range(6, 6 + RACERS))
    )
    assert all(o.watched_seconds >= 300 for o in outcomes)
    async with session_factory() as session:
        row = await session.get_one(LectureProgress, (user.id, lecture))
    assert row.watched_seconds == 300


async def test_concurrent_completions_of_two_lectures_give_an_exact_course_progress(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user, lectures = arena["service"], arena["user"], arena["lectures"]
    await asyncio.gather(
        *(
            service.save_progress(user, lectures[i % 2], _beat(600, 600, 1 + i // 2))
            for i in range(RACERS)
        )
    )
    async with session_factory() as session:
        enrollment = await session.scalar(select(CourseEnrollment))
        rows = await session.scalar(select(func.count()).select_from(LectureProgress))
    assert enrollment is not None
    assert (enrollment.completed_lectures, enrollment.progress_pct) == (2, Decimal("100.00"))
    assert rows == 2


async def test_20_concurrent_first_opens_create_one_enrollment(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user, lectures = arena["service"], arena["user"], arena["lectures"]
    results = await asyncio.gather(
        *(service.playback(user, lectures[i % 2]) for i in range(RACERS))
    )
    assert all(r.url for r in results)
    async with session_factory() as session:
        enrollments = await session.scalar(select(func.count()).select_from(CourseEnrollment))
    assert enrollments == 1


async def test_20_concurrent_identical_bookmarks_make_one_row(
    arena: dict[str, Any], session_factory: Sessions
) -> None:
    service, user, (lecture, _) = arena["service"], arena["user"], arena["lectures"]
    results = await asyncio.gather(
        *(service.add_bookmark(user, BookmarkIn(lecture_id=lecture)) for _ in range(RACERS))
    )
    assert len({bookmark.id for bookmark, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    async with session_factory() as session:
        rows = await session.scalar(select(func.count()).select_from(Bookmark))
    assert rows == 1
