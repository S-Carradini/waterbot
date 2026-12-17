#!/usr/bin/env bash
# Backup-and-restore drill (CCPA §7123(c)(18) business continuity / disaster recovery).
#
# Rehearses recovery on a LOCAL Docker Postgres: dumps the database, restores the dump
# into a new scratch database, checks every table came back with the same number of
# rows and that pgvector search still works, prints how long it took, then deletes
# the scratch copy. The source database is only read.
#
# Usage:  bash application/scripts/restore_drill.sh [container]   (default: waterbot-main-db-1)
#
# The production drill uses Railway's own backups instead (restore a backup into a new
# service, then compare the same counts); see the recovery plan.
set -euo pipefail

CONTAINER="${1:-waterbot-main-db-1}"
SCRATCH="restore_drill_$(date +%s)"

psql_in() { docker exec -i "$CONTAINER" sh -c "psql -v ON_ERROR_STOP=1 -U \"\$POSTGRES_USER\" -At $*"; }
SOURCE=$(docker exec "$CONTAINER" sh -c 'echo "$POSTGRES_DB"')

counts() {  # table|rows for every table in public, sorted
  psql_in "-d $1" <<'SQL'
SELECT format('SELECT %L || ''|'' || count(*) FROM public.%I', tablename, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename \gexec
SQL
}

indexes() { psql_in "-d $1 -c \"SELECT indexname FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1\""; }

cleanup() {
  psql_in "-d postgres -q -c 'DROP DATABASE IF EXISTS $SCRATCH'" >/dev/null 2>&1 || true
  docker exec "$CONTAINER" sh -c "rm -f /tmp/$SCRATCH.dump" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "Source database: $SOURCE (container $CONTAINER)"
START=$(date +%s)

echo "1/4 Backing up..."
docker exec "$CONTAINER" sh -c "pg_dump -U \"\$POSTGRES_USER\" -Fc \"\$POSTGRES_DB\" > /tmp/$SCRATCH.dump"
SIZE=$(docker exec "$CONTAINER" sh -c "du -h /tmp/$SCRATCH.dump | cut -f1")

echo "2/4 Restoring into scratch database $SCRATCH..."
psql_in "-d postgres -q -c 'CREATE DATABASE $SCRATCH'"
# The pgvector search index needs more than Postgres' default 64 MB of maintenance memory to
# rebuild (found by this drill: 65 MB for 32k chunks). Without this the data comes back but
# the index does not.
docker exec -e PGOPTIONS="-c maintenance_work_mem=512MB" "$CONTAINER" \
  sh -c "pg_restore -U \"\$POSTGRES_USER\" -d $SCRATCH --no-owner --exit-on-error /tmp/$SCRATCH.dump"
END=$(date +%s)

echo "3/4 Comparing row counts and indexes..."
BEFORE=$(counts "$SOURCE")
AFTER=$(counts "$SCRATCH")
echo "$AFTER" | sed 's/^/    /'
if [ "$BEFORE" != "$AFTER" ]; then
  echo "FAIL: row counts differ after restore"; diff <(echo "$BEFORE") <(echo "$AFTER") || true; exit 1
fi

if [ "$(indexes "$SOURCE")" != "$(indexes "$SCRATCH")" ]; then
  echo "FAIL: indexes differ after restore"; diff <(indexes "$SOURCE") <(indexes "$SCRATCH") || true; exit 1
fi
echo "    $(indexes "$SCRATCH" | wc -l | tr -d ' ') indexes match"

echo "4/4 Checking document search works on the restored copy..."
if echo "$AFTER" | grep -q '^rag_chunks|'; then
  NEAREST=$(psql_in "-d $SCRATCH" <<'SQL'
SELECT count(*) FROM (
  SELECT id FROM rag_chunks
  ORDER BY embedding <=> (SELECT embedding FROM rag_chunks WHERE embedding IS NOT NULL LIMIT 1)
  LIMIT 5) t;
SQL
)
  [ "$NEAREST" = "5" ] || { echo "FAIL: vector search returned $NEAREST rows"; exit 1; }
fi

echo "PASS: restored $(echo "$AFTER" | wc -l | tr -d ' ') tables, backup size $SIZE, backup+restore took $((END - START)) s"
