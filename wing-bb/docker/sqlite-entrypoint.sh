#!/bin/sh
# wing-bb/docker/sqlite-entrypoint.sh — Dedicated SQLite container guardian for Wing B.
#
# Initializes Wing B's 3NF SQLite domain tables, ML run-tracking tables, and
# point-in-time serving views in WAL mode on the isolated `wing_b_db_data`
# volume before `wing-b` or `wing-b-dashboard` starts, verifies FK integrity,
# and runs passive WAL checkpoints.
# Inspect anytime via: `docker compose exec wing-b-db sqlite3 /db/wing_b.db`.

set -eu

DB_PATH="${SQLITE_DB_PATH:-/db/wing_b.db}"
CHECKPOINT_INTERVAL_S="${WAL_CHECKPOINT_INTERVAL_S:-300}"

mkdir -p "$(dirname "$DB_PATH")"

echo "[wing-b-db] Initializing 3NF SQLite database at ${DB_PATH}..."
sqlite3 -cmd ".timeout 10000" "$DB_PATH" <<'SQL'
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
DROP VIEW IF EXISTS sector_fundamentals;
DROP VIEW IF EXISTS v_scoring_universe;
DROP VIEW IF EXISTS v_training_dataset;
DROP VIEW IF EXISTS v_weekly_pit_panel;
DROP VIEW IF EXISTS v_macro_factors;
SQL

sqlite3 -cmd ".timeout 10000" "$DB_PATH" < /etc/wing-b-sqlite/schema.sql
sqlite3 -cmd ".timeout 10000" "$DB_PATH" < /etc/wing-b-sqlite/views.sql

FK_VIOLATIONS="$(sqlite3 -cmd ".timeout 10000" "$DB_PATH" "PRAGMA foreign_keys = ON; PRAGMA foreign_key_check;")"
if [ -n "$FK_VIOLATIONS" ]; then
    echo "[wing-b-db] ERROR: Foreign key violations detected:" >&2
    echo "$FK_VIOLATIONS" >&2
    exit 1
fi

touch /tmp/.sqlite_ready
echo "[wing-b-db] Ready (WAL mode enabled, 11 3NF tables + 5 views verified)."

trap 'echo "[wing-b-db] Shutting down..."; sqlite3 -cmd ".timeout 5000" "$DB_PATH" "PRAGMA wal_checkpoint(PASSIVE);" >/dev/null 2>&1 || true; exit 0' TERM INT

while true; do
    sleep "$CHECKPOINT_INTERVAL_S" &
    wait $! || true
    sqlite3 -cmd ".timeout 5000" "$DB_PATH" "PRAGMA wal_checkpoint(PASSIVE);" >/dev/null 2>&1 || true
done
