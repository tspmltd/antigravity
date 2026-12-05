#!/usr/bin/env bash
# Start MS1_S2_EXIT_LEAD Dry-Run (S2 entry + V2O3 shadow CF · WIRE=NO).
# Does NOT touch Unified dryrun.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"
REPORT_INTERVAL="${REPORT_INTERVAL:-3600}"
INTERVAL="${INTERVAL:-1.0}"

mkdir -p "$DIR/logs" "$DIR/data" "$DIR/data/mm_research/ms1_s2_exit_lead"

export PYTHONPATH="$DIR"
export ENABLE_REAL_TRADING=false

LOG_FILE="$DIR/logs/dryrun_ms1_s2_exit_lead.log"
PID_FILE="$DIR/data/dryrun_ms1_s2_exit_lead.pid"
STOP_FLAG="$DIR/data/MS1_S2_EXIT_LEAD_DRYRUN_STOP.flag"
NEEDLE='antigravity\.quant_pipeline\.run_dryrun_ms1_s2_exit_lead'

rm -f "$STOP_FLAG"

is_pid() {
  local p="${1:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q "python[0-9.]* .*-m ${NEEDLE}"
}

stop_pids=()
if [[ -f "$PID_FILE" ]]; then
  old="$(cat "$PID_FILE" || true)"
  if is_pid "${old:-}"; then
    stop_pids+=("$old")
  fi
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  stop_pids+=("$p")
done < <(pgrep -f "python.*-m ${NEEDLE}" || true)
if [[ ${#stop_pids[@]} -gt 0 ]]; then
  mapfile -t stop_pids < <(printf '%s\n' "${stop_pids[@]}" | awk 'NF && !seen[$0]++')
  for p in "${stop_pids[@]}"; do
    echo "Stopping existing MS1_S2_EXIT_LEAD pid=$p"
    kill "$p" 2>/dev/null || true
  done
  sleep 1
  for p in "${stop_pids[@]}"; do
    kill -9 "$p" 2>/dev/null || true
  done
fi
rm -f "$PID_FILE"

echo "Starting MS1_S2_EXIT_LEAD (S2 + V2O3 shadow · WIRE=NO · Unified untouched)..."
setsid nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.run_dryrun_ms1_s2_exit_lead \
  --interval "$INTERVAL" \
  --report-interval "$REPORT_INTERVAL" \
  --source "$MARKET_SOURCE" \
  >> "$LOG_FILE" 2>&1 < /dev/null &
NEW_PID=$!
disown "$NEW_PID" 2>/dev/null || true
echo "$NEW_PID" > "$PID_FILE"
sleep 2
if ! ps -p "$NEW_PID" >/dev/null 2>&1; then
  echo "ERROR: MS1_S2_EXIT_LEAD failed. See $LOG_FILE" >&2
  tail -n 60 "$LOG_FILE" >&2 || true
  exit 1
fi
echo "MS1_S2_EXIT_LEAD started PID=$NEW_PID  log=$LOG_FILE"
echo "outputs: $DIR/data/mm_research/ms1_s2_exit_lead/"
