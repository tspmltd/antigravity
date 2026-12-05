#!/usr/bin/env bash
# Stop WOBIMM5_HONEST. Does not touch LIVE or MM4.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$DIR/data/dryrun_wobimm5_honest.pid"
STOP_FLAG="$DIR/data/WOBIMM5_HONEST_DRYRUN_STOP.flag"
NEEDLE='antigravity\.quant_pipeline\.run_dryrun_wobimm5_honest([[:space:]]|$)'
touch "$STOP_FLAG"
if [[ -f "$PID_FILE" ]]; then
  PID="$(cat "$PID_FILE" || true)"
  if [[ -n "${PID:-}" ]] && ps -p "$PID" >/dev/null 2>&1; then
    echo "Stopping WOBIMM5_HONEST pid=$PID"
    kill "$PID" 2>/dev/null || true
    sleep 1
    kill -9 "$PID" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
fi
pkill -f "python.*-m ${NEEDLE}" 2>/dev/null || true
echo "WOBIMM5_HONEST stopped"
