"""quiz from a student's notes or PDF

Revision ID: c6e9f1a3b485
Revises: b5d8e0f2a374
Create Date: 2026-10-04 16:30:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Three check constraints each gain one allowed value: `questions.source_type` USER_NOTES,
`tests.test_type` AI_FROM_SOURCE and `ai_generation_runs.mode` source. No column or table changes.
Each constraint is dropped and re-added NOT VALID, then validated, so the table is not held under
a long lock while its rows are re-checked (new rows are checked at once).

Downgrade is refused while any row uses a new value: those rows are a student's data and are not
deleted by a migration. Remove them first (or keep the new schema).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c6e9f1a3b485"
down_revision: str | None = "b5d8e0f2a374"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_QUESTION_TYPES = ("PYQ", "AI_GENERATED", "ADMIN_CREATED")
_TEST_TYPES = (
    "PYQ_FULL_PAPER",
    "PYQ_SUBJECT",
    "PYQ_TOPIC",
    "AI_TOPIC",
    "AI_FULL_EXAM",
    "AI_ADAPTIVE",
    "MISTAKE_PRACTICE",
    "MIXED",
)
_RUN_MODES = ("topic", "full_exam", "bank_fill", "eval")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _swap(table: str, name: str, column: str, values: Sequence[str]) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({_in(column, values)}) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    _swap("questions", "ck_questions_source_type_valid", "source_type", (*_QUESTION_TYPES, "USER_NOTES"))
    _swap("tests", "ck_tests_test_type_valid", "test_type", (*_TEST_TYPES, "AI_FROM_SOURCE"))
    _swap("ai_generation_runs", "ck_ai_generation_runs_mode_valid", "mode", (*_RUN_MODES, "source"))


def downgrade() -> None:
    conn = op.get_bind()
    for table, column, value in (
        ("questions", "source_type", "USER_NOTES"),
        ("tests", "test_type", "AI_FROM_SOURCE"),
        ("ai_generation_runs", "mode", "source"),
    ):
        if conn.exec_driver_sql(f"SELECT 1 FROM {table} WHERE {column} = '{value}' LIMIT 1").first():
            raise RuntimeError(
                f"Cannot downgrade: {table} has rows with {column} = '{value}' (a student's own "
                "quiz). Delete them first."
            )
    _swap("ai_generation_runs", "ck_ai_generation_runs_mode_valid", "mode", _RUN_MODES)
    _swap("tests", "ck_tests_test_type_valid", "test_type", _TEST_TYPES)
    _swap("questions", "ck_questions_source_type_valid", "source_type", _QUESTION_TYPES)
