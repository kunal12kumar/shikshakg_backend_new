"""Inspect PostgreSQL integrity errors so services can turn constraint violations the database
enforced into precise API errors (409 for a duplicate slug, and so on)."""

from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError

UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
CHECK_VIOLATION = "23514"
EXCLUSION_VIOLATION = "23P01"  # an EXCLUDE constraint (e.g. overlapping product prices)


@dataclass(frozen=True, slots=True)
class Violation:
    sqlstate: str | None
    constraint: str | None


def violation(exc: IntegrityError) -> Violation:
    orig = exc.orig
    diag = getattr(orig, "diag", None)
    return Violation(
        sqlstate=getattr(orig, "sqlstate", None),
        constraint=getattr(diag, "constraint_name", None),
    )
