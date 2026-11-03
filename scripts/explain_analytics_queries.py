"""EXPLAIN (ANALYZE, BUFFERS) and timings for the Phase 7 analytics queries on a synthetic dataset.

    python -m uv run python -m scripts.explain_analytics_queries [--keep]

Creates the throwaway `shikshag_perf` database, migrates it, seeds 2,000 students x 10 submitted
attempts x 50 answered questions (1,000,000 answers) over 5,000 questions, then runs the real
analytics code: the per-question stats aggregate and the nightly pass, the pending-attempt sweep, one attempt's analytics
for a student with 500 answers of history, and the mistake-book read. Writes
docs/phase-reports/phase-7-explain.md. Numbers are from one laptop with Docker, warm cache,
synthetic data: they show plan shapes and orders of magnitude, not capacity.
"""

# ruff: noqa: S608 - the seed SQL interpolates module constants only
import argparse
import asyncio
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.session import create_session_factory
from app.modules.analytics.models import MistakeBookEntry
from app.modules.analytics.pipeline import (
    AnalyticsConfig,
    pending_attempts_stmt,
    process_attempt,
)
from app.modules.analytics.stats import aggregate_stmt, claim_dirty, refresh_question_stats
from app.modules.assessments.models import TestAttempt
from app.modules.catalog.seed import seed_catalog
from app.modules.questions.models import Question
from scripts.explain_pyq_queries import _explain, drop_database, recreate_database

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs" / "phase-reports" / "phase-7-explain.md"
USERS, TESTS, ANSWERS_PER_ATTEMPT, QUESTIONS = 2000, 10, 50, 5000

ANSWERS_SQL = f"""
    INSERT INTO attempt_answers (attempt_id, question_id, selected_options, client_seq,
                                 time_spent_ms, change_count, is_correct)
    SELECT a.id, q.id, ARRAY['A']::varchar[], 1,
           5000 + abs(hashtext(a.id::text || j)) % 85000,
           abs(hashtext(a.id::text || 'c' || j)) % 4,
           abs(hashtext(a.id::text || 'r' || j)) % 100 < 44
    FROM test_attempts a
    CROSS JOIN generate_series(0, {ANSWERS_PER_ATTEMPT - 1}) AS j
    JOIN perf_q q ON q.rn = (abs(hashtext(a.id::text)) + j * 97) % {QUESTIONS}
    WHERE a.test_id = :test_id
"""

SEED_SQL = [
    f"""
    INSERT INTO questions (id, exam_id, subject_id, topic_id, source_type, difficulty,
                           question_type, pattern, correct_options, status, published_at)
    SELECT gen_random_uuid(), e.id, t.subject_id, t.id, 'ADMIN_CREATED',
           (ARRAY['easy', 'medium', 'hard'])[1 + n % 3], 'direct_fact', 'single_correct_mcq',
           ARRAY['A']::varchar[], 'published', now()
    FROM generate_series(1, {QUESTIONS}) AS n
    CROSS JOIN LATERAL (SELECT id FROM exams ORDER BY slug LIMIT 1) e
    JOIN LATERAL (SELECT id, subject_id FROM topics ORDER BY id OFFSET (n % 40) LIMIT 1) t ON true
    """,
    f"""
    INSERT INTO users (id, email, full_name, role, status)
    SELECT gen_random_uuid(), 'perf' || n || '@example.com', 'Perf ' || n, 'student',
           'pending_verification'
    FROM generate_series(1, {USERS}) AS n
    """,
    f"""
    INSERT INTO tests (id, exam_id, test_type, title, language_mode, duration_seconds,
                       total_questions, total_marks, status, position)
    SELECT gen_random_uuid(), (SELECT id FROM exams ORDER BY slug LIMIT 1), 'PYQ_TOPIC',
           'Perf test ' || n, 'en', 3000, {ANSWERS_PER_ATTEMPT}, {ANSWERS_PER_ATTEMPT}, 'published',
           n
    FROM generate_series(1, {TESTS}) AS n
    """,
    f"""
    INSERT INTO test_attempts (id, user_id, test_id, exam_id, attempt_no, status, language,
                               started_at, deadline_at, submitted_at, submit_source,
                               scoring_snapshot, attempted, correct, incorrect, skipped,
                               analytics_status)
    SELECT gen_random_uuid(), u.id, t.id, t.exam_id, 1, 'submitted', 'en',
           now() - make_interval(days => 1 + (abs(hashtext(u.id::text || t.id::text)) % 60)),
           now() - make_interval(days => 1 + (abs(hashtext(u.id::text || t.id::text)) % 60))
                 + interval '1 hour',
           now() - make_interval(days => 1 + (abs(hashtext(u.id::text || t.id::text)) % 60))
                 + interval '40 minutes',
           'user', '{{}}'::jsonb, {ANSWERS_PER_ATTEMPT}, 22, 28, 0, 'pending'
    FROM users u CROSS JOIN tests t WHERE u.email LIKE 'perf%'
    """,
    "CREATE TABLE perf_q AS SELECT id, row_number() OVER (ORDER BY id) - 1 AS rn FROM questions",
    "CREATE UNIQUE INDEX ON perf_q (rn)",
    "ANALYZE",
]


async def main(keep: bool) -> None:
    settings = get_settings()
    base_url = settings.DATABASE_URL.get_secret_value()
    print("creating and migrating the perf database …")
    url = recreate_database(base_url)
    engine = create_async_engine(url)
    sessions: async_sessionmaker = create_session_factory(engine)  # type: ignore[type-arg]
    lines: list[str] = []
    try:
        await seed_catalog(sessions)
        started = time.perf_counter()
        for number, step in enumerate(SEED_SQL, start=1):
            async with engine.begin() as connection:
                await connection.execute(text(step))
            print(f"  seed step {number}/{len(SEED_SQL)} done", flush=True)
            if step.startswith(
                "CREATE UNIQUE INDEX"
            ):  # answers go in per test, in own transactions
                async with engine.connect() as connection:
                    test_ids = list(
                        (await connection.execute(text("SELECT id FROM tests"))).scalars()
                    )
                for test_id in test_ids:
                    async with engine.begin() as connection:
                        await connection.execute(text(ANSWERS_SQL), {"test_id": test_id})
                    print("  answers for one test inserted", flush=True)
        seeded = time.perf_counter() - started
        async with engine.connect() as connection:
            counts = {
                t: (await connection.execute(text(f"SELECT count(*) FROM {t}"))).scalar_one()
                for t in ("questions", "users", "test_attempts", "attempt_answers")
            }
        print(f"seeded in {seeded:.0f}s: {counts}")
        lines += [
            "# Phase 7 analytics: EXPLAIN and timings",
            "",
            f"Synthetic data: {counts['users']:,} students, {counts['test_attempts']:,} submitted "
            f"attempts, {counts['attempt_answers']:,} answers over {counts['questions']:,} "
            f"questions. Seeded in {seeded:.0f} s. One laptop, Docker, warm cache: plan shapes and "
            "orders of magnitude, **not capacity**.",
            "",
        ]
        config = AnalyticsConfig.from_settings(settings)

        # 1. the per-question aggregate that drives the nightly pass
        async with sessions() as session:
            first_batch = list(
                await session.scalars(select(Question.id).order_by(Question.id).limit(500))
            )
        async with engine.connect() as connection:
            _, plan, ms = await _explain(connection, aggregate_stmt(first_batch))
        lines += [
            "## 1. Aggregate for one batch of 500 questions (about 200 answers each)",
            f"{ms:.0f} ms.",
            "```",
            plan,
            "```",
            "",
        ]

        # 2. the nightly pass, worst case: every question dirty (e.g. after a full backfill)
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO question_stats_dirty (question_id) SELECT id FROM questions")
            )
        started = time.perf_counter()
        batches = refreshed = 0
        while True:
            async with sessions() as session, session.begin():
                ids = await claim_dirty(session, limit=settings.ANALYTICS_STATS_BATCH)
                if not ids:
                    break
                refreshed += await refresh_question_stats(
                    session,
                    ids,
                    min_attempts=settings.ANALYTICS_MIN_BENCHMARK_ATTEMPTS,
                    suspicious_min_attempts=settings.ANALYTICS_SUSPICIOUS_MIN_ATTEMPTS,
                    suspicious_max_correct_rate=settings.ANALYTICS_SUSPICIOUS_MAX_CORRECT_RATE,
                )
            batches += 1
        pass_seconds = time.perf_counter() - started
        lines += [
            "## 2. Nightly question-stats pass, every question dirty (worst case)",
            f"{refreshed:,} questions refreshed in {batches} batches of "
            f"{settings.ANALYTICS_STATS_BATCH}: **{pass_seconds:.1f} s** total "
            f"({pass_seconds / max(batches, 1) * 1000:.0f} ms per batch). "
            "A quiet night with an empty dirty set does no aggregate work at all.",
            "",
        ]
        print(f"stats pass: {refreshed} questions, {pass_seconds:.1f}s")

        # 3. the pending sweep query
        async with engine.connect() as connection:
            _, plan, ms = await _explain(
                connection,
                pending_attempts_stmt(
                    now=datetime.now(UTC), older_than=timedelta(minutes=5), limit=100
                ),
            )
        lines += [
            "## 3. Pending-attempt sweep query (all attempts pending)",
            f"{ms:.1f} ms.",
            "```",
            plan,
            "```",
            "",
        ]

        # 4. one attempt's analytics for a student with 10 attempts (500 answers of history)
        async with sessions() as session:
            user_id = await session.scalar(select(TestAttempt.user_id).limit(1))
            mine = list(
                await session.scalars(
                    select(TestAttempt.id)
                    .where(TestAttempt.user_id == user_id)
                    .order_by(TestAttempt.submitted_at)
                )
            )
        timings = []
        for attempt_id in mine:
            started = time.perf_counter()
            async with sessions() as session, session.begin():
                await process_attempt(session, attempt_id, config)
            timings.append((time.perf_counter() - started) * 1000)
        lines += [
            "## 4. process_attempt (mistakes + signals + mastery + status) for one student",
            f"{len(mine)} attempts of 50 answers processed one after another: "
            f"first {timings[0]:.0f} ms, last (500 answers of history) {timings[-1]:.0f} ms, "
            f"max {max(timings):.0f} ms.",
            "",
        ]
        print("process_attempt ms:", [round(t) for t in timings])

        # 5. backfill rate
        async with sessions() as session:
            batch = list(
                await session.scalars(
                    select(TestAttempt.id)
                    .where(TestAttempt.analytics_status == "pending")
                    .limit(200)
                )
            )
        started = time.perf_counter()
        for attempt_id in batch:
            async with sessions() as session, session.begin():
                await process_attempt(session, attempt_id, config)
        per = (time.perf_counter() - started) / len(batch) * 1000
        lines += [
            "## 5. Backfill rate (sweep path, one transaction per attempt)",
            f"{len(batch)} attempts: **{per:.0f} ms per attempt** (about {1000 / per:.0f} per second "
            f"on one worker; the sweep takes {settings.ANALYTICS_SWEEP_BATCH} per 5 minutes unless "
            "raised, so a large backlog needs a bigger batch or a run of the task by hand).",
            "",
        ]
        print(f"backfill {per:.0f} ms/attempt")

        # 6. mistake-book read
        async with engine.connect() as connection:
            stmt = (
                select(MistakeBookEntry)
                .where(MistakeBookEntry.user_id == user_id)
                .order_by(MistakeBookEntry.next_review_at.asc().nulls_last())
                .limit(50)
            )
            _, plan, ms = await _explain(connection, stmt)
        lines += [
            "## 6. Mistake-book list for that student",
            f"{ms:.2f} ms.",
            "```",
            plan,
            "```",
            "",
        ]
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
