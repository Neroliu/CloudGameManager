#!/bin/sh
# CloudGameManager Container Entrypoint & Self-Update Supervisor (tini-compatible)
set -eu

BUILTIN_APP_DIR="${APP_DIR:-/app}"
DATA_DIR="${CGM_DATA_DIR:-/app/data}"
mkdir -p "$DATA_DIR/manager/self_update" "$DATA_DIR/logs/jobs" "$DATA_DIR/games" "$DATA_DIR/browser/profiles" "$DATA_DIR/run"

export CGM_SUPERVISED=1
export CGM_BUILTIN_APP_DIR="$BUILTIN_APP_DIR"

STOP_REQUESTED=0
CHILD_PID=""

handle_signal() {
    STOP_REQUESTED=1
    if [ -n "$CHILD_PID" ]; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
    fi
}

trap handle_signal TERM INT

resolve_overlay() {
    python - "$DATA_DIR/manager/self_update/active.json" "$DATA_DIR/manager/self_update" <<'PY'
import json, os, sys
marker_path, base_dir = sys.argv[1], sys.argv[2]
try:
    with open(marker_path, encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    sys.exit(1)
if not isinstance(data, dict) or not data.get("enabled"):
    sys.exit(1)
repo_dir = data.get("repo_dir") or os.path.join(base_dir, "repo")
site_dir = data.get("site_packages") or os.path.join(base_dir, "site-packages")
if os.path.isfile(os.path.join(repo_dir, "main.py")):
    print(repo_dir)
    print(site_dir)
    sys.exit(0)
sys.exit(1)
PY
}

disable_overlay_on_crash() {
    CRASH_RC="$1"
    python - "$DATA_DIR/manager/self_update/active.json" "$CRASH_RC" <<'PY'
import datetime, json, os, sys
marker_path, rc = sys.argv[1], sys.argv[2]
try:
    with open(marker_path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        data = {}
except Exception:
    data = {}
data["enabled"] = False
data["rollback_reason"] = f"overlay crashed within 10s of startup (exit={rc}); auto-reverted to built-in image"
data["rolled_back_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
tmp = marker_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
os.replace(tmp, marker_path)
PY
}

BASE_PYTHONPATH="${PYTHONPATH:-}"

while [ "$STOP_REQUESTED" = "0" ]; do
    USING_OVERLAY=0
    TARGET_APP="$BUILTIN_APP_DIR"
    EFFECTIVE_PYTHONPATH="$BASE_PYTHONPATH"

    if OVERLAY_INFO="$(resolve_overlay 2>/dev/null)"; then
        OVERLAY_REPO="$(printf '%s\n' "$OVERLAY_INFO" | sed -n '1p')"
        OVERLAY_SITE="$(printf '%s\n' "$OVERLAY_INFO" | sed -n '2p')"
        if [ -n "$OVERLAY_REPO" ] && [ -f "$OVERLAY_REPO/main.py" ]; then
            USING_OVERLAY=1
            TARGET_APP="$OVERLAY_REPO"
            if [ -d "$OVERLAY_SITE" ]; then
                EFFECTIVE_PYTHONPATH="${OVERLAY_SITE}${BASE_PYTHONPATH:+:$BASE_PYTHONPATH}"
            fi
        fi
    fi

    START_TS="$(date +%s)"
    cd "$TARGET_APP"

    if [ "$USING_OVERLAY" = "1" ]; then
        echo "[entrypoint] Starting CloudGameManager from self-update overlay ($TARGET_APP) on ${CGM_HOST:-0.0.0.0}:${CGM_PORT:-5070}..."
        CGM_RUNNING_FROM_OVERLAY=1 PYTHONPATH="$EFFECTIVE_PYTHONPATH" \
            python "$TARGET_APP/main.py" --host "${CGM_HOST:-0.0.0.0}" --port "${CGM_PORT:-5070}" --data-dir "$DATA_DIR" &
    else
        echo "[entrypoint] Starting CloudGameManager (built-in $TARGET_APP) on ${CGM_HOST:-0.0.0.0}:${CGM_PORT:-5070} (data=${DATA_DIR})..."
        CGM_RUNNING_FROM_OVERLAY=0 PYTHONPATH="$BASE_PYTHONPATH" \
            python "$TARGET_APP/main.py" --host "${CGM_HOST:-0.0.0.0}" --port "${CGM_PORT:-5070}" --data-dir "$DATA_DIR" &
    fi
    CHILD_PID=$!

    set +e
    wait "$CHILD_PID"
    RC=$?
    set -e

    if [ "$STOP_REQUESTED" = "1" ]; then
        trap '' TERM INT
        if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
            echo "[entrypoint] Waiting for CloudGameManager (pid=$CHILD_PID) to complete graceful shutdown..."
            wait "$CHILD_PID" 2>/dev/null || true
        fi
        CHILD_PID=""
        echo "[entrypoint] Shutdown signal received; exiting cleanly."
        exit 0
    fi
    CHILD_PID=""

    if [ "$RC" -eq 42 ]; then
        echo "[entrypoint] Graceful restart requested (exit=42); relaunching..."
        continue
    fi

    ELAPSED=$(( $(date +%s) - START_TS ))
    if [ "$USING_OVERLAY" = "1" ] && [ "$RC" -ne 0 ] && [ "$ELAPSED" -lt 10 ]; then
        echo "[entrypoint] WARNING: Self-update overlay crashed after ${ELAPSED}s (exit=$RC); disabling overlay and rolling back to built-in image..." >&2
        disable_overlay_on_crash "$RC"
        continue
    fi

    echo "[entrypoint] CloudGameManager exited with code $RC."
    exit "$RC"
done
