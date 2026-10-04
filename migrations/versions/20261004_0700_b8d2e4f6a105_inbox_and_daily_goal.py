"""inbox and daily goal

Revision ID: b8d2e4f6a105
Revises: a7f3c1d9e204
Create Date: 2026-10-04 07:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Two new tables, nothing existing is touched, so there is nothing to backfill and the downgrade
simply drops them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.migration_helpers import create_updated_at_trigger_sql, drop_updated_at_trigger_sql

revision: str = "b8d2e4f6a105"
down_revision: str | None = "a7f3c1d9e204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_inbox",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("body", sa.String(length=500), nullable=False),
        sa.Column("deep_link", sa.String(length=500), nullable=True),
        sa.Column("dedupe_key", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "category IN ('exam_events', 'announcement', 'general')",
            name=op.f("ck_notification_inbox_category_valid"),
        ),
        sa.CheckConstraint(
            "deep_link IS NULL OR (deep_link LIKE '/%' AND deep_link NOT LIKE '//%')",
            name=op.f("ck_notification_inbox_deep_link_in_app"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_notification_inbox_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_inbox")),
        sa.UniqueConstraint(
            "user_id", "dedupe_key", name=op.f("uq_notification_inbox_user_id_dedupe_key")
        ),
    )
    op.create_index(
        "ix_notification_inbox_user_id_id",
        "notification_inbox",
        ["user_id", sa.text("id DESC")],
        unique=False,
    )
    op.create_index(
        "ix_notification_inbox_user_id_unread",
        "notification_inbox",
        ["user_id"],
        unique=False,
        postgresql_where=sa.text("read_at IS NULL"),
    )
    op.create_table(
        "user_daily_goals",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("target", sa.SmallInteger(), nullable=False),
        sa.Column("unit", sa.String(length=10), server_default=sa.text("'questions'"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("target BETWEEN 1 AND 500", name=op.f("ck_user_daily_goals_target_range")),
        sa.CheckConstraint("unit IN ('questions')", name=op.f("ck_user_daily_goals_unit_valid")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_daily_goals_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_daily_goals")),
    )
    op.execute(create_updated_at_trigger_sql("user_daily_goals"))


def downgrade() -> None:
    op.execute(drop_updated_at_trigger_sql("user_daily_goals"))
    op.drop_table("user_daily_goals")
    op.drop_index(
        "ix_notification_inbox_user_id_unread",
        table_name="notification_inbox",
        postgresql_where=sa.text("read_at IS NULL"),
    )
    op.drop_index("ix_notification_inbox_user_id_id", table_name="notification_inbox")
    op.drop_table("notification_inbox")
