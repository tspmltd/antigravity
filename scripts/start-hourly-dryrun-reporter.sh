#!/usr/bin/env bash
set -euo pipefail

DIR="/home/azureuser/antigravity"
cd "$DIR"

LOG_FILE="$DIR/logs/hourly_dryrun_reporter.log"
PID_FILE="$DIR/data/hourly_dryrun_reporter.pid"

mkdir -p "$DIR/logs" "$DIR/data"

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" || true)"
  if [[ -n "${OLD_PID:-}" ]] && ps -p "$OLD_PID" >/dev/null 2>&1; then
    echo "Stopping existing hourly_dryrun_reporter pid=$OLD_PID"
    kill "$OLD_PID" || true
    sleep 2
  fi
fi

# Ensure previous processes are killed
pkill -f "antigravity.quant_pipeline.hourly_dryrun_reporter" || true
sleep 1

nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.hourly_dryrun_reporter \
  >> "$LOG_FILE" 2>&1 &
PID=$!
disown "$PID" || true
echo "$PID" > "$PID_FILE"
echo "✅ Hourly Dry-run Integrated Reporter started pid=$PID"
echo "   log: $LOG_FILE"
