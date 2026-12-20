#!/usr/bin/env python3
"""Daily scheduler for wb-backup.

Runs `wbbackup.py backup --tier <tier>` once per local day at the time declared
in manifest.json. If the sandbox was offline at that time, the missed run is
caught up on the next scheduler tick.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST_PATH = HERE / "manifest.json"
BACKUP_SCRIPT = HERE / "wbbackup.py"
STATE_PATH = Path("/workspace/backup/scheduler-state.json")
RETRY_SECONDS = 1800


def load_manifest() -> dict:
    with MANIFEST_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def get_timezone(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - fall back to China Standard Time
        return timezone(timedelta(hours=8))


def load_state() -> dict:
    try:
        with STATE_PATH.open(encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


def log(message: str, tz) -> None:
    stamp = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[wb-backup] {stamp} {message}", flush=True)


def run_backup(tier: str) -> int:
    result = subprocess.run(
        [sys.executable, str(BACKUP_SCRIPT), "--manifest", str(MANIFEST_PATH), "backup", "--tier", tier]
    )
    return result.returncode


def main() -> int:
    manifest = load_manifest()
    schedule = manifest.get("schedule", {})
    tz = get_timezone(schedule.get("timezone", "Asia/Shanghai"))
    hour, minute = (int(part) for part in schedule.get("time", "03:30").split(":", 1))
    tier = schedule.get("tier", "easy")

    log(f"scheduler started (daily {hour:02d}:{minute:02d}, tier={tier})", tz)
    while True:
        now = datetime.now(tz)
        today = now.date().isoformat()
        state = load_state()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= target and state.get("last_success_date") != today:
            last_attempt = float(state.get("last_attempt_epoch", 0) or 0)
            if time.time() - last_attempt >= RETRY_SECONDS:
                log(f"starting daily backup for {today}", tz)
                state["last_attempt_epoch"] = time.time()
                state["last_attempt_at"] = now.isoformat()
                save_state(state)
                rc = run_backup(tier)
                state = load_state()
                if rc == 0:
                    state["last_success_date"] = today
                    state["last_success_at"] = datetime.now(tz).isoformat()
                    state["last_error"] = None
                    log(f"daily backup succeeded for {today}", tz)
                else:
                    state["last_error"] = f"backup exited with code {rc}"
                    log(f"daily backup failed for {today}: {state['last_error']}", tz)
                save_state(state)
        time.sleep(30)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
