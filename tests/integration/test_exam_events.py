"""Exam events over HTTP against real PostgreSQL: what students may see, the draft -> published ->
retired lifecycle, corrections that replace a published event atomically, the re-check and
staleness list, exam isolation, validation (only https official links), audit, and races."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.examevents import service as events_service
from app.modules.examevents.models import ExamEvent
from app.modules.examevents.service import today_ist
from app.platform.audit.models import AdminAuditLog
from tests.helpers import bearer
from tests.integration.test_recommendations_content import count_statements

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

SOURCE = "https://ssc.gov.in/notice/2026-cgl"


def day(offset: int) -> str:
    return (today_ist() + timedelta(days=offset)).isoformat()


def body(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "kind": "exam_date",
        "title": "Tier 1 examination",
        "starts_on": day(30),
        "certainty": "confirmed",
        "source_url": SOURCE,
    }
    data.update(overrides)
    return data


def fields(**overrides: Any) -> dict[str, Any]:
    """The body for editing or revising: everything except the kind, which is fixed."""
    data = body(**overrides)
    del data["kind"]
    return data


def create(client: AsyncClient, staff: dict[str, Any], slug: str = "ssc-cgl", **kw: Any) -> Any:
    return client.post(f"/api/v1/admin/exams/{slug}/events", headers=bearer(staff), json=body(**kw))


async def make(
    client: AsyncClient, staff: dict[str, Any], *, publish: bool = True, **kw: Any
) -> dict[str, Any]:
    response = await create(client, staff, **kw)
    assert response.status_code == 201, response.text
    event: dict[str, Any] = response.json()
    if publish:
        event = await act(client, staff, event["id"], "publish")
    return event


async def act(client: AsyncClient, staff: dict[str, Any], event_id: str, verb: str) -> Any:
    response = await client.post(
        f"/api/v1/admin/exam-events/{event_id}/{verb}", headers=bearer(staff)
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


async def visible(
    client: AsyncClient, user: dict[str, Any], slug: str = "ssc-cgl", query: str = ""
) -> dict[str, Any]:
    response = await client.get(f"/api/v1/exams/{slug}/events{query}", headers=bearer(user))
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


# ── what a student sees ─────────────────────────────────────────────────────────────────────────


async def test_a_draft_is_invisible_and_a_published_event_shows_its_source_and_nothing_internal(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    draft = await make(client, staff, publish=False, note="phone call with the board")
    assert draft["status"] == "draft"
    assert (await visible(client, student))["events"] == []

    await act(client, staff, draft["id"], "publish")
    shown = await visible(client, student)
    assert "official source" in shown["notice"]
    assert shown["as_of"] == today_ist().isoformat()
    (event,) = shown["events"]
    assert event["source_url"] == SOURCE
    assert event["days_until"] == 30
    assert event["certainty"] == "confirmed"
    assert event["source_checked_at"]
    assert set(event) == {
        "id",
        "kind",
        "title",
        "stage_slug",
        "starts_on",
        "ends_on",
        "certainty",
        "source_url",
        "source_checked_at",
        "days_until",
    }  # no note, status, author or revision links


async def test_signing_in_is_required_and_students_cannot_use_the_staff_routes(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    event = await make(client, staff)
    assert (await client.get("/api/v1/exams/ssc-cgl/events")).status_code == 401
    forbidden = [
        await client.post(
            "/api/v1/admin/exams/ssc-cgl/events", headers=bearer(student), json=body()
        ),
        await client.get("/api/v1/admin/exams/ssc-cgl/events", headers=bearer(student)),
        await client.get("/api/v1/admin/exam-events/stale", headers=bearer(student)),
        await client.put(
            f"/api/v1/admin/exam-events/{event['id']}", headers=bearer(student), json=fields()
        ),
        *[
            await client.post(
                f"/api/v1/admin/exam-events/{event['id']}/{verb}", headers=bearer(student)
            )
            for verb in ("publish", "retire", "recheck")
        ],
        await client.post(
            f"/api/v1/admin/exam-events/{event['id']}/revise",
            headers=bearer(student),
            json=fields(),
        ),
    ]
    assert [r.status_code for r in forbidden] == [403] * len(forbidden)


async def test_events_are_soonest_first_filter_by_kind_and_hide_what_has_ended(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await make(client, staff, kind="result", title="Result", starts_on=day(90))
    await make(client, staff, kind="admit_card", title="Admit card", starts_on=day(20))
    await make(
        client,
        staff,
        kind="application_close",
        title="Window",
        starts_on=day(-5),
        ends_on=day(3),
    )
    await make(client, staff, kind="notification", title="Old notice", starts_on=day(-40))

    shown = (await visible(client, student))["events"]
    assert [e["title"] for e in shown] == ["Window", "Admit card", "Result"]  # soonest first
    assert shown[0]["days_until"] == -5  # started, still open

    only = await visible(client, student, query="?kind=result&kind=admit_card")
    assert [e["title"] for e in only["events"]] == ["Admit card", "Result"]

    back = await visible(client, student, query=f"?from={day(-60)}")
    assert "Old notice" in [e["title"] for e in back["events"]]
    assert (await visible(client, student, query="?limit=1"))["events"][0]["title"] == "Window"
    bad = await client.get("/api/v1/exams/ssc-cgl/events?kind=bogus", headers=bearer(student))
    assert bad.status_code == 422


async def test_a_cancelled_event_is_shown_as_cancelled_not_hidden(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await make(client, staff, certainty="cancelled", title="Postponed")
    (event,) = (await visible(client, student))["events"]
    assert event["certainty"] == "cancelled"


async def test_events_belong_to_their_exam_and_an_unknown_exam_is_not_found(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    await make(client, staff)
    assert (await visible(client, student, slug="ssc-chsl"))["events"] == []
    missing = await client.get("/api/v1/exams/no-such-exam/events", headers=bearer(student))
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "exam_not_found"
    assert (await create(client, staff, slug="no-such-exam")).status_code == 404


async def test_today_is_the_indian_date_so_an_event_ends_when_india_says_it_ends(
    client: AsyncClient,
    staff: dict[str, Any],
    student: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make(client, staff, title="Today", starts_on=day(0))
    india_tomorrow = day(1)  # worked out before the clock is patched
    # 00:30 IST tomorrow is still 19:00 UTC today: UTC says "today", India says "tomorrow".
    tomorrow_midnight_ist = datetime.combine(
        today_ist() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
    ) - timedelta(hours=5, minutes=30)
    monkeypatch.setattr(
        events_service, "utcnow", lambda: tomorrow_midnight_ist + timedelta(minutes=30)
    )
    shown = await visible(client, student)
    assert shown["as_of"] == india_tomorrow
    assert shown["events"] == []  # a one-day event is over once India's date has moved on


# ── lifecycle ───────────────────────────────────────────────────────────────────────────────────


async def test_only_a_draft_can_be_edited_and_edits_are_audited(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    draft = await make(client, staff, publish=False)
    url = f"/api/v1/admin/exam-events/{draft['id']}"
    edited = await client.put(url, headers=bearer(staff), json=fields(title="Corrected title"))
    assert edited.status_code == 200
    assert edited.json()["title"] == "Corrected title"

    await act(client, staff, draft["id"], "publish")
    refused = await client.put(url, headers=bearer(staff), json=fields(title="Sneaky"))
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "exam_event_not_draft"
    assert (await visible(client, student))["events"][0]["title"] == "Corrected title"
    assert (
        await client.put(
            url.replace(draft["id"], "0" * 8 + draft["id"][8:]),
            headers=bearer(staff),
            json=fields(),
        )
    ).status_code == 404

    async with session_factory() as session:
        actions = list(
            await session.scalars(
                select(AdminAuditLog.action)
                .where(AdminAuditLog.entity_id == draft["id"])
                .order_by(AdminAuditLog.created_at, AdminAuditLog.id)
            )
        )
    assert actions == ["exam_events.created", "exam_events.updated", "exam_events.published"]


async def test_publishing_is_idempotent_and_a_retired_event_cannot_come_back(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    event = await make(client, staff)
    again = await act(client, staff, event["id"], "publish")
    assert again["published_at"] == event["published_at"]

    retired = await act(client, staff, event["id"], "retire")
    assert retired["status"] == "retired"
    assert (await act(client, staff, event["id"], "retire"))["status"] == "retired"
    assert (await visible(client, student))["events"] == []
    back = await client.post(
        f"/api/v1/admin/exam-events/{event['id']}/publish", headers=bearer(staff)
    )
    assert back.status_code == 409
    assert back.json()["error"]["code"] == "exam_event_retired"


async def test_a_correction_replaces_the_published_event_only_when_it_is_published(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    original = await make(client, staff, starts_on=day(30))
    revise_url = f"/api/v1/admin/exam-events/{original['id']}/revise"
    revision = await client.post(revise_url, headers=bearer(staff), json=fields(starts_on=day(45)))
    assert revision.status_code == 201
    draft = revision.json()
    assert draft["status"] == "draft"
    assert draft["supersedes_id"] == original["id"]
    assert draft["kind"] == original["kind"]

    # Until the correction is published students keep seeing exactly the old date.
    assert [e["days_until"] for e in (await visible(client, student))["events"]] == [30]

    # One correction at a time.
    second = await client.post(revise_url, headers=bearer(staff), json=fields(starts_on=day(50)))
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "revision_in_progress"
    assert second.json()["error"]["details"]["draft_id"] == draft["id"]

    await act(client, staff, draft["id"], "publish")
    assert [e["days_until"] for e in (await visible(client, student))["events"]] == [45]
    listing = await client.get(
        "/api/v1/admin/exams/ssc-cgl/events?status=retired", headers=bearer(staff)
    )
    assert [e["id"] for e in listing.json()] == [original["id"]]  # history is kept

    # A retired or draft event cannot itself be revised.
    for stale_id in (original["id"],):
        no = await client.post(
            f"/api/v1/admin/exam-events/{stale_id}/revise", headers=bearer(staff), json=fields()
        )
        assert no.status_code == 409
        assert no.json()["error"]["code"] == "exam_event_not_published"


async def test_a_revision_published_after_its_target_was_retired_does_not_fail(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    original = await make(client, staff)
    draft = (
        await client.post(
            f"/api/v1/admin/exam-events/{original['id']}/revise",
            headers=bearer(staff),
            json=fields(starts_on=day(40)),
        )
    ).json()
    await act(client, staff, original["id"], "retire")
    await act(client, staff, draft["id"], "publish")
    assert [e["days_until"] for e in (await visible(client, student))["events"]] == [40]


# ── re-checking ─────────────────────────────────────────────────────────────────────────────────


async def test_the_stale_list_names_close_events_not_checked_lately_and_a_recheck_clears_them(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    long_ago = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    close_old = await make(
        client, staff, title="Close, old", starts_on=day(10), source_checked_at=long_ago
    )
    await make(client, staff, title="Close, fresh", starts_on=day(10))
    await make(client, staff, title="Far, old", starts_on=day(200), source_checked_at=long_ago)
    await make(client, staff, title="Past, old", starts_on=day(-20), source_checked_at=long_ago)

    url = "/api/v1/admin/exam-events/stale"
    stale = (await client.get(url, headers=bearer(staff))).json()
    assert [e["title"] for e in stale] == ["Close, old"]
    wide = (await client.get(f"{url}?within_days=365", headers=bearer(staff))).json()
    assert [e["title"] for e in wide] == ["Close, old", "Far, old"]

    rechecked = await act(client, staff, close_old["id"], "recheck")
    assert rechecked["source_checked_at"] > close_old["source_checked_at"]
    assert (await client.get(url, headers=bearer(staff))).json() == []
    shown = (await visible(client, student))["events"]
    assert [e["source_checked_at"] for e in shown if e["title"] == "Close, old"] == [
        rechecked["source_checked_at"]
    ]

    draft = await make(client, staff, publish=False)
    no = await client.post(
        f"/api/v1/admin/exam-events/{draft['id']}/recheck", headers=bearer(staff)
    )
    assert no.status_code == 409


# ── validation ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        ({"source_url": "http://ssc.gov.in/notice"}, "plain http"),
        ({"source_url": "ssc.gov.in/notice"}, "no scheme"),
        ({"source_url": "https://user:pw@ssc.gov.in/x"}, "credentials in the link"),
        ({"source_url": "https://ssc.gov.in/a b"}, "a space"),
        ({"source_url": "javascript:alert(1)"}, "script link"),
        ({"source_url": "https://" + "a" * 500}, "too long"),
        ({"starts_on": day(10), "ends_on": day(9)}, "ends before it starts"),
        ({"starts_on": "1999-12-31"}, "year out of range"),
        ({"kind": "party"}, "unknown kind"),
        ({"certainty": "probably"}, "unknown certainty"),
        ({"title": "   "}, "empty title"),
        ({"title": "x" * 201}, "title too long"),
        ({"source_checked_at": (datetime.now(UTC) + timedelta(days=2)).isoformat()}, "future"),
        ({"source_checked_at": "2026-10-02T10:00:00"}, "no time zone"),
        ({"surprise": 1}, "unknown field"),
    ],
)
async def test_bad_input_is_rejected(
    client: AsyncClient, staff: dict[str, Any], overrides: dict[str, Any], why: str
) -> None:
    response: Response = await create(client, staff, **overrides)
    assert response.status_code == 422, (why, response.text)


async def test_the_database_itself_refuses_a_non_https_link_and_reversed_dates(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    event = await make(client, staff)
    for column, value in (
        ("source_url", "http://ssc.gov.in/x"),
        ("ends_on", datetime.now(UTC).date() - timedelta(days=400)),
    ):
        async with session_factory() as session:
            row = await session.get(ExamEvent, event["id"])
            assert row is not None
            setattr(row, column, value)
            with pytest.raises(IntegrityError):
                await session.commit()


# ── races ───────────────────────────────────────────────────────────────────────────────────────


async def test_eight_simultaneous_publishes_publish_once(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    draft = await make(client, staff, publish=False)
    results = await asyncio.gather(
        *(
            client.post(f"/api/v1/admin/exam-events/{draft['id']}/publish", headers=bearer(staff))
            for _ in range(8)
        )
    )
    assert [r.status_code for r in results] == [200] * 8
    assert len({r.json()["published_at"] for r in results}) == 1
    async with session_factory() as session:
        published = await session.scalar(
            select(func.count())
            .select_from(AdminAuditLog)
            .where(
                AdminAuditLog.entity_id == draft["id"],
                AdminAuditLog.action == "exam_events.published",
            )
        )
    assert published == 1


async def test_simultaneous_corrections_make_one_draft(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    original = await make(client, staff)
    results = await asyncio.gather(
        *(
            client.post(
                f"/api/v1/admin/exam-events/{original['id']}/revise",
                headers=bearer(staff),
                json=fields(starts_on=day(40 + i)),
            )
            for i in range(4)
        )
    )
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]
    async with session_factory() as session:
        drafts = await session.scalar(
            select(func.count())
            .select_from(ExamEvent)
            .where(ExamEvent.supersedes_id == original["id"])
        )
    assert drafts == 1


async def test_publishing_a_revision_while_the_old_event_is_retired_leaves_one_current_row(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    original = await make(client, staff)
    draft = (
        await client.post(
            f"/api/v1/admin/exam-events/{original['id']}/revise",
            headers=bearer(staff),
            json=fields(starts_on=day(41)),
        )
    ).json()
    publish: Callable[[], Any] = lambda: client.post(  # noqa: E731
        f"/api/v1/admin/exam-events/{draft['id']}/publish", headers=bearer(staff)
    )
    retire: Callable[[], Any] = lambda: client.post(  # noqa: E731
        f"/api/v1/admin/exam-events/{original['id']}/retire", headers=bearer(staff)
    )
    results = await asyncio.gather(publish(), retire(), publish(), retire())
    assert [r.status_code for r in results] == [200] * 4
    assert [e["days_until"] for e in (await visible(client, student))["events"]] == [41]


async def test_the_number_of_queries_does_not_grow_with_the_number_of_events(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], app: FastAPI
) -> None:
    await make(client, staff, title="Event 0", starts_on=day(1))
    await visible(client, student)
    with count_statements(app) as small:
        await visible(client, student)
    for i in range(1, 16):
        await make(client, staff, title=f"Event {i}", starts_on=day(i + 1))
    with count_statements(app) as large:
        shown = await visible(client, student)
    assert len(shown["events"]) == 16
    assert len(large) == len(small)
