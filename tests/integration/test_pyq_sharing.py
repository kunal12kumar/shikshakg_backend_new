"""Shared PYQ pools, partial papers, source aliases and question images (Phase 2b)."""

import io
from typing import Any

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import bearer
from tests.question_helpers import import_records, pyq_record

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")
BSSC = "BSSC_2012_10_07"


def bssc_record(
    number: int, *, subject: str = "history", topic: str | None = "mauryan_empire", **extra: Any
) -> dict[str, Any]:
    """A partial-paper PYQ from a compilation book: no original question number."""
    record = pyq_record(
        number,
        paper=BSSC,
        year=2012,
        subject=subject,
        topic=topic,
        subtopic=None,
        exam_id="bssc",
        exam_stage="written",
        date="2012-10-07",
        question_number=None,
        paper_is_partial=True,
        paper_title="BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012",
        source_reference=f"ALL BIHAR EXAMS 2026, History (A), Q{number}",
        **extra,
    )
    record["question_id"] = f"book-history-a-{number:03d}"
    return record


async def publish_bssc(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions, records: list[Any]
) -> None:
    job = await import_records(client, staff, session_factory, records, publish=True)
    assert job["failed_count"] == 0, job
    published = await client.post(f"/api/v1/admin/papers/{BSSC}/publish", headers=bearer(staff))
    assert published.status_code == 200, published.text


async def test_partial_papers_import_without_numbers_and_list_in_import_order(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_bssc(client, staff, session_factory, [bssc_record(n) for n in (14, 3, 9)])
    papers = (await client.get("/api/v1/exams/bssc/pyq/papers")).json()["items"]
    assert [(p["paper_code"], p["is_partial"], p["total_questions"]) for p in papers] == [
        (BSSC, True, None)
    ]
    url = f"/api/v1/exams/bssc/pyq/papers/{BSSC}/questions"
    first = (await client.get(url, params={"limit": 2}, headers=bearer(staff))).json()
    second = (
        await client.get(
            url, params={"limit": 2, "cursor": first["next_cursor"]}, headers=bearer(staff)
        )
    ).json()
    items = first["items"] + second["items"]
    assert [q["question_number"] for q in items] == [None, None, None]
    assert [q["translations"][0]["stem"][-3:] for q in items] == [
        "14)",
        " 3)",
        " 9)",
    ]  # book order kept
    source = items[0]["source"]
    assert source == {
        "exam_slug": "bssc",
        "exam_name": "BSSC (Bihar SSC) Exams",
        "paper_code": BSSC,
        "paper_title": "BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012",
        "exam_date": "2012-10-07",
        "is_partial": True,
    }
    # A partial paper can't be marked complete while its questions lack numbers.
    complete = await client.patch(
        f"/api/v1/admin/papers/{BSSC}", json={"is_partial": False}, headers=bearer(staff)
    )
    assert complete.status_code == 409


async def test_complete_papers_still_need_question_numbers(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    record = bssc_record(1)
    record["metadata"]["paper_is_partial"] = False
    job = await import_records(client, staff, session_factory, [record])
    items = await client.get(
        f"/api/v1/admin/question-imports/{job['id']}/items",
        params={"status": "failed"},
        headers=bearer(staff),
    )
    assert items.json()["items"][0]["error"]["code"] == "pyq_fields_missing"


async def test_pooled_exams_share_their_pyqs_within_the_subject_scope(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_bssc(
        client,
        staff,
        session_factory,
        [bssc_record(1), bssc_record(2, subject="reasoning", topic="analogy")],
    )
    # The seeded "bihar-exams" pool shares general-studies subjects between BPSC, BSSC and
    # Bihar Police: a BPSC aspirant sees the BSSC history PYQ, with its true source…
    history = await client.get(
        "/api/v1/exams/bpsc/pyq/questions", params={"subject": "history"}, headers=bearer(staff)
    )
    assert [q["source"]["exam_slug"] for q in history.json()["items"]] == ["bssc"]
    # …but not reasoning, which the pool doesn't share.
    reasoning = await client.get(
        "/api/v1/exams/bpsc/pyq/questions", params={"subject": "reasoning"}, headers=bearer(staff)
    )
    assert reasoning.json()["items"] == []
    # The shared question's paper opens from the BPSC pages too.
    paper = await client.get(
        f"/api/v1/exams/bpsc/pyq/papers/{BSSC}/questions", headers=bearer(staff)
    )
    assert paper.status_code == 200
    assert len(paper.json()["items"]) == 2
    # Exams outside the pool see nothing, and a deactivated pool shares nothing.
    ssc = await client.get(
        "/api/v1/exams/ssc-cgl/pyq/questions", params={"subject": "history"}, headers=bearer(staff)
    )
    assert ssc.json()["items"] == []
    off = await client.patch(
        "/api/v1/admin/pyq-pools/bihar-exams", json={"is_active": False}, headers=bearer(staff)
    )
    assert off.json()["is_active"] is False
    after = await client.get(
        "/api/v1/exams/bpsc/pyq/questions", params={"subject": "history"}, headers=bearer(staff)
    )
    assert after.json()["items"] == []


async def test_pool_and_alias_administration(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any]
) -> None:
    pools = (await client.get("/api/v1/admin/pyq-pools", headers=bearer(staff))).json()
    seeded = next(p for p in pools if p["slug"] == "bihar-exams")
    assert {e["slug"] for e in seeded["exams"]} == {"bpsc", "bssc", "bihar-police"}
    created = await client.post(
        "/api/v1/admin/pyq-pools",
        json={"slug": "up-exams", "name": "UP exams"},
        headers=bearer(staff),
    )
    assert created.status_code == 201
    exams = await client.put(
        "/api/v1/admin/pyq-pools/up-exams/exams",
        json={"exam_slugs": ["uppsc", "up-police"]},
        headers=bearer(staff),
    )
    assert {e["slug"] for e in exams.json()["exams"]} == {"uppsc", "up-police"}
    missing = await client.put(
        "/api/v1/admin/pyq-pools/up-exams/exams",
        json={"exam_slugs": ["nope"]},
        headers=bearer(staff),
    )
    assert missing.status_code == 404
    subjects = await client.put(
        "/api/v1/admin/pyq-pools/up-exams/subjects",
        json={"subject_slugs": ["history"]},
        headers=bearer(staff),
    )
    assert [s["slug"] for s in subjects.json()["subjects"]] == ["history"]
    duplicate = await client.post(
        "/api/v1/admin/pyq-pools", json={"slug": "up-exams", "name": "Again"}, headers=bearer(staff)
    )
    assert duplicate.status_code == 409

    aliases = (await client.get("/api/v1/admin/exam-source-aliases", headers=bearer(staff))).json()
    assert {(a["alias"], a["exam_slug"]) for a in aliases} >= {
        ("BSSC", "bssc"),
        ("CSBC", "bihar-police"),
    }
    new = await client.post(
        "/api/v1/admin/exam-source-aliases",
        json={"alias": "बिहार पुलिस", "exam_slug": "bihar-police"},
        headers=bearer(staff),
    )
    assert new.status_code == 201
    removed = await client.delete(
        f"/api/v1/admin/exam-source-aliases/{new.json()['id']}", headers=bearer(staff)
    )
    assert removed.status_code == 204
    assert (await client.get("/api/v1/admin/pyq-pools", headers=bearer(student))).status_code == 403


def png(color: int = 120) -> bytes:
    buffer = io.BytesIO()
    Image.new("L", (40, 20), color).save(buffer, format="PNG")
    return buffer.getvalue()


async def test_question_images_signed_links_and_the_practice_view(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await publish_bssc(client, staff, session_factory, [bssc_record(1)])
    listing = await client.get(
        "/api/v1/admin/questions", params={"exam": "bssc"}, headers=bearer(staff)
    )
    question_id = listing.json()["items"][0]["id"]
    url = f"/api/v1/admin/questions/{question_id}/media"
    stem_image = await client.post(
        url,
        content=png(),
        params={"placement": "stem", "alt_text": "map"},
        headers={**bearer(staff), "Content-Type": "image/png"},
    )
    assert stem_image.status_code == 201, stem_image.text
    assert (stem_image.json()["width"], stem_image.json()["height"]) == (40, 20)
    explained = await client.post(
        url,
        content=png(30),
        params={"placement": "explanation"},
        headers={**bearer(staff), "Content-Type": "image/png"},
    )
    assert explained.status_code == 201
    bad = await client.post(
        url, content=b"not an image", headers={**bearer(staff), "Content-Type": "image/png"}
    )
    assert bad.json()["error"]["code"] == "invalid_image"

    paper = f"/api/v1/exams/bssc/pyq/papers/{BSSC}/questions"
    study = (await client.get(paper, headers=bearer(staff))).json()["items"][0]
    assert [m["placement"] for m in study["media"]] == ["stem", "explanation"]
    practice = (await client.get(paper, params={"view": "practice"}, headers=bearer(staff))).json()[
        "items"
    ][0]
    assert [m["placement"] for m in practice["media"]] == [
        "stem"
    ]  # explanations only after answering

    link = study["media"][0]["url"]
    fetched = await client.get(link)
    assert fetched.status_code == 200
    assert fetched.content == png()
    assert fetched.headers["content-type"] == "image/png"
    token = link.rsplit("/", 1)[1]
    forged = await client.get(f"/api/v1/files/{token[:-2]}xx")
    assert forged.status_code == 404
    deleted = await client.delete(f"{url}/{stem_image.json()['id']}", headers=bearer(staff))
    assert deleted.status_code == 204
    assert (await client.get(link)).status_code == 404  # the file is gone too
