# wing-bb/docker/db.Dockerfile — Dedicated isolated SQLite container for Wing B.
#
# Owns and initializes `/db/wing_b.db` (3NF market/SEC/macro domain tables,
# ML training run registry, and point-in-time SQL views) in WAL mode on
# `wing_b_db_data`, and provides direct `sqlite3` CLI inspection:
#   docker compose exec wing-b-db sqlite3 /db/wing_b.db
#
# Build from wing-bb/ as context:
#   docker build -f docker/db.Dockerfile -t dualis-wing-b-db .

FROM alpine:3.20

RUN apk add --no-cache sqlite

COPY db/schema.sql /etc/wing-b-sqlite/schema.sql
COPY common/views.sql /etc/wing-b-sqlite/views.sql
COPY docker/sqlite-entrypoint.sh /usr/local/bin/sqlite-entrypoint.sh

RUN chmod +x /usr/local/bin/sqlite-entrypoint.sh && mkdir -p /db

ENV SQLITE_DB_PATH=/db/wing_b.db

VOLUME ["/db"]

ENTRYPOINT ["/usr/local/bin/sqlite-entrypoint.sh"]
