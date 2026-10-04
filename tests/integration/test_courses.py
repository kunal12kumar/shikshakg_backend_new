"""Courses end to end over HTTP: the public outline, access-gated playback and downloads, progress,
bookmarks, notes, related links and the admin build/order/upload flow."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.catalog.models import Topic
from app.modules.courses.models import Lecture, LectureProgress
from app.platform.storage.local import ObjectNotFoundError
from tests.assessment_helpers import import_paper
from tests.course_helpers import (
    FORBIDDEN_IN_OUTLINE,
    VIDEO,
    build_course,
    give_course_access,
)
from tests.helpers import bearer, register_and_activate, unique_email

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value)) if value else set()
    return set()


@pytest.fixture
async def learner(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> dict[str, Any]:
    await give_course_access(client, staff, student)
    return student


@pytest.fixture
async def course(client: AsyncClient, staff: dict[str, Any]) -> dict[str, Any]:
    return await build_course(client, staff)


# ── outline & access ─────────────────────────────────────────────────────────────────────────


async def test_the_public_outline_lists_published_content_without_any_media_urls(
    client: AsyncClient, staff: dict[str, Any], course: dict[str, Any]
) -> None:
    await build_course(client, staff, slug="draft-course", publish=False)
    listed = await client.get("/api/v1/exams/ssc-cgl/courses")
    assert listed.status_code == 200
    (summary,) = listed.json()
    assert (summary["lecture_count"], summary["total_duration_seconds"]) == (2, 1200)
    outline = await client.get(f"/api/v1/courses/{course['course']['id']}")
    assert outline.status_code == 200
    body = outline.json()
    assert not _keys(body) & FORBIDDEN_IN_OUTLINE
    (section,) = body["sections"]
    assert [lec["title"] for lec in section["chapters"][0]["lectures"]] == [
        "Lecture 1",
        "Lecture 2",
    ]
    assert all(lec["status"] is None for lec in section["chapters"][0]["lectures"])


async def test_an_unpublished_course_is_invisible_to_the_public_but_not_to_staff(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    draft = await build_course(client, staff, publish=False)
    course_id = draft["course"]["id"]
    assert (await client.get(f"/api/v1/courses/{course_id}")).status_code == 404
    seen = await client.get(f"/api/v1/admin/courses/{course_id}", headers=bearer(staff))
    assert seen.status_code == 200
    assert seen.json()["status"] == "draft"


async def test_playback_needs_a_course_entitlement_and_names_what_to_buy(
    client: AsyncClient, student: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    denied = await client.get(f"/api/v1/lectures/{lecture_id}/playback", headers=bearer(student))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "entitlement_required"
    assert denied.json()["error"]["details"]["exam_slug"] == "ssc-cgl"
    assert (await client.get(f"/api/v1/lectures/{lecture_id}/playback")).status_code == 401


async def test_a_test_series_entitlement_does_not_unlock_courses(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], course: dict[str, Any]
) -> None:
    from tests.assessment_helpers import give_test_series_access

    await give_test_series_access(client, staff, student)
    response = await client.get(
        f"/api/v1/lectures/{course['lectures'][0]}/playback", headers=bearer(student)
    )
    assert response.status_code == 403


async def test_an_entitlement_for_another_exam_does_not_unlock_the_lecture(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], course: dict[str, Any]
) -> None:
    await give_course_access(client, staff, student, exam="bpsc")
    response = await client.get(
        f"/api/v1/lectures/{course['lectures'][0]}/playback", headers=bearer(student)
    )
    assert response.status_code == 403


async def test_a_free_preview_lecture_plays_without_a_purchase(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    built = await build_course(client, staff, free_first=True)
    free, paid = built["lectures"]
    assert (
        await client.get(f"/api/v1/lectures/{free}/playback", headers=bearer(student))
    ).status_code == 200
    assert (
        await client.get(f"/api/v1/lectures/{paid}/playback", headers=bearer(student))
    ).status_code == 403


async def test_playback_returns_a_short_lived_signed_url_that_serves_the_video(
    client: AsyncClient, learner: dict[str, Any], course: dict[str, Any]
) -> None:
    response = await client.get(
        f"/api/v1/lectures/{course['lectures'][0]}/playback", headers=bearer(learner)
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    playback = response.json()
    assert playback["expires_in"] == 3600
    assert playback["resume_position_seconds"] == 0
    assert playback["duration_seconds"] == 600
    video = await client.get(playback["url"])
    assert video.status_code == 200
    assert video.content == VIDEO
    forged = await client.get(playback["url"][:-4] + "abcd")
    assert forged.status_code == 404


async def test_an_unpublished_lecture_cannot_be_played_by_students(
    client: AsyncClient, staff: dict[str, Any], learner: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][1]
    await client.patch(
        f"/api/v1/admin/lectures/{lecture_id}", headers=bearer(staff), json={"status": "draft"}
    )
    assert (
        await client.get(f"/api/v1/lectures/{lecture_id}/playback", headers=bearer(learner))
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/lectures/{lecture_id}/playback", headers=bearer(staff))
    ).status_code == 200


# ── progress ─────────────────────────────────────────────────────────────────────────────────


def _beat(position: int, watched: int, seq: int, **extra: Any) -> dict[str, Any]:
    return {"position_seconds": position, "watched_seconds": watched, "client_seq": seq, **extra}


async def test_heartbeats_are_monotonic_and_resume_where_you_left_off(
    client: AsyncClient, learner: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    url = f"/api/v1/lectures/{lecture_id}/progress"
    first = await client.put(url, headers=bearer(learner), json=_beat(100, 100, 1))
    assert first.status_code == 200
    assert first.json()["accepted"] is True
    newer = await client.put(url, headers=bearer(learner), json=_beat(50, 60, 3))  # rewound
    assert (newer.json()["position_seconds"], newer.json()["watched_seconds"]) == (50, 100)
    stale = await client.put(url, headers=bearer(learner), json=_beat(500, 500, 2))
    assert stale.json()["accepted"] is False
    assert stale.json()["position_seconds"] == 50
    playback = await client.get(f"/api/v1/lectures/{lecture_id}/playback", headers=bearer(learner))
    assert playback.json()["resume_position_seconds"] == 50


async def test_watching_most_of_a_lecture_completes_it_and_updates_the_course_progress(
    client: AsyncClient, learner: dict[str, Any], course: dict[str, Any]
) -> None:
    first, second = course["lectures"]
    below = await client.put(
        f"/api/v1/lectures/{first}/progress", headers=bearer(learner), json=_beat(500, 539, 1)
    )
    assert below.json()["completed"] is False  # 90% of 600 is 540
    done = await client.put(
        f"/api/v1/lectures/{first}/progress", headers=bearer(learner), json=_beat(560, 540, 2)
    )
    assert done.json()["completed"] is True
    assert Decimal(done.json()["course_progress_pct"]) == Decimal("50.00")
    marked = await client.put(
        f"/api/v1/lectures/{second}/progress",
        headers=bearer(learner),
        json=_beat(10, 10, 1, completed=True),
    )
    assert marked.json()["completed"] is True
    progress = (
        await client.get(
            f"/api/v1/courses/{course['course']['id']}/progress", headers=bearer(learner)
        )
    ).json()
    assert (progress["total_lectures"], progress["completed_lectures"]) == (2, 2)
    assert Decimal(progress["progress_pct"]) == Decimal("100.00")
    assert {p["lecture_id"] for p in progress["lectures"]} == {first, second}


async def test_completion_is_sticky(
    client: AsyncClient, learner: dict[str, Any], course: dict[str, Any], session_factory: Sessions
) -> None:
    lecture_id = course["lectures"][0]
    url = f"/api/v1/lectures/{lecture_id}/progress"
    await client.put(url, headers=bearer(learner), json=_beat(600, 600, 1))
    later = await client.put(url, headers=bearer(learner), json=_beat(5, 5, 2))
    assert later.json()["completed"] is True
    async with session_factory() as session:
        row = await session.scalar(select(LectureProgress))
    assert row is not None
    assert row.completed_at is not None


async def test_progress_needs_access_and_validates_input(
    client: AsyncClient, student: dict[str, Any], learner: dict[str, Any], course: dict[str, Any]
) -> None:
    url = f"/api/v1/lectures/{course['lectures'][0]}/progress"
    assert (await client.put(url, json=_beat(1, 1, 1))).status_code == 401
    assert (await client.put(url, headers=bearer(learner), json=_beat(-1, 1, 1))).status_code == 422


# ── bookmarks ────────────────────────────────────────────────────────────────────────────────


async def test_bookmarks_are_idempotent_owner_scoped_and_paginated(
    client: AsyncClient, staff: dict[str, Any], learner: dict[str, Any], course: dict[str, Any]
) -> None:
    first, second = course["lectures"]
    created = await client.post(
        "/api/v1/users/me/bookmarks",
        headers=bearer(learner),
        json={"lecture_id": first, "note": "revise"},
    )
    assert created.status_code == 201
    again = await client.post(
        "/api/v1/users/me/bookmarks", headers=bearer(learner), json={"lecture_id": first}
    )
    assert again.status_code == 200
    assert again.json()["id"] == created.json()["id"]
    assert created.json()["lecture_title"] == "Lecture 1"
    await client.post(
        "/api/v1/users/me/bookmarks", headers=bearer(learner), json={"lecture_id": second}
    )
    listed = await client.get("/api/v1/users/me/bookmarks?limit=1", headers=bearer(learner))
    assert listed.json()["has_more"] is True
    assert listed.json()["items"][0]["lecture_id"] == second  # newest first

    stranger = await client.delete(
        f"/api/v1/users/me/bookmarks/{created.json()['id']}", headers=bearer(staff)
    )
    assert stranger.status_code == 404
    deleted = await client.delete(
        f"/api/v1/users/me/bookmarks/{created.json()['id']}", headers=bearer(learner)
    )
    assert deleted.status_code == 204


async def test_a_bookmark_needs_exactly_one_target_and_a_real_one(
    client: AsyncClient, learner: dict[str, Any]
) -> None:
    both = {
        "lecture_id": "0198d4a0-0000-7000-8000-000000000000",
        "question_id": "0198d4a0-0000-7000-8000-000000000001",
    }
    assert (
        await client.post("/api/v1/users/me/bookmarks", headers=bearer(learner), json=both)
    ).status_code == 422
    assert (
        await client.post("/api/v1/users/me/bookmarks", headers=bearer(learner), json={})
    ).status_code == 422
    missing = await client.post(
        "/api/v1/users/me/bookmarks",
        headers=bearer(learner),
        json={"lecture_id": "0198d4a0-0000-7000-8000-000000000000"},
    )
    assert missing.status_code == 404


async def test_a_question_can_be_bookmarked(
    client: AsyncClient, staff: dict[str, Any], learner: dict[str, Any], session_factory: Sessions
) -> None:
    from app.modules.questions.models import Question

    await import_paper(client, staff, session_factory, count=2)
    async with session_factory() as session:
        question_id = str(await session.scalar(select(Question.id).limit(1)))
    created = await client.post(
        "/api/v1/users/me/bookmarks", headers=bearer(learner), json={"question_id": question_id}
    )
    assert created.status_code == 201
    assert created.json()["kind"] == "question"
    assert created.json()["lecture_id"] is None


# ── notes ────────────────────────────────────────────────────────────────────────────────────


async def test_notes_are_private_to_their_author_and_need_lecture_access(
    client: AsyncClient,
    staff: dict[str, Any],
    learner: dict[str, Any],
    course: dict[str, Any],
) -> None:
    lecture_id = course["lectures"][0]
    base = f"/api/v1/lectures/{lecture_id}/notes"
    created = await client.post(
        base, headers=bearer(learner), json={"at_seconds": 42, "body": "  mnemonic  "}
    )
    assert created.status_code == 201
    note = created.json()
    assert (note["at_seconds"], note["body"]) == (42, "mnemonic")
    edited = await client.patch(
        f"{base}/{note['id']}", headers=bearer(learner), json={"body": "better"}
    )
    assert edited.json()["body"] == "better"
    assert [n["id"] for n in (await client.get(base, headers=bearer(learner))).json()] == [
        note["id"]
    ]
    # Staff can watch anything but still can't read or touch someone else's notes.
    assert (await client.get(base, headers=bearer(staff))).json() == []
    assert (
        await client.patch(f"{base}/{note['id']}", headers=bearer(staff), json={"body": "x"})
    ).status_code == 404
    assert (await client.delete(f"{base}/{note['id']}", headers=bearer(staff))).status_code == 404
    assert (await client.delete(f"{base}/{note['id']}", headers=bearer(learner))).status_code == 204
    assert (await client.get(base, headers=bearer(learner))).json() == []


async def test_notes_on_a_paid_lecture_need_the_entitlement(
    client: AsyncClient, student: dict[str, Any], course: dict[str, Any]
) -> None:
    response = await client.post(
        f"/api/v1/lectures/{course['lectures'][0]}/notes",
        headers=bearer(student),
        json={"body": "hi"},
    )
    assert response.status_code == 403


# ── resources and related ────────────────────────────────────────────────────────────────────


async def test_resources_download_through_a_signed_url_and_links_are_listed_plainly(
    client: AsyncClient, staff: dict[str, Any], learner: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    pdf = b"%PDF-1.4 fake notes"
    uploaded = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/resources?kind=pdf&title=Notes&filename=notes%20v1.pdf",
        content=pdf,
        headers={**bearer(staff), "Content-Type": "application/pdf"},
    )
    assert uploaded.status_code == 201, uploaded.text
    link = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/resources/link",
        headers=bearer(staff),
        json={"title": "Reference", "url": "https://example.com/ref"},
    )
    assert link.status_code == 201
    lecture = (await client.get(f"/api/v1/lectures/{lecture_id}", headers=bearer(learner))).json()
    by_kind = {r["kind"]: r for r in lecture["resources"]}
    assert by_kind["link"]["url"] == "https://example.com/ref"
    assert by_kind["pdf"]["url"] is None
    assert "storage_key" not in _keys(lecture)

    download = await client.get(
        f"/api/v1/lectures/{lecture_id}/resources/{by_kind['pdf']['id']}/download",
        headers=bearer(learner),
    )
    assert download.status_code == 200
    assert download.json()["expires_in"] == 300
    assert (await client.get(download.json()["url"])).content == pdf
    on_link = await client.get(
        f"/api/v1/lectures/{lecture_id}/resources/{by_kind['link']['id']}/download",
        headers=bearer(learner),
    )
    assert on_link.status_code == 404


async def test_a_resource_download_needs_access(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    uploaded = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/resources?kind=notes&title=N&filename=n.txt",
        content=b"notes",
        headers={**bearer(staff), "Content-Type": "text/plain"},
    )
    resource_id = uploaded.json()["resources"][0]["id"]
    denied = await client.get(
        f"/api/v1/lectures/{lecture_id}/resources/{resource_id}/download", headers=bearer(student)
    )
    assert denied.status_code == 403


async def test_related_links_a_lecture_to_its_topics_pyqs_and_tests(
    client: AsyncClient,
    staff: dict[str, Any],
    learner: dict[str, Any],
    course: dict[str, Any],
    session_factory: Sessions,
) -> None:
    await import_paper(client, staff, session_factory, count=6)
    async with session_factory() as session:
        topic_id = str(await session.scalar(select(Topic.id).where(Topic.name.ilike("%mauryan%"))))
    lecture_id = course["lectures"][0]
    tagged = await client.put(
        f"/api/v1/admin/lectures/{lecture_id}/topics",
        headers=bearer(staff),
        json={"topics": [{"topic_id": topic_id}]},
    )
    assert tagged.status_code == 200, tagged.text
    related = await client.get(f"/api/v1/lectures/{lecture_id}/related", headers=bearer(learner))
    assert related.status_code == 200
    body = related.json()
    assert [(t["topic_id"], t["pyq_count"]) for t in body["topics"]] == [(topic_id, 3)]
    assert body["practice_path"] == "/api/v1/exams/ssc-cgl/pyq/practice"


# ── admin: structure, ordering, validation ───────────────────────────────────────────────────


async def test_lectures_can_be_reordered_and_a_partial_order_is_refused(
    client: AsyncClient, staff: dict[str, Any], course: dict[str, Any]
) -> None:
    first, second = course["lectures"]
    chapter_id = course["chapter_id"]
    url = f"/api/v1/admin/chapters/{chapter_id}/lectures/order"
    swapped = await client.put(url, headers=bearer(staff), json={"ordered_ids": [second, first]})
    assert swapped.status_code == 200, swapped.text
    order = [lec["id"] for lec in swapped.json()["sections"][0]["chapters"][0]["lectures"]]
    assert order == [second, first]
    partial = await client.put(url, headers=bearer(staff), json={"ordered_ids": [first]})
    assert partial.status_code == 400
    assert partial.json()["error"]["code"] == "reorder_mismatch"
    duplicate = await client.put(url, headers=bearer(staff), json={"ordered_ids": [first, first]})
    assert duplicate.status_code == 400


async def test_publishing_needs_a_video_and_at_least_one_published_lecture(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    built = await build_course(client, staff, publish=False, lectures=1)
    lecture_id = built["lectures"][0]
    course_id = built["course"]["id"]
    early = await client.patch(
        f"/api/v1/admin/courses/{course_id}", headers=bearer(staff), json={"status": "published"}
    )
    assert early.status_code == 409
    assert early.json()["error"]["code"] == "course_has_no_lectures"
    chapter = built["chapter_id"]
    bare = await client.post(
        f"/api/v1/admin/chapters/{chapter}/lectures",
        headers=bearer(staff),
        json={"title": "No video"},
    )
    no_video = await client.patch(
        f"/api/v1/admin/lectures/{bare.json()['id']}",
        headers=bearer(staff),
        json={"status": "published"},
    )
    assert no_video.status_code == 409
    assert no_video.json()["error"]["code"] == "lecture_needs_video"
    ok = await client.patch(
        f"/api/v1/admin/lectures/{lecture_id}", headers=bearer(staff), json={"status": "published"}
    )
    assert ok.status_code == 200


async def test_non_empty_containers_cannot_be_deleted_and_duplicate_slugs_conflict(
    client: AsyncClient, staff: dict[str, Any], course: dict[str, Any]
) -> None:
    chapter = await client.delete(
        f"/api/v1/admin/chapters/{course['chapter_id']}", headers=bearer(staff)
    )
    assert chapter.status_code == 409
    assert chapter.json()["error"]["code"] == "chapter_not_empty"
    section_id = course["course"]["sections"][0]["id"]
    section = await client.delete(f"/api/v1/admin/sections/{section_id}", headers=bearer(staff))
    assert section.status_code == 409
    duplicate = await client.post(
        "/api/v1/admin/courses",
        headers=bearer(staff),
        json={"exam_slug": "ssc-cgl", "slug": "cgl-maths", "title": "Again"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "course_slug_taken"


async def test_tagging_a_lecture_with_an_unknown_topic_is_a_400(
    client: AsyncClient, staff: dict[str, Any], course: dict[str, Any]
) -> None:
    response = await client.put(
        f"/api/v1/admin/lectures/{course['lectures'][0]}/topics",
        headers=bearer(staff),
        json={"topics": [{"topic_id": "0198d4a0-0000-7000-8000-000000000000"}]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_topic"


async def test_upload_validation(
    client: AsyncClient, staff: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    wrong_type = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/video?duration_seconds=10",
        content=b"x",
        headers={**bearer(staff), "Content-Type": "video/x-msvideo"},
    )
    assert wrong_type.status_code == 400
    empty = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/video?duration_seconds=10",
        content=b"",
        headers={**bearer(staff), "Content-Type": "video/mp4"},
    )
    assert empty.status_code == 400
    missing = await client.post(
        "/api/v1/admin/lectures/0198d4a0-0000-7000-8000-000000000000/video?duration_seconds=10",
        content=b"abc",
        headers={**bearer(staff), "Content-Type": "video/mp4"},
    )
    assert missing.status_code == 404


async def test_admin_endpoints_reject_students(
    client: AsyncClient, student: dict[str, Any], course: dict[str, Any]
) -> None:
    lecture_id = course["lectures"][0]
    for method, path in (
        ("POST", "/api/v1/admin/courses"),
        ("GET", "/api/v1/admin/courses"),
        ("PATCH", f"/api/v1/admin/lectures/{lecture_id}"),
        ("POST", f"/api/v1/admin/lectures/{lecture_id}/video"),
        ("PUT", f"/api/v1/admin/lectures/{lecture_id}/topics"),
    ):
        response = await client.request(method, path, headers=bearer(student), json={})
        assert response.status_code == 403, (method, path)


async def test_a_different_student_sees_their_own_progress_only(
    client: AsyncClient,
    staff: dict[str, Any],
    learner: dict[str, Any],
    course: dict[str, Any],
    mailbox: Any,
) -> None:
    await client.put(
        f"/api/v1/lectures/{course['lectures'][0]}/progress",
        headers=bearer(learner),
        json=_beat(600, 600, 1),
    )
    other = await register_and_activate(client, mailbox, unique_email("other"))
    await give_course_access(client, staff, other)
    progress = await client.get(
        f"/api/v1/courses/{course['course']['id']}/progress", headers=bearer(other)
    )
    assert progress.json()["completed_lectures"] == 0
    assert progress.json()["lectures"] == []


async def test_a_lecture_can_be_deleted_only_when_it_is_not_published_and_no_student_touched_it(
    app: Any,
    client: AsyncClient,
    staff: dict[str, Any],
    learner: dict[str, Any],
    course: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.modules.courses.models import VideoAsset

    first, second = course["lectures"]
    h = bearer(staff)

    # Published: refused with the way out.
    refused = await client.delete(f"/api/v1/admin/lectures/{second}", headers=h)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "lecture_published")

    # A student's progress, note or bookmark keeps it (archive instead).
    await client.put(
        f"/api/v1/lectures/{first}/progress",
        headers=bearer(learner),
        json={"position_seconds": 10, "watched_seconds": 10, "client_seq": 1},
    )
    await client.patch(f"/api/v1/admin/lectures/{first}", headers=h, json={"status": "draft"})
    kept = await client.delete(f"/api/v1/admin/lectures/{first}", headers=h)
    assert (kept.status_code, kept.json()["error"]["code"]) == (409, "lecture_has_student_data")
    assert kept.json()["error"]["details"]["progress"] == 1

    # Draft with nothing from students: gone, with its video row and file, and the outline says so.
    async with session_factory() as session:
        key = await session.scalar(
            select(VideoAsset.storage_key)
            .join(Lecture, Lecture.video_asset_id == VideoAsset.id)
            .where(Lecture.id == uuid.UUID(second))
        )
    assert key and app.state.storage.path_for(key).is_file()
    await client.patch(f"/api/v1/admin/lectures/{second}", headers=h, json={"status": "draft"})
    deleted = await client.delete(f"/api/v1/admin/lectures/{second}", headers=h)
    assert deleted.status_code == 200, deleted.text
    remaining = [
        lecture["id"]
        for section in deleted.json()["sections"]
        for chapter in section["chapters"]
        for lecture in chapter["lectures"]
    ]
    assert remaining == [first]
    async with session_factory() as session:
        assert await session.get(Lecture, uuid.UUID(second)) is None
        assert await session.scalar(select(VideoAsset.id).where(VideoAsset.storage_key == key)) is None
    with pytest.raises(ObjectNotFoundError):  # the file is gone
        app.state.storage.path_for(key)
    assert (await client.delete(f"/api/v1/admin/lectures/{second}", headers=h)).status_code == 404
    assert (await client.delete(f"/api/v1/admin/lectures/{first}", headers=bearer(learner))).status_code == 403
