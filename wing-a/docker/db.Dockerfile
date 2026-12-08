# wing-a/docker/db.Dockerfile — Dedicated isolated SQLite container for Wing A.
#
# Owns and initializes `/db/wing_a_trades.db` (3NF trade history, orders,
# slices, positions, PnL snapshots, and circuit-breaker events) in WAL mode on
# `wing_a_db_data`, and provides direct `sqlite3` CLI inspection:
#   docker compose exec wing-a-db sqlite3 /db/wing_a_trades.db
#
# Build from wing-a/ as context:
#   docker build -f docker/db.Dockerfile -t dualis-wing-a-db .

FROM alpine:3.20

RUN apk add --no-cache sqlite

COPY db/schema.sql /etc/wing-a-sqlite/schema.sql
COPY db/views.sql /etc/wing-a-sqlite/views.sql
COPY docker/sqlite-entrypoint.sh /usr/local/bin/sqlite-entrypoint.sh

RUN chmod +x /usr/local/bin/sqlite-entrypoint.sh && mkdir -p /db

ENV SQLITE_DB_PATH=/db/wing_a_trades.db

VOLUME ["/db"]

ENTRYPOINT ["/usr/local/bin/sqlite-entrypoint.sh"]
