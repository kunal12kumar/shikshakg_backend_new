"""product contents: a product lists the exact courses, test series and PYQs it grants

Revision ID: e8a1b3c5d7f9
Revises: d7f0a2b4c596
Create Date: 2026-10-22 12:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed · working downgrade · no data loss on upgrade.

* `PYQ_ACCESS` becomes a third entitlement type and `PYQ` a product type.
* A product may now hold many components (one per course / series / PYQ), so the unique key on
  `product_components` and on `entitlements.source_order_item_id` widens from (…, type) to
  (…, type, course_id, test_series_id), with NULLs compared as equal.
* Every existing row still satisfies the new rules, so nothing is rewritten.
The downgrade refuses to run while PYQ rows or multi-component products exist (it would have to
delete data); it fails on the constraint instead of dropping anything silently.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a1b3c5d7f9"
down_revision: str | None = "d7f0a2b4c596"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_TYPES = "'COURSE_ACCESS', 'TEST_SERIES_ACCESS'"
_NEW_TYPES = "'COURSE_ACCESS', 'TEST_SERIES_ACCESS', 'PYQ_ACCESS'"
_OLD_SCOPE = (
    "(entitlement_type = 'COURSE_ACCESS' AND test_series_id IS NULL) OR "
    "(entitlement_type = 'TEST_SERIES_ACCESS' AND course_id IS NULL)"
)
_NEW_SCOPE = (
    _OLD_SCOPE
    + " OR (entitlement_type = 'PYQ_ACCESS' AND course_id IS NULL AND test_series_id IS NULL)"
)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_products_product_type_valid"), "products", type_="check")
    op.create_check_constraint(
        op.f("ck_products_product_type_valid"),
        "products",
        "product_type IN ('COURSE', 'TEST_SERIES', 'PYQ', 'COMBO')",
    )

    op.drop_constraint(
        op.f("ck_product_components_entitlement_type_valid"), "product_components", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_product_components_entitlement_type_valid"),
        "product_components",
        f"entitlement_type IN ({_NEW_TYPES})",
    )
    op.drop_constraint(
        op.f("ck_product_components_scope_matches_type"), "product_components", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_product_components_scope_matches_type"), "product_components", _NEW_SCOPE
    )
    op.drop_constraint(
        op.f("uq_product_components_product_id_entitlement_type"),
        "product_components",
        type_="unique",
    )
    op.create_index(
        "uq_product_components_product_id_scope",
        "product_components",
        ["product_id", "entitlement_type", "course_id", "test_series_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )

    op.drop_constraint(
        op.f("ck_entitlements_entitlement_type_valid"), "entitlements", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_entitlements_entitlement_type_valid"),
        "entitlements",
        f"entitlement_type IN ({_NEW_TYPES})",
    )
    op.drop_constraint(
        op.f("uq_entitlements_source_order_item_id_entitlement_type"),
        "entitlements",
        type_="unique",
    )
    op.create_index(
        "uq_entitlements_source_order_item_id_scope",
        "entitlements",
        ["source_order_item_id", "entitlement_type", "course_id", "test_series_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
        postgresql_where=sa.text("source_order_item_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_entitlements_source_order_item_id_scope", table_name="entitlements")
    op.create_unique_constraint(
        "uq_entitlements_source_order_item_id_entitlement_type",
        "entitlements",
        ["source_order_item_id", "entitlement_type"],
    )
    op.drop_constraint(
        op.f("ck_entitlements_entitlement_type_valid"), "entitlements", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_entitlements_entitlement_type_valid"),
        "entitlements",
        f"entitlement_type IN ({_OLD_TYPES})",
    )

    op.drop_index("uq_product_components_product_id_scope", table_name="product_components")
    op.create_unique_constraint(
        "uq_product_components_product_id_entitlement_type",
        "product_components",
        ["product_id", "entitlement_type"],
    )
    op.drop_constraint(
        op.f("ck_product_components_scope_matches_type"), "product_components", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_product_components_scope_matches_type"), "product_components", _OLD_SCOPE
    )
    op.drop_constraint(
        op.f("ck_product_components_entitlement_type_valid"), "product_components", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_product_components_entitlement_type_valid"),
        "product_components",
        f"entitlement_type IN ({_OLD_TYPES})",
    )

    op.drop_constraint(op.f("ck_products_product_type_valid"), "products", type_="check")
    op.create_check_constraint(
        op.f("ck_products_product_type_valid"),
        "products",
        "product_type IN ('COURSE', 'TEST_SERIES', 'COMBO')",
    )
