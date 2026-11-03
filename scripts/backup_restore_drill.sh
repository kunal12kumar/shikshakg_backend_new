#!/usr/bin/env bash
# Backup and restore drill (phase 21). Proves a backup of the database can really be restored,
# and that the restored copy matches the original. Safe to run any time: it only READS the
# source database, and restores into a scratch database that it drops at the end.
#
#   scripts/backup_restore_drill.sh [db-container] [db-user] [source-db]
#
# Defaults match docker-compose.yml. For a real environment, run the same four steps with
# the managed database's own tools (see docs/RUNBOOK.md): dump, create a scratch database,
# restore, compare. A backup that has never been restored is not a backup.
set -euo pipefail
export MSYS_NO_PATHCONV=1  # Git Bash on Windows must not rewrite /tmp paths passed to docker

CONTAINER="${1:-shikshag-db-1}"
USER_NAME="${2:-shikshag}"
SOURCE="${3:-shikshag}"
SCRATCH="restore_drill_$(date +%Y%m%d_%H%M%S)"
DUMP="/tmp/${SCRATCH}.dump"

psql_in() { docker exec "$CONTAINER" psql -U "$USER_NAME" -v ON_ERROR_STOP=1 -qtAX "$@"; }

counts() {  # "table count" for every user table, in a stable order
  psql_in -d "$1" -c "
    SELECT format('%I.%I', schemaname, relname) || ' ' ||
           (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', schemaname, relname), false, true, '')))[1]::text
      FROM pg_stat_user_tables ORDER BY 1"
}

cleanup() {
  docker exec "$CONTAINER" rm -f "$DUMP" >/dev/null 2>&1 || true
  psql_in -d postgres -c "DROP DATABASE IF EXISTS ${SCRATCH}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "1/4 dump  ${SOURCE} (custom format, consistent snapshot)"
started=$(date +%s)
docker exec "$CONTAINER" pg_dump -U "$USER_NAME" -Fc -f "$DUMP" "$SOURCE"
size=$(docker exec "$CONTAINER" stat -c %s "$DUMP")
echo "    ${size} bytes in $(( $(date +%s) - started ))s"

echo "2/4 create scratch database ${SCRATCH}"
psql_in -d postgres -c "CREATE DATABASE ${SCRATCH}"

echo "3/4 restore"
started=$(date +%s)
docker exec "$CONTAINER" pg_restore -U "$USER_NAME" -d "$SCRATCH" --no-owner --exit-on-error "$DUMP"
echo "    restored in $(( $(date +%s) - started ))s"

echo "4/4 compare row counts, migration version and extensions"
before=$(counts "$SOURCE")
after=$(counts "$SCRATCH")
tables=$(echo "$before" | wc -l)
if [ "$before" != "$after" ]; then
  echo "MISMATCH between source and restored copy:" >&2
  diff <(echo "$before") <(echo "$after") >&2 || true
  exit 1
fi
version_before=$(psql_in -d "$SOURCE" -c "SELECT version_num FROM alembic_version")
version_after=$(psql_in -d "$SCRATCH" -c "SELECT version_num FROM alembic_version")
[ "$version_before" = "$version_after" ] || { echo "alembic version differs" >&2; exit 1; }
ext_before=$(psql_in -d "$SOURCE" -c "SELECT extname FROM pg_extension ORDER BY 1")
ext_after=$(psql_in -d "$SCRATCH" -c "SELECT extname FROM pg_extension ORDER BY 1")
[ "$ext_before" = "$ext_after" ] || { echo "extensions differ" >&2; exit 1; }
rows=$(echo "$before" | awk '{s += $2} END {print s}')
echo "OK: ${tables} tables, ${rows} rows identical; migration ${version_after}; extensions: $(echo "$ext_after" | tr '\n' ' ')"
