"""Operator commands. Run inside the API container (or locally with a .env):

    python -m app.cli seed-catalog
    python -m app.cli create-admin --email ops@example.com --full-name "Ops Admin" [--role content_editor]

`create-admin` promotes an existing account, or creates a pending one and queues its activation
email (the password is set through the emailed link; it never passes through this command).
"""

import argparse
import asyncio
import sys
from collections.abc import Coroutine
from typing import Any

from app.container import build_container
from app.core.config import ProcessRole, get_settings
from app.core.logging import configure_logging
from app.modules.catalog.seed import seed_catalog
from app.modules.identity.models import Role
from app.modules.questions.seed import seed_pyq_sharing


async def _seed() -> int:
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        report = await seed_catalog(container.session_factory)
        sharing = await seed_pyq_sharing(container.session_factory)
        await container.catalog.invalidate_cache()
    finally:
        await container.close()
    print(f"Catalog seeded (rows inserted): {report}")
    print(f"PYQ sharing seeded (rows inserted): {sharing}")
    return 0


async def _create_admin(email: str, full_name: str, role: str) -> int:
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        user_id, created = await container.identity.grant_role(email, full_name, Role(role))
    finally:
        await container.close()
    if created:
        print(f"Created {role} {user_id}. An activation email is queued; the worker sends it.")
    else:
        print(f"Granted role '{role}' to existing account {user_id}.")
    return 0


async def _reindex(exam_slug: str | None, force: bool, limit: int | None, dry_run: bool) -> int:
    from sqlalchemy import func, select

    from app.modules.ai.runtime import build_ai_runtime
    from app.modules.catalog.models import Exam
    from app.modules.questions.models import Question

    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        exam_id = None
        if exam_slug:
            async with container.session_factory() as session:
                exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                print(f"No exam with slug {exam_slug!r}.")
                return 1
        runtime = build_ai_runtime(container.settings, container.session_factory, container.redis)
        if dry_run:
            stale = await runtime.indexer.find_stale(exam_id=exam_id, limit=limit or 100_000)
            async with container.session_factory() as session:
                total = await session.scalar(select(func.count()).select_from(Question))
            print(
                f"{len(stale)} questions need (re)indexing out of {total} total. Nothing embedded."
            )
            return 0
        report = await runtime.indexer.reindex(exam_id=exam_id, force=force, limit=limit)
        print(
            f"questions={report.questions_seen} embedded={report.embedded} "
            f"unchanged={report.unchanged} deactivated={report.deactivated} "
            f"failed={len(report.failed)} chars_embedded={report.embedded_chars}"
        )
        return 1 if report.failed else 0
    finally:
        await container.close()


async def _publish_policy(exam_slug: str | None, file: str, note: str | None) -> int:
    import json
    from pathlib import Path

    from sqlalchemy import select

    from app.modules.ai.policy import PolicyValues
    from app.modules.catalog.models import Exam

    raw = await asyncio.to_thread(Path(file).read_text, encoding="utf-8")
    values = PolicyValues.model_validate(json.loads(raw))
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        exam_id = None
        if exam_slug:
            async with container.session_factory() as session:
                exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                print(f"No exam with slug {exam_slug!r}.")
                return 1
        published = await container.ai_policies.publish_version(
            None, exam_id=exam_id, values=values, note=note
        )
        scope = f"exam {exam_slug}" if exam_slug else "global"
        print(f"Published AI policy v{published.version} for {scope}.")
        return 0
    finally:
        await container.close()


def _run(coro: Coroutine[Any, Any, int]) -> int:
    # psycopg's async mode needs a selector loop on Windows.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(coro, loop_factory=loop_factory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="Shikshag operator commands"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed-catalog", help="insert missing starter catalog data (idempotent)")
    admin = commands.add_parser("create-admin", help="create or promote a staff account")
    admin.add_argument("--email", required=True)
    admin.add_argument("--full-name", required=True)
    admin.add_argument(
        "--role", choices=[Role.ADMIN.value, Role.CONTENT_EDITOR.value], default=Role.ADMIN.value
    )
    reindex = commands.add_parser(
        "reindex-embeddings",
        help="build or refresh question embeddings (idempotent; only stale rows cost anything)",
    )
    reindex.add_argument("--exam-slug")
    reindex.add_argument("--force", action="store_true", help="re-embed even if unchanged")
    reindex.add_argument("--limit", type=int)
    reindex.add_argument("--dry-run", action="store_true", help="count stale rows, embed nothing")
    policy = commands.add_parser(
        "publish-ai-policy", help="publish a new AI policy version from a JSON file"
    )
    policy.add_argument("--exam-slug", help="omit for the global policy")
    policy.add_argument("--file", required=True)
    policy.add_argument("--note")
    args = parser.parse_args(argv)

    configure_logging(get_settings())
    if args.command == "seed-catalog":
        return _run(_seed())
    if args.command == "publish-ai-policy":
        return _run(_publish_policy(args.exam_slug, args.file, args.note))
    if args.command == "reindex-embeddings":
        return _run(_reindex(args.exam_slug, args.force, args.limit, args.dry_run))
    return _run(_create_admin(args.email, args.full_name, args.role))


if __name__ == "__main__":
    raise SystemExit(main())
