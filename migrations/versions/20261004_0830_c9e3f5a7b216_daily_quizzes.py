"""daily quizzes

Revision ID: c9e3f5a7b216
Revises: b8d2e4f6a105
Create Date: 2026-10-04 08:30:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

One new table; nothing existing is touched, so the downgrade simply drops it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e3f5a7b216"
down_revision: str | None = "b8d2e4f6a105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "daily_quizzes",
        sa.Column("exam_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("test_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_daily_quizzes_created_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["exam_id"], ["exams.id"], name=op.f("fk_daily_quizzes_exam_id_exams"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["test_id"], ["tests.id"], name=op.f("fk_daily_quizzes_test_id_tests"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("exam_id", "day", name=op.f("pk_daily_quizzes")),
        sa.UniqueConstraint("test_id", name=op.f("uq_daily_quizzes_test_id")),
    )


def downgrade() -> None:
    op.drop_table("daily_quizzes")
