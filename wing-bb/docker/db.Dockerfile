# wing-bb/docker/db.Dockerfile — Wing B's isolated 3NF analytics database.
#
# Runs PostgreSQL 16 on Alpine and pre-loads Wing B's 3NF domain tables,
# model-run tracking tables, indexes, and point-in-time serving views on
# initial volume creation.
#
# Build from wing-bb/ as context:
#   docker build -f docker/db.Dockerfile -t dualis-wing-b-db .

FROM postgres:16-alpine

COPY db/init.sql /docker-entrypoint-initdb.d/01_init.sql

EXPOSE 5432
