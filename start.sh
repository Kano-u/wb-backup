#!/usr/bin/env bash
# Start the wb-backup daily scheduler once (idempotent, safe to call from boot.sh).
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="${BACKUP_RUNTIME_DIR:-/workspace/backup}"
PIDFILE="$RUNTIME_DIR/scheduler.pid"
LOGFILE="$RUNTIME_DIR/scheduler.log"

mkdir -p "$RUNTIME_DIR"
if [[ -f "$PIDFILE" ]]; then
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    exit 0
  fi
fi

nohup python3 "$APP_DIR/scheduler.py" >>"$LOGFILE" 2>&1 </dev/null &
echo $! >"$PIDFILE"
