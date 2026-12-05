#!/usr/bin/env bash
# Hourly HONEST Discord (1h + since 00:00 JST). Does not touch LIVE.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
LOG_FILE="$DIR/logs/hourly_honest_reporter.log"
PID_FILE="$DIR/data/hourly_honest_reporter.pid"
NEEDLE='antigravity\.quant_pipeline\.hourly_honest_reporter([[:space:]]|$)'
mkdir -p "$DIR/logs" "$DIR/data"
if [[ -f "$PID_FILE" ]]; then
  OLD="$(cat "$PID_FILE" || true)"
  if [[ -n "${OLD:-}" ]] && ps -p "$OLD" >/dev/null 2>&1; then
    echo "Stopping existing hourly_honest_reporter pid=$OLD"
    kill "$OLD" 2>/dev/null || true
    sleep 1
  fi
fi
pkill -f "python.*-m ${NEEDLE}" || true
sleep 1
export PYTHONPATH="$DIR"
export ENABLE_REAL_TRADING=false
nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.hourly_honest_reporter \
  >> "$LOG_FILE" 2>&1 &
PID=$!
disown "$PID" || true
echo "$PID" > "$PID_FILE"
sleep 2
if ! ps -p "$PID" >/dev/null 2>&1; then
  echo "ERROR: hourly_honest_reporter died. See $LOG_FILE" >&2
  tail -n 20 "$LOG_FILE" >&2 || true
  exit 1
fi
echo "HONEST hourly reporter started pid=$PID"
echo "log: $LOG_FILE"
