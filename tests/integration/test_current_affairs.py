"""Current affairs (Phase 19, ADR 001): the review workflow and who may do each step, what staff may
write, that a student only ever sees published items of their own exam in their language, and that
the feed pages and filters behave."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.examevents.service import today_ist
from app.platform.audit import AdminAuditLog
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")

ADMIN = "/api/v1/admin/current-affairs"
FEED = "/api/v1/current-affairs"


def day(offset: int = 0) -> str:
    return (today_ist() + timedelta(days=offset)).isoformat()


def body(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "exam_slugs": ["ssc-cgl"],
        "importance": 2,
        "source_name": "PIB",
        "source_url": "https://pib.gov.in/release/1",
        "published_on": day(),
        "translations": [{"language": "en", "headline": "A headline", "summary": "A short summary of what happened."}],
    }
    data.update(overrides)
    return data


async def make(client: AsyncClient, who: dict[str, Any], **kw: Any) -> dict[str, Any]:
    response = await client.post(ADMIN, headers=bearer(who), json=body(**kw))
    assert response.status_code == 201, response.text
    made: dict[str, Any] = response.json()
    return made


async def move(client: AsyncClient, who: dict[str, Any], item_id: str, status: str, note: str | None = None) -> Any:
    return await client.post(f"{ADMIN}/{item_id}/status", headers=bearer(who), json={"status": status, "note": note})


async def publish(client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], item_id: str) -> None:
    assert (await move(client, editor, item_id, "in_review")).status_code == 200
    assert (await move(client, staff, item_id, "published")).status_code == 200


async def feed(client: AsyncClient, who: dict[str, Any], exam: str = "ssc-cgl", **params: Any) -> dict[str, Any]:
    response = await client.get(FEED, headers=bearer(who), params={"exam_slug": exam, **params})
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


async def syllabus_topic(client: AsyncClient, exam: str = "ssc-cgl", stage: str = "tier-1") -> dict[str, Any]:
    syllabus = (await client.get(f"/api/v1/exams/{exam}/syllabus", params={"stage": stage})).json()
    topic: dict[str, Any] = syllabus["subjects"][0]["topics"][0]
    return topic


def code_of(response: Any) -> str:
    return str(response.json()["error"]["code"])


# ── the workflow ────────────────────────────────────────────────────────────────────────────────


async def test_an_item_goes_from_draft_through_review_to_published_and_can_be_retired(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    topic = await syllabus_topic(client)
    item = await make(client, editor, topic_id=topic["id"], importance=3, translations=[
        {"language": "en", "headline": "Cabinet approves scheme", "summary": "The cabinet approved a new scheme for rural roads."},
        {"language": "hi", "headline": "मंत्रिमंडल ने योजना को मंज़ूरी दी", "summary": "मंत्रिमंडल ने ग्रामीण सड़कों की नई योजना को मंज़ूरी दी।"},
    ])
    assert (item["status"], item["importance"], item["exam_slugs"]) == ("draft", 3, ["ssc-cgl"])
    assert item["created_by"] == editor["user"]["email"] and item["topic"]["id"] == topic["id"]
    assert [t["language"] for t in item["translations"]] == ["en", "hi"]
    assert (await feed(client, student))["items"] == []  # a draft is invisible to students

    assert (await move(client, editor, item["id"], "in_review", "ready")).json()["status"] == "in_review"
    assert (await feed(client, student))["items"] == []
    denied = await move(client, editor, item["id"], "published")
    assert (denied.status_code, code_of(denied)) == (403, "permission_denied")  # editors write, administrators publish
    live = await move(client, staff, item["id"], "published", "checked the source")
    assert live.status_code == 200 and live.json()["status"] == "published" and live.json()["published_at"]

    [shown] = (await feed(client, student))["items"]
    assert shown["id"] == item["id"] and shown["headline"] == "Cabinet approves scheme" and shown["language"] == "en"
    assert (shown["importance"], shown["source_name"], shown["source_url"], shown["published_on"]) == (3, "PIB", "https://pib.gov.in/release/1", day())
    assert shown["topic"] == {"id": topic["id"], "name": topic["name"]}

    assert (await move(client, editor, item["id"], "retired")).status_code == 403
    assert (await move(client, staff, item["id"], "retired")).json()["status"] == "retired"
    assert (await feed(client, student))["items"] == []  # gone from the feed at once
    assert (await move(client, editor, item["id"], "draft")).json()["status"] == "draft"  # and can be reworked


async def test_the_only_moves_are_the_ones_the_workflow_allows(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any]
) -> None:
    item = await make(client, editor)
    for wrong in ("published", "retired", "draft"):  # from draft, only review
        refused = await move(client, staff, item["id"], wrong)
        assert (refused.status_code, code_of(refused)) == (409, "invalid_transition"), wrong
    await move(client, editor, item["id"], "in_review")
    back = await move(client, editor, item["id"], "draft")
    assert back.status_code == 200  # review can go back to draft
    await move(client, editor, item["id"], "in_review")
    await move(client, staff, item["id"], "published")
    for wrong in ("draft", "in_review", "published"):
        assert code_of(await move(client, staff, item["id"], wrong)) == "invalid_transition", wrong
    assert (await client.post(f"{ADMIN}/{item['id']}/status", headers=bearer(staff), json={"status": "nonsense"})).status_code == 422
    assert (await move(client, staff, str(uuid.uuid4()), "in_review")).status_code == 404


async def test_a_draft_or_an_item_in_review_can_be_changed_and_a_live_one_cannot(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any]
) -> None:
    item = await make(client, editor)
    changed = await client.patch(f"{ADMIN}/{item['id']}", headers=bearer(editor), json=body(
        exam_slugs=["ssc-cgl", "bpsc"], importance=1,
        translations=[{"language": "en", "headline": "Corrected headline", "summary": "Corrected summary."}]))
    assert changed.status_code == 200, changed.text
    assert (changed.json()["importance"], changed.json()["exam_slugs"]) == (1, ["bpsc", "ssc-cgl"])
    assert changed.json()["translations"][0]["headline"] == "Corrected headline"
    await move(client, editor, item["id"], "in_review")
    assert (await client.patch(f"{ADMIN}/{item['id']}", headers=bearer(editor), json=body())).status_code == 200
    await move(client, staff, item["id"], "published")
    locked = await client.patch(f"{ADMIN}/{item['id']}", headers=bearer(staff), json=body())
    assert (locked.status_code, code_of(locked)) == (409, "item_locked")
    assert (await client.patch(f"{ADMIN}/{uuid.uuid4()}", headers=bearer(staff), json=body())).status_code == 404
    again = (await client.get(f"{ADMIN}/{item['id']}", headers=bearer(editor))).json()
    assert again["id"] == item["id"] and again["status"] == "published"


# ── what staff may write ────────────────────────────────────────────────────────────────────────


async def test_what_is_wrong_with_an_item_is_named_and_nothing_is_half_saved(
    client: AsyncClient, editor: dict[str, Any]
) -> None:
    h = bearer(editor)
    en = {"language": "en", "headline": "H", "summary": "S"}
    for bad in (
        body(translations=[{"language": "hi", "headline": "H", "summary": "S"}]),  # English is required
        body(translations=[en, {**en, "headline": "again"}]),  # a language twice
        body(translations=[en, {"language": "fr", "headline": "H", "summary": "S"}]),
        body(translations=[]),
        body(translations=[{**en, "headline": ""}]),
        body(translations=[{**en, "headline": "   "}]),
        body(translations=[{**en, "headline": "h" * 201}]),
        body(translations=[{**en, "summary": "s" * 601}]),
        body(importance=0),
        body(importance=4),
        body(source_url="http://pib.gov.in/x"),
        body(source_url="ftp://pib.gov.in/x"),
        body(source_url="https://pib.gov.in/has space"),
        body(source_url="https://"),
        body(source_name="   "),
        body(source_name="n" * 81),
        body(exam_slugs=[]),
        body(exam_slugs=["ssc-cgl", "ssc-cgl"]),
        body(published_on="not-a-date"),
        {**body(), "surprise": 1},
    ):
        assert (await client.post(ADMIN, headers=h, json=bad)).status_code == 422, bad
    future = await client.post(ADMIN, headers=h, json=body(published_on=day(1)))
    assert (future.status_code, code_of(future)) == (400, "published_on_in_future")
    unknown = await client.post(ADMIN, headers=h, json=body(exam_slugs=["ssc-cgl", "no-such-exam"]))
    assert (unknown.status_code, code_of(unknown)) == (404, "exam_not_found")
    missing_topic = await client.post(ADMIN, headers=h, json=body(topic_id=str(uuid.uuid4())))
    assert (missing_topic.status_code, code_of(missing_topic)) == (404, "topic_not_found")
    assert (await client.get(ADMIN, headers=h)).json()["items"] == []


async def test_a_topic_must_be_in_the_syllabus_of_one_of_the_exams_chosen(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any]
) -> None:
    h = bearer(staff)
    subject = await client.post("/api/v1/admin/subjects", headers=h, json={"slug": "ca-test-subject", "name": "CA subject"})
    topic = await client.post("/api/v1/admin/subjects/ca-test-subject/topics", headers=h, json={"slug": "ca-test-topic", "name": "CA topic"})
    assert subject.status_code == 201 and topic.status_code == 201
    stray = await client.post(ADMIN, headers=bearer(editor), json=body(topic_id=topic.json()["id"]))
    assert (stray.status_code, code_of(stray)) == (409, "topic_not_in_exam")
    real = await syllabus_topic(client)
    assert (await client.post(ADMIN, headers=bearer(editor), json=body(topic_id=real["id"]))).status_code == 201
    # A topic of any chosen exam is enough.
    both = await client.post(ADMIN, headers=bearer(editor), json=body(exam_slugs=["bpsc", "ssc-cgl"], topic_id=real["id"]))
    assert both.status_code == 201, both.text


# ── what a student sees ─────────────────────────────────────────────────────────────────────────


async def test_a_student_sees_only_published_items_of_the_exam_asked_for(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    cgl = await make(client, editor, translations=[{"language": "en", "headline": "CGL only", "summary": "x"}])
    bpsc = await make(client, editor, exam_slugs=["bpsc"], translations=[{"language": "en", "headline": "BPSC only", "summary": "x"}])
    both = await make(client, editor, exam_slugs=["ssc-cgl", "bpsc"], translations=[{"language": "en", "headline": "Both", "summary": "x"}])
    draft = await make(client, editor, translations=[{"language": "en", "headline": "Still a draft", "summary": "x"}])
    for item in (cgl, bpsc, both):
        await publish(client, staff, editor, item["id"])
    assert {i["headline"] for i in (await feed(client, student, "ssc-cgl"))["items"]} == {"CGL only", "Both"}
    assert {i["headline"] for i in (await feed(client, student, "bpsc"))["items"]} == {"BPSC only", "Both"}
    assert (await feed(client, student, "ssc-chsl"))["items"] == []
    assert draft["id"] not in {i["id"] for i in (await feed(client, student, "ssc-cgl"))["items"]}
    missing = await client.get(FEED, headers=bearer(student), params={"exam_slug": "no-such-exam"})
    assert (missing.status_code, code_of(missing)) == (404, "exam_not_found")
    assert (await client.get(FEED, headers=bearer(student))).status_code == 422  # the exam is required
    assert (await client.get(FEED, params={"exam_slug": "ssc-cgl"})).status_code == 401


async def test_the_student_reads_their_own_language_where_the_item_has_it(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    both = await make(client, editor, translations=[
        {"language": "en", "headline": "English headline", "summary": "English summary."},
        {"language": "hi", "headline": "हिंदी शीर्षक", "summary": "हिंदी सार।"}])
    english_only = await make(client, editor, published_on=day(-1), translations=[{"language": "en", "headline": "Only English", "summary": "x"}])
    for item in (both, english_only):
        await publish(client, staff, editor, item["id"])
    in_english = {i["id"]: i for i in (await feed(client, student))["items"]}
    assert in_english[both["id"]]["headline"] == "English headline" and in_english[both["id"]]["language"] == "en"

    assert (await client.patch("/api/v1/users/me", headers=bearer(student), json={"preferred_language": "hi"})).status_code == 200
    in_hindi = {i["id"]: i for i in (await feed(client, student))["items"]}
    assert (in_hindi[both["id"]]["headline"], in_hindi[both["id"]]["language"]) == ("हिंदी शीर्षक", "hi")
    assert (in_hindi[english_only["id"]]["headline"], in_hindi[english_only["id"]]["language"]) == ("Only English", "en")  # falls back


async def test_the_feed_filters_by_day_topic_and_exact_importance(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    topic = await syllabus_topic(client)
    spec = [("old", day(-40), 1, None), ("mid", day(-10), 2, topic["id"]), ("new", day(-1), 3, topic["id"]), ("today", day(0), 3, None)]
    for name, published_on, importance, topic_id in spec:
        item = await make(client, editor, published_on=published_on, importance=importance, topic_id=topic_id,
                          translations=[{"language": "en", "headline": name, "summary": "x"}])
        await publish(client, staff, editor, item["id"])
    names = lambda page: [i["headline"] for i in page["items"]]  # noqa: E731
    assert names(await feed(client, student)) == ["today", "new", "mid", "old"]  # newest news first
    assert names(await feed(client, student, **{"from": day(-10)})) == ["today", "new", "mid"]  # from is included
    assert names(await feed(client, student, importance=3)) == ["today", "new"]  # exactly 3
    assert names(await feed(client, student, importance=1)) == ["old"]
    assert names(await feed(client, student, topic_id=topic["id"])) == ["new", "mid"]
    assert names(await feed(client, student, importance=3, topic_id=topic["id"], **{"from": day(-5)})) == ["new"]
    assert (await client.get(FEED, headers=bearer(student), params={"exam_slug": "ssc-cgl", "importance": 4})).status_code == 422


async def test_the_feed_pages_stay_stable_while_new_items_are_published(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    ids = []
    for n in range(5):  # two on the same day, to prove the id breaks the tie
        item = await make(client, editor, published_on=day(-(n // 2)), translations=[{"language": "en", "headline": f"Item {n}", "summary": "x"}])
        await publish(client, staff, editor, item["id"])
        ids.append(item["id"])
    first = await feed(client, student, limit=2)
    assert first["has_more"] and len(first["items"]) == 2
    late = await make(client, editor, published_on=day(0), translations=[{"language": "en", "headline": "Published meanwhile", "summary": "x"}])
    await publish(client, staff, editor, late["id"])  # newest of all, after the first page was read
    seen = [i["id"] for i in first["items"]]
    cursor = first["next_cursor"]
    while cursor:
        page = await feed(client, student, limit=2, cursor=cursor)
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
    assert sorted(seen) == sorted(ids) and len(seen) == len(set(seen))  # none repeated, none skipped
    assert late["id"] not in seen
    bad = await client.get(FEED, headers=bearer(student), params={"exam_slug": "ssc-cgl", "cursor": "junk"})
    assert bad.status_code == 400


async def test_a_page_costs_the_same_number_of_queries_however_many_items_it_holds(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    topic = await syllabus_topic(client)

    async def make_live(n: int) -> None:
        for i in range(n):
            item = await make(client, editor, topic_id=topic["id"], translations=[
                {"language": "en", "headline": f"H{i}", "summary": "x"}, {"language": "hi", "headline": f"श{i}", "summary": "x"}])
            await publish(client, staff, editor, item["id"])

    engine = session_factory.kw["bind"].sync_engine
    counts: list[int] = []

    def count(*_: Any) -> None:
        counts.append(1)

    async def queries_for_a_page() -> int:
        counts.clear()
        event.listen(engine, "before_cursor_execute", count)
        try:
            page = await feed(client, student, limit=20)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert page["items"]
        return len(counts)

    await make_live(2)
    small = await queries_for_a_page()
    await make_live(10)
    large = await queries_for_a_page()
    assert small == large  # no query per item


# ── who may use what, and the record of it ──────────────────────────────────────────────────────


async def test_only_staff_can_use_the_staff_routes_and_everyone_signed_in_can_read_the_feed(
    client: AsyncClient, editor: dict[str, Any], student: dict[str, Any]
) -> None:
    item = await make(client, editor)
    some = uuid.uuid4()
    for method, path, payload in (
        ("GET", ADMIN, None),
        ("POST", ADMIN, body()),
        ("GET", f"{ADMIN}/{item['id']}", None),
        ("PATCH", f"{ADMIN}/{item['id']}", body()),
        ("POST", f"{ADMIN}/{some}/status", {"status": "in_review"}),
    ):
        assert (await client.request(method, path, json=payload)).status_code == 401, (method, path)
        assert (await client.request(method, path, headers=bearer(student), json=payload)).status_code == 403, (method, path)
    assert (await client.get(FEED, headers=bearer(student), params={"exam_slug": "ssc-cgl"})).status_code == 200


async def test_the_staff_list_filters_and_every_step_is_recorded(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], session_factory: Sessions
) -> None:
    a = await make(client, editor, translations=[{"language": "en", "headline": "A", "summary": "x"}])
    b = await make(client, editor, exam_slugs=["bpsc"], translations=[{"language": "en", "headline": "B", "summary": "x"}])
    await publish(client, staff, editor, a["id"])
    h = bearer(editor)
    assert {i["id"] for i in (await client.get(ADMIN, headers=h)).json()["items"]} == {a["id"], b["id"]}
    assert [i["id"] for i in (await client.get(ADMIN, headers=h, params={"status": "published"})).json()["items"]] == [a["id"]]
    assert [i["id"] for i in (await client.get(ADMIN, headers=h, params={"exam_slug": "bpsc"})).json()["items"]] == [b["id"]]
    assert (await client.get(ADMIN, headers=h, params={"exam_slug": "no-such-exam"})).status_code == 404
    assert (await client.get(ADMIN, headers=h, params={"status": "nonsense"})).status_code == 422
    first = (await client.get(ADMIN, headers=h, params={"limit": 1})).json()
    assert [i["id"] for i in first["items"]] == [b["id"]] and first["has_more"]  # newest first

    async with session_factory() as session:
        actions = dict((await session.execute(select(AdminAuditLog.action, func.count()).where(AdminAuditLog.entity_type == "current_affairs").group_by(AdminAuditLog.action))).all())
    assert actions == {"current_affairs.created": 2, "current_affairs.in_review": 1, "current_affairs.published": 1}
