"""refund rejected state

Revision ID: a7f3c1d9e204
Revises: 03324b4538f9
Create Date: 2026-10-04 04:30:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

A staff refusal used to be stored as `failed`, the same state as a Razorpay error. It now has its
own state. Existing refusals are told apart from gateway failures by `processed_by`: only the
reject route set it on a failed refund (the gateway-failure path leaves it empty).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7f3c1d9e204"
down_revision: str | None = "03324b4538f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "status IN ('requested', 'processing', 'processed', 'failed')"
NEW = "status IN ('requested', 'processing', 'processed', 'failed', 'rejected')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_refunds_status_valid"), "refunds", type_="check")
    op.create_check_constraint(op.f("ck_refunds_status_valid"), "refunds", sa.text(NEW))
    op.execute("UPDATE refunds SET status = 'rejected' WHERE status = 'failed' AND processed_by IS NOT NULL")


def downgrade() -> None:
    op.execute("UPDATE refunds SET status = 'failed' WHERE status = 'rejected'")
    op.drop_constraint(op.f("ck_refunds_status_valid"), "refunds", type_="check")
    op.create_check_constraint(op.f("ck_refunds_status_valid"), "refunds", sa.text(OLD))
