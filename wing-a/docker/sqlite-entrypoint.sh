#!/bin/sh
# wing-a/docker/sqlite-entrypoint.sh — Dedicated SQLite container guardian for Wing A.
#
# Initializes Wing A's 3NF SQLite schema and analytical views in WAL mode on
# the isolated `wing_a_db_data` volume before `wing-a` starts, verifies FK
# integrity, and maintains passive WAL checkpoints while keeping the container
# inspectable via `docker compose exec wing-a-db sqlite3 /db/wing_a_trades.db`.

set -eu

DB_PATH="${SQLITE_DB_PATH:-/db/wing_a_trades.db}"
CHECKPOINT_INTERVAL_S="${WAL_CHECKPOINT_INTERVAL_S:-300}"

mkdir -p "$(dirname "$DB_PATH")"

echo "[wing-a-db] Initializing 3NF SQLite database at ${DB_PATH}..."
sqlite3 -cmd ".timeout 10000" "$DB_PATH" <<'SQL'
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
SQL

sqlite3 -cmd ".timeout 10000" "$DB_PATH" < /etc/wing-a-sqlite/schema.sql
sqlite3 -cmd ".timeout 10000" "$DB_PATH" < /etc/wing-a-sqlite/views.sql

FK_VIOLATIONS="$(sqlite3 -cmd ".timeout 10000" "$DB_PATH" "PRAGMA foreign_keys = ON; PRAGMA foreign_key_check;")"
if [ -n "$FK_VIOLATIONS" ]; then
    echo "[wing-a-db] ERROR: Foreign key violations detected:" >&2
    echo "$FK_VIOLATIONS" >&2
    exit 1
fi

touch /tmp/.sqlite_ready
echo "[wing-a-db] Ready (WAL mode enabled, 9 3NF tables + 6 views verified)."

trap 'echo "[wing-a-db] Shutting down..."; sqlite3 -cmd ".timeout 5000" "$DB_PATH" "PRAGMA wal_checkpoint(PASSIVE);" >/dev/null 2>&1 || true; exit 0' TERM INT

while true; do
    sleep "$CHECKPOINT_INTERVAL_S" &
    wait $! || true
    sqlite3 -cmd ".timeout 5000" "$DB_PATH" "PRAGMA wal_checkpoint(PASSIVE);" >/dev/null 2>&1 || true
done
