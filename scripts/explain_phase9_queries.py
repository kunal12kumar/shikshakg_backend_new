# ruff: noqa: S608 - the seed SQL interpolates module constants only
"""Timings for the Phase 9 code paths on a large synthetic dataset.

    python -m uv run python -m scripts.explain_phase9_queries [--keep]

Seeds the same dataset as `explain_analytics_queries` (2,000 students, 20,000 attempts, 1,000,000
answers, 5,000 questions), processes one student's history through the analytics pipeline, adds
5,000 extra topics with 20,000 prerequisite edges, then times: a readiness computation (with the
slowest statements), study-plan creation, loading every prerequisite edge, and the pure planning
functions that walk the graph. Writes docs/phase-reports/phase-9-explain.md. One laptop, Docker,
warm cache, synthetic data: orders of magnitude and plan shapes, not capacity.
"""

import argparse
import asyncio
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.db.session import create_session_factory
from app.modules.analytics import adaptive_plan
from app.modules.analytics.mastery import MasteryParams
from app.modules.analytics.pipeline import AnalyticsConfig, process_attempt
from app.modules.assessments.models import TestAttempt
from app.modules.catalog.prerequisites import all_edges
from app.modules.catalog.seed import seed_catalog
from app.modules.identity.models import User
from app.modules.readiness.service import ReadinessService
from app.modules.studyplan.service import StudyPlanService
from scripts.explain_analytics_queries import ANSWERS_SQL, SEED_SQL
from scripts.explain_pyq_queries import drop_database, recreate_database

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs" / "phase-reports" / "phase-9-explain.md"
EXTRA_TOPICS = 5000
EDGES = 20000


def ms(seconds: float) -> str:
    return f"{seconds * 1000:.1f} ms"


async def timed(coro_factory, repeats: int = 5) -> list[float]:  # type: ignore[no-untyped-def]
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        await coro_factory()
        samples.append(time.perf_counter() - started)
    return samples


async def main(keep: bool) -> None:
    settings = get_settings()
    base_url = settings.DATABASE_URL.get_secret_value()
    print("creating and migrating the perf database …")
    url = recreate_database(base_url)
    engine = create_async_engine(url)
    sessions = create_session_factory(engine)
    lines: list[str] = ["# Phase 9: timings", ""]
    try:
        await seed_catalog(sessions)
        for number, step in enumerate(SEED_SQL, start=1):
            async with engine.begin() as connection:
                await connection.execute(text(step))
            if step.startswith("CREATE UNIQUE INDEX"):
                async with engine.connect() as connection:
                    test_ids = list(
                        (await connection.execute(text("SELECT id FROM tests"))).scalars()
                    )
                for test_id in test_ids:
                    async with engine.begin() as connection:
                        await connection.execute(text(ANSWERS_SQL), {"test_id": test_id})
            print(f"  seed step {number}/{len(SEED_SQL)} done", flush=True)

        # one student's history through the analytics pipeline
        async with sessions() as session:
            user_id = await session.scalar(select(TestAttempt.user_id).limit(1))
            attempts = list(
                await session.scalars(
                    select(TestAttempt.id)
                    .where(TestAttempt.user_id == user_id)
                    .order_by(TestAttempt.submitted_at)
                )
            )
        config = AnalyticsConfig.from_settings(settings)
        for attempt_id in attempts:
            async with sessions() as session, session.begin():
                await process_attempt(session, attempt_id, config)
        async with sessions() as session:
            user = await session.get_one(User, user_id)
            counts = {
                t: (await session.execute(text(f"SELECT count(*) FROM {t}"))).scalar_one()
                for t in (
                    "attempt_answers",
                    "user_topic_mastery",
                    "attempt_answer_signals",
                    "topics",
                )
            }
        lines += [
            f"Synthetic data: {counts['attempt_answers']:,} answers; the timed student has "
            f"{len(attempts)} attempts ({len(attempts) * 50} answers) analysed. One laptop, Docker, "
            "warm cache: orders of magnitude, **not capacity**.",
            "",
        ]
        mastery_params = MasteryParams()

        # slowest statements per call
        statements: list[tuple[float, str]] = []
        starts: dict[int, float] = {}

        def before(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
            starts[id(context)] = time.perf_counter()

        def after(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
            statements.append(
                (
                    time.perf_counter() - starts.pop(id(context), time.perf_counter()),
                    " ".join(statement.split())[:90],
                )
            )

        sync_engine = engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", before)
        event.listen(sync_engine, "after_cursor_execute", after)

        # 1. readiness
        readiness = ReadinessService(sessions, mastery_params)
        await readiness.current(user, "ssc-cgl")  # warm
        statements.clear()
        samples = await timed(lambda: readiness.current(user, "ssc-cgl"))
        per_call = len(statements) // 5
        by_statement: dict[str, list[float]] = {}
        for d, text_ in statements:
            by_statement.setdefault(text_, []).append(d)
        slowest = sorted(
            ((statistics.median(v), k) for k, v in by_statement.items()), reverse=True
        )[:6]
        lines += [
            "## 1. Readiness (`GET /readiness`, computed and stored each call)",
            f"median **{ms(statistics.median(samples))}**, max {ms(max(samples))} over 5 calls; "
            f"{per_call} SQL statements per call. Slowest distinct statements (median over the calls):",
            "",
            *[f"- {ms(d)}: `{k}`" for d, k in slowest],
            "",
        ]

        # 2. study plan creation
        plans = StudyPlanService(sessions, mastery_params)
        horizon = (datetime.now(UTC) + timedelta(days=60)).date()
        statements.clear()

        async def make_plan() -> None:
            await plans.create(user, "ssc-cgl", horizon, 90, f"perf-{uuid.uuid4()}")

        await make_plan()
        statements.clear()
        samples = await timed(make_plan)
        lines += [
            "## 2. Study-plan creation (`POST /study-plans`, 60 days, full syllabus)",
            f"median **{ms(statistics.median(samples))}**, max {ms(max(samples))}; "
            f"{len(statements) // 5} SQL statements per call (one is the large insert of the plan row).",
            "",
        ]
        event.remove(sync_engine, "before_cursor_execute", before)
        event.remove(sync_engine, "after_cursor_execute", after)

        # 3. a big prerequisite graph
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    f"""
                    INSERT INTO topics (id, subject_id, slug, name)
                    SELECT gen_random_uuid(), (SELECT id FROM subjects ORDER BY id LIMIT 1),
                           'perf-topic-' || n, 'Perf topic ' || n
                    FROM generate_series(1, {EXTRA_TOPICS}) AS n
                    """
                )
            )
            await connection.execute(
                text(
                    f"""
                    WITH t AS (SELECT id, row_number() OVER (ORDER BY id) AS rn FROM topics),
                         pairs AS (
                           SELECT a.id AS prerequisite, b.id AS topic
                           FROM t a
                           CROSS JOIN generate_series(1, 4) AS k
                           JOIN t b ON b.rn = a.rn + k * 9 + (abs(hashtext(a.id::text || k)) % 8)
                           LIMIT {EDGES}
                         )
                    INSERT INTO topic_prerequisites (topic_id, prerequisite_topic_id)
                    SELECT topic, prerequisite FROM pairs WHERE topic <> prerequisite
                    ON CONFLICT DO NOTHING
                    """
                )
            )
            await connection.execute(text("ANALYZE"))

        async def load_edges() -> int:
            async with sessions() as session:
                return len(await all_edges(session))

        n_edges = await load_edges()
        samples = await timed(load_edges)
        edges = []
        async with sessions() as session:
            edges = await all_edges(session)
        topic_rows = [
            adaptive_plan.TopicInput(t, Decimal(20), Decimal(1))
            for t in {e[1] for e in edges[:200]}
        ]
        plans_in = adaptive_plan.plan_topics(10, topic_rows[:60]) if topic_rows else []
        started = time.perf_counter()
        for _ in range(5):
            adaptive_plan.with_foundations(plans_in, topic_rows, edges)
        fnd = (time.perf_counter() - started) / 5
        lines += [
            f"## 3. Prerequisite graph at {n_edges:,} edges over {counts['topics'] + EXTRA_TOPICS:,} topics",
            f"loading every edge: median **{ms(statistics.median(samples))}** (done once per adaptive "
            f"request, plan creation and prerequisite edit); `with_foundations` for a 10-question "
            f"test over that graph: {ms(fnd)} (the prerequisite index is built once per call; before 9.4 it was rebuilt once per weak planned topic and took about twice as long).",
            "",
        ]
        print("\n".join(lines))
    finally:
        await engine.dispose()
        if not keep:
            drop_database(base_url)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {REPORT}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true")
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(parser.parse_args().keep), loop_factory=loop_factory)
