"""ai tutor

Revision ID: b5d8e0f2a374
Revises: a4c7d9e1f263
Create Date: 2026-10-04 14:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Two new tables; nothing existing is touched, so the downgrade simply drops them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.migration_helpers import create_updated_at_trigger_sql, drop_updated_at_trigger_sql

revision: str = "b5d8e0f2a374"
down_revision: str | None = "a4c7d9e1f263"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_tutor_sessions",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("exam_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=80), nullable=False),
        sa.Column("message_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("blocked_replies", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("char_length(title) > 0", name=op.f("ck_ai_tutor_sessions_title_present")),
        sa.CheckConstraint(
            "message_count >= 0 AND blocked_replies >= 0", name=op.f("ck_ai_tutor_sessions_counts_valid")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_ai_tutor_sessions_user_id_users"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["exam_id"], ["exams.id"], name=op.f("fk_ai_tutor_sessions_exam_id_exams"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"], ["users.id"], name=op.f("fk_ai_tutor_sessions_reviewed_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_tutor_sessions")),
    )
    op.create_index("ix_ai_tutor_sessions_user_id_id", "ai_tutor_sessions", ["user_id", sa.text("id DESC")], unique=False)
    op.create_index(
        "ix_ai_tutor_sessions_flagged",
        "ai_tutor_sessions",
        [sa.text("id DESC")],
        unique=False,
        postgresql_where=sa.text("blocked_replies > 0"),
    )
    op.execute(create_updated_at_trigger_sql("ai_tutor_sessions"))

    op.create_table(
        "ai_tutor_messages",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=7), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("was_helpful", sa.Boolean(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("model", sa.String(length=80), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("role IN ('student', 'tutor')", name=op.f("ck_ai_tutor_messages_role_valid")),
        sa.CheckConstraint("char_length(text) BETWEEN 1 AND 4000", name=op.f("ck_ai_tutor_messages_text_length")),
        sa.CheckConstraint(
            "was_helpful IS NULL OR role = 'tutor'", name=op.f("ck_ai_tutor_messages_feedback_on_tutor_only")
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["ai_tutor_sessions.id"],
            name=op.f("fk_ai_tutor_messages_session_id_ai_tutor_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_tutor_messages")),
    )
    op.create_index("ix_ai_tutor_messages_session_id_id", "ai_tutor_messages", ["session_id", "id"], unique=False)
    op.create_index(
        "uq_ai_tutor_messages_session_key",
        "ai_tutor_messages",
        ["session_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_ai_tutor_messages_thumbs_down",
        "ai_tutor_messages",
        ["session_id"],
        unique=False,
        postgresql_where=sa.text("was_helpful = false"),
    )


def downgrade() -> None:
    op.drop_index("ix_ai_tutor_messages_thumbs_down", table_name="ai_tutor_messages", postgresql_where=sa.text("was_helpful = false"))
    op.drop_index("uq_ai_tutor_messages_session_key", table_name="ai_tutor_messages", postgresql_where=sa.text("idempotency_key IS NOT NULL"))
    op.drop_index("ix_ai_tutor_messages_session_id_id", table_name="ai_tutor_messages")
    op.drop_table("ai_tutor_messages")
    op.execute(drop_updated_at_trigger_sql("ai_tutor_sessions"))
    op.drop_index("ix_ai_tutor_sessions_flagged", table_name="ai_tutor_sessions", postgresql_where=sa.text("blocked_replies > 0"))
    op.drop_index("ix_ai_tutor_sessions_user_id_id", table_name="ai_tutor_sessions")
    op.drop_table("ai_tutor_sessions")
