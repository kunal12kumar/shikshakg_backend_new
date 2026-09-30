"""Shared setup for course tests: a course with sections, chapters and lectures built through the
real admin API, and an entitlement for a student."""

from typing import Any

from httpx import AsyncClient

from tests.commerce_helpers import create_active_product
from tests.helpers import bearer

VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"video-bytes" * 50
FORBIDDEN_IN_OUTLINE = {"url", "playback", "storage_key", "download"}


async def admin_post(
    client: AsyncClient, staff: dict[str, Any], path: str, expected: int = 201, **kwargs: Any
) -> dict[str, Any]:
    response = await client.post(f"/api/v1/admin{path}", headers=bearer(staff), **kwargs)
    assert response.status_code == expected, (path, response.status_code, response.text)
    body: dict[str, Any] = response.json()
    return body


async def upload_video(
    client: AsyncClient, staff: dict[str, Any], lecture_id: str, duration: int = 600
) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/admin/lectures/{lecture_id}/video?duration_seconds={duration}",
        content=VIDEO,
        headers={**bearer(staff), "Content-Type": "video/mp4"},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def build_course(
    client: AsyncClient,
    staff: dict[str, Any],
    *,
    slug: str = "cgl-maths",
    exam: str = "ssc-cgl",
    lectures: int = 2,
    free_first: bool = False,
    publish: bool = True,
    duration: int = 600,
) -> dict[str, Any]:
    """Returns {"course": <admin course>, "lectures": [ids]} with `lectures` published lectures
    in one chapter of one section."""
    course = await admin_post(
        client,
        staff,
        "/courses",
        json={"exam_slug": exam, "slug": slug, "title": "CGL Maths", "language": "en"},
    )
    course = await admin_post(
        client, staff, f"/courses/{course['id']}/sections", json={"title": "Algebra"}
    )
    section_id = course["sections"][0]["id"]
    course = await admin_post(
        client, staff, f"/sections/{section_id}/chapters", json={"title": "Linear equations"}
    )
    chapter_id = course["sections"][0]["chapters"][0]["id"]
    lecture_ids: list[str] = []
    for index in range(lectures):
        lecture = await admin_post(
            client,
            staff,
            f"/chapters/{chapter_id}/lectures",
            json={"title": f"Lecture {index + 1}", "is_free_preview": free_first and index == 0},
        )
        await upload_video(client, staff, lecture["id"], duration)
        if publish:
            published = await client.patch(
                f"/api/v1/admin/lectures/{lecture['id']}",
                headers=bearer(staff),
                json={"status": "published"},
            )
            assert published.status_code == 200, published.text
        lecture_ids.append(lecture["id"])
    if publish:
        live = await client.patch(
            f"/api/v1/admin/courses/{course['id']}",
            headers=bearer(staff),
            json={"status": "published"},
        )
        assert live.status_code == 200, live.text
        course = live.json()
    return {"course": course, "lectures": lecture_ids, "chapter_id": chapter_id}


async def give_course_access(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], exam: str = "ssc-cgl"
) -> None:
    code = f"COURSE_{exam.replace('-', '_').upper()}"
    existing = await client.get(f"/api/v1/admin/products/{code}", headers=bearer(staff))
    product = (
        existing.json()
        if existing.status_code == 200
        else await create_active_product(client, staff, exam_slug=exam, code=code)
    )
    granted = await client.post(
        "/api/v1/admin/entitlements/grant",
        headers=bearer(staff),
        json={
            "user_email": student["user"]["email"],
            "product_code": product["code"],
            "reason": "test fixture",
        },
    )
    assert granted.status_code in (200, 201), granted.text
