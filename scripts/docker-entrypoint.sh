#!/bin/sh
# CloudGameManager Container Entrypoint
set -eu

cd "${APP_DIR:-/app}"

DATA_DIR="${CGM_DATA_DIR:-/app/data}"
mkdir -p "$DATA_DIR/manager" "$DATA_DIR/logs/jobs" "$DATA_DIR/games" "$DATA_DIR/browser/profiles" "$DATA_DIR/run"

echo "[entrypoint] Starting CloudGameManager on ${CGM_HOST:-0.0.0.0}:${CGM_PORT:-5070} (data=${DATA_DIR})..."
exec python main.py --host "${CGM_HOST:-0.0.0.0}" --port "${CGM_PORT:-5070}" --data-dir "$DATA_DIR"
