"""SQL snippets shared by Alembic migrations. Kept here so every migration uses the same
definitions instead of copy-pasting them."""

SET_UPDATED_AT_FUNCTION = """
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;
"""

DROP_SET_UPDATED_AT_FUNCTION = "DROP FUNCTION IF EXISTS set_updated_at();"


def create_updated_at_trigger_sql(table: str) -> str:
    """Attach the shared trigger to a table that has an `updated_at` column."""
    return (
        f"CREATE TRIGGER trg_{table}_set_updated_at BEFORE UPDATE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION set_updated_at();"
    )


def drop_updated_at_trigger_sql(table: str) -> str:
    return f"DROP TRIGGER IF EXISTS trg_{table}_set_updated_at ON {table};"
