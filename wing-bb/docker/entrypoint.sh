#!/bin/sh
# wing-bb/docker/entrypoint.sh — Runs one point-in-time ETL pass on startup,
# then executes the ML scorer on a configurable loop (`SCORE_INTERVAL_S`) and
# publishes signals to `s3://${SIGNALS_BUCKET}/signals/model/...` (or local
# disk when SIGNALS_BUCKET is unset).
#
# Maintains `/tmp/.wing_b_ready` after ETL and each scoring cycle for Docker /
# Ansible post-deployment health verification, and traps SIGTERM/SIGINT for
# fast rolling updates.
set -eu

rm -f /tmp/.wing_b_ready

trap 'echo "[entrypoint] SIGTERM/SIGINT received — shutting down Wing B cleanly"; exit 0' TERM INT

echo "[entrypoint] running ETL..."
python run_etl.py

INTERVAL="${SCORE_INTERVAL_S:-30}"
echo "[entrypoint] scoring every ${INTERVAL}s..."
while true; do
    python run_score.py
    touch /tmp/.wing_b_ready
    sleep "$INTERVAL" &
    wait $! || true
done
