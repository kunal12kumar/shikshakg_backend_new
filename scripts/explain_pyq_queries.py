"""EXPLAIN (ANALYZE, BUFFERS) for every PYQ read query against a ~200k-question synthetic bank
(plan §7.3, Phase 2a exit criterion).

    python -m uv run python -m scripts.explain_pyq_queries [--keep]

Creates a throwaway `shikshag_perf` database next to the dev database, migrates it, seeds the
catalog, generates papers/questions/translations in SQL, runs the service's own query builders
(app/modules/questions/queries.py) and writes docs/phase-reports/phase-2a-explain.md. The
database is dropped afterwards unless --keep is given.
"""

import argparse
import asyncio
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import make_url, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.core.config import get_settings
from app.db.session import create_session_factory
from app.modules.catalog.seed import seed_catalog
from app.modules.questions.models import QuestionTranslation
from app.modules.questions.queries import (
    PyqFilter,
    SharedScope,
    paper_list_query,
    paper_questions_query,
    pyq_questions_query,
)

ROOT = Path(__file__).resolve().parents[1]
PERF_DB = "shikshag_perf"
REPORT = ROOT / "docs" / "phase-reports" / "phase-2b-explain.md"

SEED_SQL = [
    # 28 exams x 15 years x 5 papers = 2,100 papers; ~5% drafts, ~4% free previews.
    """
    INSERT INTO exam_papers (id, exam_id, exam_stage_id, paper_code, year, exam_date, title,
                             total_questions, duration_seconds, is_free_preview, status,
                             published_at)
    SELECT gen_random_uuid(), e.id, s.id,
           upper(replace(e.slug, '-', '_')) || '_' || y || '_P' || p,
           y, make_date(y, 1 + p, 10), e.name || ' ' || y || ' paper ' || p,
           100, 3600,
           p = 1 AND y % 5 = 0,
           CASE WHEN abs(hashtext(e.slug || y || p)) % 20 = 0 THEN 'draft' ELSE 'published' END,
           now()
    FROM exams e
    JOIN LATERAL (SELECT id FROM exam_stages WHERE exam_id = e.id ORDER BY sequence LIMIT 1) s
      ON true
    CROSS JOIN generate_series(2011, 2025) AS y
    CROSS JOIN generate_series(1, 5) AS p
    """,
    # 100 questions per paper = 210,000 PYQs; 2% left in review; topics spread across the taxonomy.
    """
    WITH t AS (SELECT row_number() OVER (ORDER BY id) - 1 AS rn, id AS topic_id, subject_id
               FROM topics),
         tc AS (SELECT count(*) AS n FROM topics)
    INSERT INTO questions (id, exam_id, exam_stage_id, subject_id, topic_id, source_type, paper_id,
                           paper_is_partial, question_number, year, difficulty, question_type,
                           pattern, correct_options, status, published_at)
    SELECT gen_random_uuid(), p.exam_id, p.exam_stage_id, t.subject_id, t.topic_id, 'PYQ', p.id,
           p.is_partial, q, p.year,
           (ARRAY['easy', 'medium', 'hard'])[1 + q % 3], 'direct_fact', 'single_correct_mcq',
           ARRAY[(ARRAY['A', 'B', 'C', 'D'])[1 + q % 4]]::varchar[],
           CASE WHEN q % 50 = 0 THEN 'in_review' ELSE 'published' END,
           now()
    FROM exam_papers p
    CROSS JOIN generate_series(1, 100) AS q
    JOIN t ON t.rn = abs(hashtext(p.paper_code || '#' || q)) % (SELECT n FROM tc)
    """,
    """
    INSERT INTO question_translations (question_id, language, stem, options, explanation,
                                       content_hash)
    SELECT id, 'en',
           'Synthetic question ' || question_number || ' (' || year || '): '
             || repeat('which of the following statements is correct? ', 3),
           '{"A": "Option A", "B": "Option B", "C": "Option C", "D": "Option D"}'::jsonb,
           'Worked explanation for the synthetic question.',
           sha256(convert_to(id::text || 'en', 'UTF8'))
    FROM questions
    """,
    """
    INSERT INTO question_translations (question_id, language, stem, options, explanation,
                                       content_hash)
    SELECT id, 'hi',
           'कृत्रिम प्रश्न ' || question_number || ': ' || repeat('निम्नलिखित में से कौन सा कथन सही है? ', 3),
           '{"A": "विकल्प A", "B": "विकल्प B", "C": "विकल्प C", "D": "विकल्प D"}'::jsonb,
           'कृत्रिम व्याख्या।',
           sha256(convert_to(id::text || 'hi', 'UTF8'))
    FROM questions
    WHERE abs(hashtext(id::text)) % 10 < 6
    """,
    # Phase 2b: ~5% of papers are partial (from compilation books). The composite FK's
    # ON UPDATE CASCADE carries the flag to their questions; their numbers are then dropped.
    "UPDATE exam_papers SET is_partial = true WHERE abs(hashtext(paper_code)) % 20 = 1",
    "UPDATE questions SET question_number = NULL WHERE paper_is_partial",
    "ANALYZE",
]


def _libpq(url: str, database: str) -> str:
    return (
        make_url(url)
        .set(drivername="postgresql", database=database)
        .render_as_string(hide_password=False)
    )


def recreate_database(base_url: str) -> str:
    with psycopg.connect(_libpq(base_url, "postgres"), autocommit=True) as admin:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(PERF_DB))
        )
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(PERF_DB)))
    url = make_url(base_url).set(database=PERF_DB).render_as_string(hide_password=False)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")
    return url


def drop_database(base_url: str) -> None:
    with psycopg.connect(_libpq(base_url, "postgres"), autocommit=True) as admin:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(PERF_DB))
        )


def _sql(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


async def _explain(connection: AsyncConnection, statement: Any) -> tuple[str, str, float]:
    compiled = _sql(statement)
    await connection.execute(text(compiled))  # warm the cache: measure the steady state
    rows = await connection.execute(text(f"EXPLAIN (ANALYZE, BUFFERS) {compiled}"))
    plan = "\n".join(row[0] for row in rows)
    match = re.search(r"Execution Time: ([\d.]+) ms", plan)
    return compiled, plan, float(match.group(1)) if match else float("nan")


async def run(keep: bool) -> None:
    settings = get_settings()
    base_url = settings.DATABASE_URL.get_secret_value()
    print(f"creating and migrating {PERF_DB} …")
    url = recreate_database(base_url)
    engine = create_async_engine(url)
    try:
        await seed_catalog(create_session_factory(engine))
        started = time.perf_counter()
        async with engine.begin() as connection:
            for step in SEED_SQL:
                await connection.execute(text(step))
        seed_seconds = time.perf_counter() - started
        async with engine.connect() as connection:
            counts = {
                table: (
                    await connection.execute(text(f"SELECT count(*) FROM {table}"))  # noqa: S608 — fixed table names
                ).scalar_one()
                for table in ("exam_papers", "questions", "question_translations")
            }
            size = (
                await connection.execute(
                    text("SELECT pg_size_pretty(pg_total_relation_size('questions'))")
                )
            ).scalar_one()
            print(f"seeded {counts} in {seed_seconds:.1f}s")

            ids = (
                await connection.execute(
                    text(
                        "SELECT e.id AS exam_id, t.id AS topic_id, t.subject_id, "
                        "(SELECT count(*) FROM questions q WHERE q.exam_id = e.id "
                        " AND q.topic_id = t.id) AS n "
                        "FROM exams e, topics t WHERE e.slug = 'ssc-cgl' "
                        "ORDER BY n DESC LIMIT 1"
                    )
                )
            ).one()
            paper = (
                await connection.execute(
                    text(
                        "SELECT id FROM exam_papers WHERE exam_id = :e AND status = 'published' "
                        "ORDER BY year DESC LIMIT 1"
                    ),
                    {"e": ids.exam_id},
                )
            ).scalar_one()
            mid = (
                await connection.execute(
                    text(
                        "SELECT year, id FROM questions WHERE exam_id = :e AND topic_id = :t "
                        "AND status = 'published' ORDER BY year DESC, id DESC OFFSET 60 LIMIT 1"
                    ),
                    {"e": ids.exam_id, "t": ids.topic_id},
                )
            ).one()
            paper_mid = (
                await connection.execute(
                    text(
                        "SELECT year, id FROM exam_papers WHERE exam_id = :e "
                        "AND status = 'published' ORDER BY year DESC, id DESC OFFSET 20 LIMIT 1"
                    ),
                    {"e": ids.exam_id},
                )
            ).one()
            page_ids = list(
                (
                    await connection.execute(
                        text(
                            "SELECT id FROM questions WHERE paper_id = :p ORDER BY question_number LIMIT 20"
                        ),
                        {"p": paper},
                    )
                ).scalars()
            )

            exam = ids.exam_id
            # A shared pool: SSC CGL with SSC CHSL and SSC MTS (all subjects).
            pooled = tuple(
                (
                    await connection.execute(
                        text("SELECT id FROM exams WHERE slug IN ('ssc-chsl', 'ssc-mts')")
                    )
                ).scalars()
            )
            partial = (
                await connection.execute(
                    text(
                        "SELECT id FROM exam_papers WHERE is_partial AND status = 'published' "
                        "ORDER BY id LIMIT 1"
                    )
                )
            ).scalar_one()
            shared = (SharedScope(exam_ids=pooled),)
            scoped = (SharedScope(exam_ids=pooled, subject_ids=(ids.subject_id,)),)
            cases: list[tuple[str, str, Any]] = [
                (
                    "Paper list, first page",
                    "ix_exam_papers_exam_id_year_id",
                    paper_list_query(exam, stage_id=None, year=None, after=None, limit=20),
                ),
                (
                    "Paper list, keyset page 2",
                    "ix_exam_papers_exam_id_year_id",
                    paper_list_query(
                        exam,
                        stage_id=None,
                        year=None,
                        after=(paper_mid.year, paper_mid.id),
                        limit=20,
                    ),
                ),
                (
                    "Full paper, first 20 questions",
                    "uq_questions_paper_id_question_number",
                    paper_questions_query(paper, after_number=None, limit=20),
                ),
                (
                    "Full paper, questions after #40",
                    "uq_questions_paper_id_question_number",
                    paper_questions_query(paper, after_number=40, limit=20),
                ),
                (
                    "Topic-wise PYQs, first page",
                    "ix_questions_pyq_exam_topic",
                    pyq_questions_query(
                        PyqFilter(exam_id=exam, subject_id=ids.subject_id, topic_id=ids.topic_id),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    "Topic-wise PYQs, deep keyset page",
                    "ix_questions_pyq_exam_topic",
                    pyq_questions_query(
                        PyqFilter(exam_id=exam, subject_id=ids.subject_id, topic_id=ids.topic_id),
                        after=(mid.year, mid.id),
                        limit=20,
                    ),
                ),
                (
                    "Topic-wise PYQs, free-preview scope",
                    "ix_questions_pyq_exam_topic",
                    pyq_questions_query(
                        PyqFilter(
                            exam_id=exam,
                            subject_id=ids.subject_id,
                            topic_id=ids.topic_id,
                            free_preview_only=True,
                        ),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    "Subject-wise PYQs, first page",
                    "ix_questions_pyq_exam_subject",
                    pyq_questions_query(
                        PyqFilter(exam_id=exam, subject_id=ids.subject_id), after=None, limit=20
                    ),
                ),
                (
                    "Subject + year",
                    "ix_questions_pyq_exam_subject",
                    pyq_questions_query(
                        PyqFilter(exam_id=exam, subject_id=ids.subject_id, year=2020),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    'Year-wise PYQs ("all 2020 PYQs")',
                    "ix_questions_pyq_exam_year",
                    pyq_questions_query(PyqFilter(exam_id=exam, year=2020), after=None, limit=20),
                ),
                (
                    "Exam-wide PYQs, newest first",
                    "ix_questions_pyq_exam_year",
                    pyq_questions_query(PyqFilter(exam_id=exam), after=None, limit=20),
                ),
                (
                    "Topic-wise PYQs, shared pool of 3 exams",
                    "ix_questions_pyq_exam_topic",
                    pyq_questions_query(
                        PyqFilter(
                            exam_id=exam,
                            shared=shared,
                            subject_id=ids.subject_id,
                            topic_id=ids.topic_id,
                        ),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    "Subject-wise PYQs, pool shared for this subject only",
                    "ix_questions_pyq_exam_subject",
                    pyq_questions_query(
                        PyqFilter(exam_id=exam, shared=scoped, subject_id=ids.subject_id),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    "Topic-wise PYQs, shared pool, free-preview scope",
                    "ix_questions_pyq_exam_topic",
                    pyq_questions_query(
                        PyqFilter(
                            exam_id=exam,
                            shared=shared,
                            subject_id=ids.subject_id,
                            topic_id=ids.topic_id,
                            free_preview_only=True,
                        ),
                        after=None,
                        limit=20,
                    ),
                ),
                (
                    "Partial paper, questions in import order",
                    "uq_questions_paper_id_question_number",
                    paper_questions_query(partial, partial=True, limit=20),
                ),
                (
                    "Translations for a page of 20",
                    "pk_question_translations",
                    select(QuestionTranslation).where(
                        QuestionTranslation.question_id.in_(page_ids)
                    ),
                ),
            ]
            results = []
            for title, expected_index, statement in cases:
                compiled, plan, ms = await _explain(connection, statement)
                uses = expected_index in plan
                results.append((title, expected_index, uses, ms, compiled, plan))
                print(f"{'OK ' if uses else 'NO!'} {ms:8.3f} ms  {title}")
    finally:
        await engine.dispose()
        if not keep:
            drop_database(base_url)
            print(f"dropped {PERF_DB}")

    lines = [
        "# Phases 2a-2b: EXPLAIN (ANALYZE, BUFFERS) for PYQ queries",
        "",
        f"Generated by `scripts/explain_pyq_queries.py` on {datetime.now(UTC):%Y-%m-%d %H:%M} UTC.",
        "",
        "**Environment:** local Docker PostgreSQL 17 (pgvector image) on a developer laptop, "
        "default settings, warm cache (each query runs once before it is measured). "
        "Absolute times are indicative only; the plan shapes and index choices are what matter.",
        "",
        f"**Data:** {counts['exam_papers']:,} papers, {counts['questions']:,} questions, "
        f"{counts['question_translations']:,} translations (questions table incl. indexes: {size}). "
        "Seeded in SQL in "
        f"{seed_seconds:.0f} s. Queries target SSC CGL and its busiest topic.",
        "",
        "| Query | Expected index | Used | Execution time |",
        "|---|---|---|---|",
    ]
    lines += [
        f"| {title} | `{index}` | {'yes' if uses else '**NO**'} | {ms:.3f} ms |"
        for title, index, uses, ms, _, _ in results
    ]
    for title, _, _, _, compiled, plan in results:
        lines += ["", f"## {title}", "", "```sql", compiled.strip(), "```", "", "```", plan, "```"]
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REPORT.relative_to(ROOT)}")
    if not all(uses for _, _, uses, _, _, _ in results):
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep the perf database afterwards")
    args = parser.parse_args()
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(args.keep), loop_factory=loop_factory)


if __name__ == "__main__":
    main()
