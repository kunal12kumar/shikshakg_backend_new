"""The staff home screen numbers (Phase 18): each count is what it says, the week is a rolling seven
days, and money is shown to administrators only."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.commerce.models import Order
from app.modules.examevents.models import ExamEvent
from app.modules.identity.models import User
from app.modules.questions.models import Question
from tests.helpers import bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox
from tests.integration.test_commerce_refunds import _paid_order
from tests.integration.test_exam_events import day, make
from tests.integration.test_pyq import bank  # noqa: F401 - a fixture: published questions to report

Sessions = async_sessionmaker[AsyncSession]
STATS = "/api/v1/admin/dashboard/stats"


async def stats(client: AsyncClient, who: dict[str, Any]) -> dict[str, Any]:
    response = await client.get(STATS, headers=bearer(who))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def student(client: AsyncClient, mailbox: Mailbox, name: str) -> dict[str, Any]:
    return await register_and_activate(client, mailbox, unique_email(name))


async def set_user(sessions: Sessions, tokens: dict[str, Any], **values: Any) -> None:
    async with sessions() as session, session.begin():
        await session.execute(update(User).where(User.email == tokens["user"]["email"]).values(**values))


async def test_the_student_numbers_count_the_right_people_over_a_rolling_week(
    client: AsyncClient, mailbox: Mailbox, staff: dict[str, Any], session_factory: Sessions
) -> None:
    now = utcnow()
    recent = await student(client, mailbox, "recent")  # signed in a day ago
    old = await student(client, mailbox, "old")  # joined three weeks ago, last seen ten days ago
    never = await student(client, mailbox, "never")  # joined now, never signed in since
    gone = await student(client, mailbox, "gone")  # suspended: not an active student
    await set_user(session_factory, recent, last_login_at=now - timedelta(days=1))
    await set_user(session_factory, old, last_login_at=now - timedelta(days=10), created_at=now - timedelta(days=21))
    await set_user(session_factory, never, last_login_at=None)
    await set_user(session_factory, gone, last_login_at=now - timedelta(hours=1), status="suspended")

    body = (await stats(client, staff))["students"]
    # staff accounts are never counted; the suspended student is joined but not active or seen
    assert body == {"active": 3, "joined_this_week": 3, "seen_this_week": 1}
    assert (await stats(client, staff))["window_days"] == 7


async def test_content_numbers_follow_reports_questions_in_review_and_stale_dates(
    client: AsyncClient,
    bank: dict[str, Any],  # noqa: F811
    staff: dict[str, Any],
    student: dict[str, Any],
    session_factory: Sessions,
) -> None:
    before = (await stats(client, staff))["content"]
    async with session_factory() as session:
        ids = list((await session.scalars(select(Question.id).where(Question.status == "published").limit(2))).all())
    for question_id in ids:
        reported = await client.post(f"/api/v1/questions/{question_id}/report", json={"reason": "wrong_answer"}, headers=bearer(student))
        assert reported.status_code == 200, reported.text
    after = (await stats(client, staff))["content"]
    assert after["open_reports"] == before["open_reports"] + 2
    assert after["questions_in_review"] == before["questions_in_review"]  # a couple of reports do not move a question

    # Staff sending a published question back to review is one more waiting for review.
    moved = await client.post(f"/api/v1/admin/questions/{ids[0]}/status", headers=bearer(staff), json={"status": "in_review", "note": "check the key"})
    assert moved.status_code == 200, moved.text
    after = (await stats(client, staff))["content"]
    assert after["questions_in_review"] == before["questions_in_review"] + 1

    # A published date that starts soon and was last checked long ago is stale; a fresh one is not.
    stale = await make(client, staff, title="Checked long ago", starts_on=day(20))
    await make(client, staff, title="Checked today", starts_on=day(21))
    far = await make(client, staff, title="Too far away", starts_on=day(200))
    async with session_factory() as session, session.begin():
        for event, days in ((stale, 45), (far, 45)):
            await session.execute(update(ExamEvent).where(ExamEvent.id == uuid.UUID(event["id"])).values(source_checked_at=utcnow() - timedelta(days=days)))
    assert (await stats(client, staff))["content"]["stale_exam_dates"] == after["stale_exam_dates"] + 1


async def test_money_is_for_administrators_and_counts_this_weeks_paid_orders(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict[str, Any],
    editor: dict[str, Any],
    student: dict[str, Any],
    gateway: Any,
    session_factory: Sessions,
) -> None:
    empty = (await stats(commerce_client, staff))["commerce"]
    assert empty == {"orders_this_week": 0, "revenue_this_week": "0.00", "refunds_waiting": 0}

    order = await _paid_order(commerce_client, staff, student, gateway, amount="499.00")
    paid = (await stats(commerce_client, staff))["commerce"]
    assert paid["orders_this_week"] == 1 and Decimal(paid["revenue_this_week"]) == Decimal(order["total_amount"])
    assert paid["refunds_waiting"] == 0

    asked = await commerce_client.post(f"/api/v1/orders/{order['id']}/refund-request", headers=bearer(student), json={"reason": "changed my mind"})
    assert asked.status_code in (200, 201), asked.text
    assert (await stats(commerce_client, staff))["commerce"]["refunds_waiting"] == 1

    # An editor sees the rest of the screen without the money.
    assert (await stats(commerce_client, editor))["commerce"] is None
    assert "content" in await stats(commerce_client, editor)

    # A payment from last month is not this week's.
    async with session_factory() as session, session.begin():
        await session.execute(update(Order).where(Order.id == uuid.UUID(order["id"])).values(paid_at=utcnow() - timedelta(days=10)))
    older = (await stats(commerce_client, staff))["commerce"]
    assert older["orders_this_week"] == 0 and Decimal(older["revenue_this_week"]) == 0


async def test_the_numbers_need_a_staff_account_and_are_never_cached(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    assert (await client.get(STATS)).status_code == 401
    assert (await client.get(STATS, headers=bearer(student))).status_code == 403
    for who in (staff, editor):
        response = await client.get(STATS, headers=bearer(who))
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
    assert set((await stats(client, staff))) == {"generated_at", "window_days", "students", "content", "commerce"}
    assert (await stats(client, staff))["commerce"] is not None and (await stats(client, editor))["commerce"] is None
