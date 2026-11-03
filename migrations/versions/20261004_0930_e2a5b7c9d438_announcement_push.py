"""announcement push

Revision ID: e2a5b7c9d438
Revises: d1f4a6b8c327
Create Date: 2026-10-04 09:30:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Announcements are a second push category (`announcements`, off until a student turns it on) with
their own delivery variant (`announce`). Three check constraints are widened. The downgrade removes
any announcement preferences and deliveries first, because the narrower constraints would refuse
them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2a5b7c9d438"
down_revision: str | None = "d1f4a6b8c327"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREF = "notification_preferences"
DELIVERY = "notification_deliveries"


def _swap(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, sa.text(condition))


def upgrade() -> None:
    _swap(PREF, "ck_notification_preferences_category_valid", "category IN ('exam_events', 'announcements')")
    _swap(DELIVERY, "ck_notification_deliveries_category_valid", "category IN ('exam_events', 'announcements')")
    _swap(
        DELIVERY,
        "ck_notification_deliveries_variant_valid",
        "variant IN ('new', 'changed', 't7', 't1', 'plan', 'announce')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM notification_deliveries WHERE category = 'announcements'")
    op.execute("DELETE FROM notification_preferences WHERE category = 'announcements'")
    _swap(PREF, "ck_notification_preferences_category_valid", "category IN ('exam_events')")
    _swap(DELIVERY, "ck_notification_deliveries_category_valid", "category IN ('exam_events')")
    _swap(
        DELIVERY,
        "ck_notification_deliveries_variant_valid",
        "variant IN ('new', 'changed', 't7', 't1', 'plan')",
    )
