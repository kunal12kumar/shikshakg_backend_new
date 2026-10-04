"""Catalog: seed, public reads (cached), staff writes (audited), and DB-enforced invariants."""

import asyncio
import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.catalog.models import ExamBlueprint, Topic
from app.modules.catalog.seed import SeedReport, seed_catalog
from app.platform.audit import AdminAuditLog
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


async def _topic_id(session_factory: Sessions, slug: str) -> uuid.UUID:
    async with session_factory() as session:
        topic_id = await session.scalar(select(Topic.id).where(Topic.slug == slug))
    assert topic_id is not None
    return topic_id


async def test_seed_is_idempotent(session_factory: Sessions) -> None:
    assert await seed_catalog(session_factory) == SeedReport()  # second run inserts nothing


async def test_categories_list_their_exams(client: AsyncClient) -> None:
    response = await client.get("/api/v1/exam-categories")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "public, max-age=60"
    ssc = next(c for c in response.json() if c["slug"] == "ssc")
    assert [e["slug"] for e in ssc["exams"]] == [
        "ssc-cgl",
        "ssc-chsl",
        "ssc-gd",
        "ssc-mts",
        "ssc-cpo",
    ]


async def test_exam_detail_and_filters(client: AsyncClient) -> None:
    exam = (await client.get("/api/v1/exams/ssc-cgl")).json()
    assert exam["category"] == {"slug": "ssc", "name": "SSC"}
    assert [s["slug"] for s in exam["stages"]] == ["tier-1", "tier-2"]
    banking = (await client.get("/api/v1/exams", params={"category": "banking"})).json()
    assert {e["slug"] for e in banking} == {"ibps-po", "ibps-clerk", "sbi-po", "rbi-grade-b"}
    missing = await client.get("/api/v1/exams/not-an-exam")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "exam_not_found"


async def test_syllabus_tree(client: AsyncClient) -> None:
    syllabus = (
        await client.get("/api/v1/exams/ssc-cgl/syllabus", params={"stage": "tier-1"})
    ).json()
    history = next(s for s in syllabus["subjects"] if s["slug"] == "history")
    mauryan = next(t for t in history["topics"] if t["slug"] == "mauryan-empire")
    assert {s["slug"] for s in mauryan["subtopics"]} == {
        "mauryan-administration",
        "mauryan-capital",
        "ashoka-and-dhamma",
    }
    ambiguous = await client.get("/api/v1/exams/ssc-cgl/syllabus")
    assert ambiguous.status_code == 400
    assert ambiguous.json()["error"]["details"] == {"stages": ["tier-1", "tier-2"]}


async def test_exam_pattern(client: AsyncClient) -> None:
    pattern = (await client.get("/api/v1/exams/ssc-cgl/pattern", params={"stage": "tier-1"})).json()
    assert (
        pattern["total_questions"],
        Decimal(pattern["total_marks"]),
        pattern["duration_seconds"],
    ) == (
        100,
        Decimal("200"),
        3600,
    )
    assert [s["question_count"] for s in pattern["sections"]] == [25, 25, 25, 25]
    assert {Decimal(s["negative_marks"]) for s in pattern["sections"]} == {Decimal("0.5")}
    none_yet = await client.get("/api/v1/exams/ssc-cgl/pattern", params={"stage": "tier-2"})
    assert none_yet.status_code == 404


async def test_admin_routes_require_staff(client: AsyncClient, student: dict[str, Any]) -> None:
    payload = {"slug": "new-cat", "name": "New"}
    assert (await client.post("/api/v1/admin/exam-categories", json=payload)).status_code == 401
    forbidden = await client.post(
        "/api/v1/admin/exam-categories", json=payload, headers=bearer(student)
    )
    assert forbidden.status_code == 403


async def test_staff_changes_show_up_immediately_despite_caching(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    before = (await client.get("/api/v1/exams", params={"category": "ssc"})).json()  # now cached
    created = await client.post(
        "/api/v1/admin/exams",
        headers=bearer(staff),
        json={
            "category_slug": "ssc",
            "slug": "ssc-je",
            "name": "SSC Junior Engineer",
            "short_name": "SSC JE",
        },
    )
    assert created.status_code == 201
    after = (await client.get("/api/v1/exams", params={"category": "ssc"})).json()
    assert "ssc-je" not in {e["slug"] for e in before}
    assert "ssc-je" in {e["slug"] for e in after}

    await client.patch(
        "/api/v1/admin/exams/ssc-je", headers=bearer(staff), json={"is_active": False}
    )
    assert (await client.get("/api/v1/exams/ssc-je")).status_code == 404  # deactivated, not deleted

    async with session_factory() as session:
        audit = (
            await session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at))
        ).all()
    assert [a.action for a in audit][-2:] == ["catalog.exam_created", "catalog.exam_updated"]
    assert str(audit[-1].actor_user_id) == staff["user"]["id"]
    assert audit[-1].before == {"is_active": True}
    assert audit[-1].after == {"is_active": False}
    assert audit[-1].request_id  # ties the change to the request's logs


async def test_duplicate_and_malformed_slugs(client: AsyncClient, staff: dict[str, Any]) -> None:
    duplicate = await client.post(
        "/api/v1/admin/exams",
        headers=bearer(staff),
        json={"category_slug": "ssc", "slug": "ssc-cgl", "name": "Dup"},
    )
    assert duplicate.status_code == 409
    malformed = await client.post(
        "/api/v1/admin/exam-categories",
        headers=bearer(staff),
        json={"slug": "Bad Slug!", "name": "x"},
    )
    assert malformed.status_code == 422


async def test_syllabus_replacement_derives_subjects_server_side(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    percentage = await _topic_id(session_factory, "percentage")
    geometry = await _topic_id(session_factory, "geometry")
    url = "/api/v1/admin/exams/ssc-chsl/stages/tier-1/syllabus"
    bad_sum = await client.put(
        url,
        headers=bearer(staff),
        json={
            "topics": [
                {"topic_id": str(percentage), "weightage": "30"},
                {"topic_id": str(geometry), "weightage": "30"},
            ]
        },
    )
    assert bad_sum.status_code == 422
    unknown = await client.put(
        url, headers=bearer(staff), json={"topics": [{"topic_id": str(uuid.uuid4())}]}
    )
    assert unknown.status_code == 400
    ok = await client.put(
        url,
        headers=bearer(staff),
        json={
            "topics": [
                {"topic_id": str(percentage), "weightage": "60"},
                {"topic_id": str(geometry), "weightage": "40"},
            ]
        },
    )
    assert ok.json() == {"topics": 2}
    syllabus = (
        await client.get("/api/v1/exams/ssc-chsl/syllabus", params={"stage": "tier-1"})
    ).json()
    [quant] = syllabus["subjects"]
    assert quant["slug"] == "quantitative-aptitude"
    assert [(t["slug"], t["weightage"]) for t in quant["topics"]] == [
        ("percentage", "60.00"),
        ("geometry", "40.00"),
    ]


async def test_database_rejects_a_topic_mapped_under_the_wrong_subject(
    session_factory: Sessions,
) -> None:
    percentage = await _topic_id(session_factory, "percentage")

    async def map_under_history() -> None:
        # Bypasses the service on purpose: the database itself must refuse the mismatch.
        async with session_factory() as session, session.begin():
            wrong_subject = await session.scalar(
                text("SELECT id FROM subjects WHERE slug = 'history'")
            )
            stage = await session.scalar(
                text("SELECT id FROM exam_stages WHERE slug = 'tier-2' LIMIT 1")
            )
            await session.execute(
                text(
                    "INSERT INTO exam_syllabus_topics (exam_stage_id, topic_id, subject_id) "
                    "VALUES (:stage, :topic, :subject)"
                ),
                {"stage": stage, "topic": percentage, "subject": wrong_subject},
            )

    with pytest.raises(IntegrityError, match="fk_exam_syllabus_topics_topic_subject_topics"):
        await map_under_history()


BLUEPRINT = {
    "name": "SSC CGL Tier 1 (2027 pattern)",
    "duration_seconds": 3600,
    "default_correct_marks": "2",
    "default_negative_marks": "0.5",
    "sections": [
        {
            "name": "Reasoning",
            "subject_slug": "reasoning",
            "question_count": 30,
            "marks_per_question": "2",
            "negative_marks": "0.5",
            "difficulty_mix": {"easy": 40, "medium": 40, "hard": 20},
        },
        {
            "name": "Quant",
            "subject_slug": "quantitative-aptitude",
            "question_count": 20,
            "marks_per_question": "2",
            "negative_marks": "0.5",
        },
    ],
}
BLUEPRINTS = "/api/v1/admin/exams/ssc-cgl/stages/tier-1/blueprints"


async def test_blueprint_versions_and_single_active_version(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    created = await client.post(BLUEPRINTS, headers=bearer(staff), json=BLUEPRINT)
    assert created.status_code == 201, created.text
    assert (created.json()["version"], created.json()["is_active"]) == (2, False)
    assert (created.json()["total_questions"], Decimal(created.json()["total_marks"])) == (
        50,
        Decimal("100"),
    )

    # Activate versions 1 and 2 at the same time: exactly one must end up active.
    results = await asyncio.gather(
        client.post(f"{BLUEPRINTS}/1/activate", headers=bearer(staff)),
        client.post(f"{BLUEPRINTS}/2/activate", headers=bearer(staff)),
    )
    assert all(r.status_code == 200 for r in results)
    async with session_factory() as session:
        active = await session.scalar(
            select(func.count()).select_from(ExamBlueprint).where(ExamBlueprint.is_active)
        )
    assert active == 1

    await client.post(f"{BLUEPRINTS}/2/activate", headers=bearer(staff))
    pattern = (await client.get("/api/v1/exams/ssc-cgl/pattern", params={"stage": "tier-1"})).json()
    assert (pattern["version"], pattern["total_questions"]) == (2, 50)


async def test_blueprint_validation(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    bad_mix = {
        **BLUEPRINT,
        "sections": [{**BLUEPRINT["sections"][0], "difficulty_mix": {"easy": 90}}],
    }
    assert (await client.post(BLUEPRINTS, headers=bearer(staff), json=bad_mix)).status_code == 422
    outside = {
        **BLUEPRINT,
        "sections": [{**BLUEPRINT["sections"][0], "topic_weights": {str(uuid.uuid4()): "100"}}],
    }
    response = await client.post(BLUEPRINTS, headers=bearer(staff), json=outside)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "topics_outside_syllabus"


async def test_staff_reads_of_the_catalog_are_never_cached(
    client: AsyncClient,
    seeded: None,
    staff: dict[str, Any],
    editor: dict[str, Any],
    student: dict[str, Any],
) -> None:
    """Students and visitors may reuse the catalog for a minute; staff must see their own edit at once."""
    # The role is written into a token when it is issued; the fixtures grant it afterwards, so
    # refresh to get tokens that carry it, as a real sign-in does.
    async def with_role(tokens: dict[str, Any]) -> dict[str, Any]:
        refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert refreshed.status_code == 200, refreshed.text
        return refreshed.json()

    staff, editor = await with_role(staff), await with_role(editor)
    paths = ["/api/v1/exam-categories", "/api/v1/exams", "/api/v1/exams/ssc-cgl", "/api/v1/exams/ssc-cgl/syllabus?stage=tier-1"]
    for path in paths:
        anon = await client.get(path)
        assert anon.status_code == 200, path
        assert anon.headers["Cache-Control"] == "public, max-age=60", path
        assert (await client.get(path, headers=bearer(student))).headers["Cache-Control"] == "public, max-age=60", path
        assert (await client.get(path, headers={"Authorization": "Bearer not-a-token"})).headers["Cache-Control"] == "public, max-age=60", path
        for who in (staff, editor):
            staffed = await client.get(path, headers=bearer(who))
            assert staffed.status_code == 200, path
            assert staffed.headers["Cache-Control"] == "private, no-store", path
            assert staffed.json() == anon.json(), path


async def test_staff_can_list_inactive_categories_and_exams_and_restore_one(
    client: AsyncClient, seeded: None, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    """The public lists hide inactive records, so staff get their own lists to see and restore them."""
    h = bearer(staff)
    hidden = await client.patch("/api/v1/admin/exams/ssc-cgl", headers=h, json={"is_active": False})
    assert hidden.status_code == 200, hidden.text
    try:
        public = (await client.get("/api/v1/exams")).json()
        assert "ssc-cgl" not in {e["slug"] for e in public}
        assert (await client.get("/api/v1/exams/ssc-cgl")).status_code == 404

        categories = (await client.get("/api/v1/admin/exam-categories", headers=h)).json()
        ssc = next(c for c in categories if c["slug"] == "ssc")
        cgl = next(e for e in ssc["exams"] if e["slug"] == "ssc-cgl")
        assert cgl["is_active"] is False and isinstance(cgl["display_order"], int)
        assert ssc["is_active"] is True

        flat = (await client.get("/api/v1/admin/exams", headers=h, params={"category": "ssc"})).json()
        assert "ssc-cgl" in {e["slug"] for e in flat} and all(e["category_slug"] == "ssc" for e in flat)

        detail = await client.get("/api/v1/admin/exams/ssc-cgl", headers=h)
        assert detail.status_code == 200
        assert detail.json()["is_active"] is False and detail.json()["stages"]
        assert (await client.get("/api/v1/admin/exams/no-such", headers=h)).status_code == 404

        # Editors (staff) may read them; students may not.
        assert (await client.get("/api/v1/admin/exams", headers=bearer(editor))).status_code == 200
        assert (await client.get("/api/v1/admin/exams", headers=bearer(student))).status_code == 403
        assert (await client.get("/api/v1/admin/exams")).status_code == 401
    finally:
        restored = await client.patch("/api/v1/admin/exams/ssc-cgl", headers=h, json={"is_active": True})
        assert restored.status_code == 200
    assert "ssc-cgl" in {e["slug"] for e in (await client.get("/api/v1/exams")).json()}


async def test_a_blueprint_version_can_be_read_back_with_its_sections(
    client: AsyncClient, staff: dict[str, Any]
) -> None:
    """Creating a version returns it in full, and any version can be read again later."""
    body = {
        **BLUEPRINT,
        "sections": [
            {
                **BLUEPRINT["sections"][0],
                "subject_slug": None,
                "duration_seconds": 1200,
                "difficulty_mix": {"easy": 50, "medium": 30, "hard": 20},
            },
            {**BLUEPRINT["sections"][0], "name": "Second", "subject_slug": None},
        ],
    }
    created = await client.post(BLUEPRINTS, headers=bearer(staff), json=body)
    assert created.status_code == 201, created.text
    made = created.json()
    assert [s["position"] for s in made["sections"]] == [1, 2]

    read = await client.get(f"{BLUEPRINTS}/{made['version']}", headers=bearer(staff))
    assert read.status_code == 200
    assert read.json() == made
    first = read.json()["sections"][0]
    assert first["name"] == body["sections"][0]["name"]
    assert first["duration_seconds"] == 1200
    assert first["difficulty_mix"] == {"easy": 50, "medium": 30, "hard": 20}
    assert first["subject_slug"] is None
    assert Decimal(read.json()["default_correct_marks"]) == Decimal(str(body["default_correct_marks"]))

    # The list stays a short summary.
    listed = (await client.get(BLUEPRINTS, headers=bearer(staff))).json()
    assert all("sections" not in v for v in listed)

    missing = await client.get(f"{BLUEPRINTS}/99", headers=bearer(staff))
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "blueprint_not_found")


async def test_the_taxonomy_read_carries_descriptions_and_hindi_names(
    client: AsyncClient, seeded: None, staff: dict[str, Any]
) -> None:
    h = bearer(staff)
    subject = await client.post("/api/v1/admin/subjects", headers=h, json={"slug": "e15-subject", "name": "Subject", "localized_names": {"hi": "विषय"}})
    assert subject.status_code == 201, subject.text
    topic = await client.post("/api/v1/admin/subjects/e15-subject/topics", headers=h, json={"slug": "e15-topic", "name": "Topic", "description": "What it covers", "localized_names": {"hi": "टॉपिक"}})
    assert topic.status_code == 201, topic.text
    sub = await client.post(f"/api/v1/admin/topics/{topic.json()['id']}/subtopics", headers=h, json={"slug": "e15-sub", "name": "Sub", "localized_names": {"hi": "उप"}})
    assert sub.status_code == 201, sub.text

    tree = (await client.get("/api/v1/admin/subjects", headers=h)).json()
    s = next(x for x in tree if x["slug"] == "e15-subject")
    t = s["topics"][0]
    assert (s["localized_names"], t["description"], t["localized_names"]) == ({"hi": "विषय"}, "What it covers", {"hi": "टॉपिक"})
    assert t["subtopics"][0]["localized_names"] == {"hi": "उप"}

    # A rename leaves the Hindi name and the description alone.
    renamed = await client.patch(f"/api/v1/admin/topics/{t['id']}", headers=h, json={"name": "Topic renamed"})
    assert renamed.status_code == 200
    again = next(x for x in (await client.get("/api/v1/admin/subjects", headers=h)).json() if x["slug"] == "e15-subject")["topics"][0]
    assert (again["name"], again["description"], again["localized_names"]) == ("Topic renamed", "What it covers", {"hi": "टॉपिक"})


async def test_a_description_is_refused_where_none_is_stored(
    client: AsyncClient, seeded: None, staff: dict[str, Any]
) -> None:
    """Subjects and subtopics have no description column, so asking for one is an error, not a silent drop."""
    h = bearer(staff)
    refused = await client.post("/api/v1/admin/subjects", headers=h, json={"slug": "e15-other", "name": "Other", "description": "lost"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "unsupported_field")
    ok = await client.post("/api/v1/admin/subjects", headers=h, json={"slug": "e15-other", "name": "Other"})
    assert ok.status_code == 201
    topic = await client.post("/api/v1/admin/subjects/e15-other/topics", headers=h, json={"slug": "t", "name": "T"})
    refused_sub = await client.post(f"/api/v1/admin/topics/{topic.json()['id']}/subtopics", headers=h, json={"slug": "s", "name": "S", "description": "lost"})
    assert (refused_sub.status_code, refused_sub.json()["error"]["code"]) == (400, "unsupported_field")


async def test_the_syllabus_read_restores_the_order_staff_saved_across_subjects(
    client: AsyncClient, seeded: None, staff: dict[str, Any]
) -> None:
    """Topics come grouped by subject, so each carries its position; sorting by it gives back the saved order."""
    h = bearer(staff)
    tree = (await client.get("/api/v1/admin/subjects", headers=h)).json()
    with_topics = [s for s in tree if len(s["topics"]) >= 2]
    first, second = with_topics[0], with_topics[1]
    order = [first["topics"][0], second["topics"][0], first["topics"][1]]  # interleaved on purpose
    url = "/api/v1/admin/exams/ssc-chsl/stages/tier-1/syllabus"
    saved = await client.put(
        url,
        headers=h,
        json={"topics": [{"topic_id": t["id"], **({"display_name": "Shown as this"} if i == 1 else {})} for i, t in enumerate(order)]},
    )
    assert saved.status_code == 200, saved.text
    syllabus = (await client.get("/api/v1/exams/ssc-chsl/syllabus", params={"stage": "tier-1"})).json()
    flat = [t for s in syllabus["subjects"] for t in s["topics"]]
    assert [t["id"] for t in sorted(flat, key=lambda t: t["position"])] == [t["id"] for t in order]
    middle = next(t for t in flat if t["id"] == order[1]["id"])
    assert (middle["name"], middle["display_name"]) == ("Shown as this", "Shown as this")
    plain = next(t for t in flat if t["id"] == order[0]["id"])
    assert (plain["name"], plain["display_name"]) == (order[0]["name"], None)
