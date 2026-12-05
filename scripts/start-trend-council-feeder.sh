#!/usr/bin/env bash
# Start lightweight TrendFollow council feeder (WIRE=NO).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
LOG="$DIR/logs/trend_council_feeder.log"
PID_FILE="$DIR/data/trend_council_feeder.pid"
NEEDLE='antigravity\.quant_pipeline\.run_trend_council_feeder([[:space:]]|$)'
mkdir -p "$DIR/logs" "$DIR/data"

is_pid() {
  local p="${1:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q "python[0-9.]* .*-m ${NEEDLE}"
}

STOP_PIDS=()
if [[ -f "$PID_FILE" ]]; then
  OLD="$(cat "$PID_FILE" || true)"
  is_pid "${OLD:-}" && STOP_PIDS+=("$OLD")
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  is_pid "$p" && STOP_PIDS+=("$p")
done < <(pgrep -f "python.*-m ${NEEDLE}" || true)
if [[ ${#STOP_PIDS[@]} -gt 0 ]]; then
  mapfile -t STOP_PIDS < <(printf '%s\n' "${STOP_PIDS[@]}" | awk 'NF && !seen[$0]++')
  for p in "${STOP_PIDS[@]}"; do kill "$p" 2>/dev/null || true; done
  sleep 1
  for p in "${STOP_PIDS[@]}"; do kill -9 "$p" 2>/dev/null || true; done
fi
rm -f "$PID_FILE"

# Also stop hung full run_pipeline if any (does not clear LIVE_HALTED).
pkill -f 'antigravity\.quant_pipeline\.run_pipeline([[:space:]]|$)' 2>/dev/null || true

export PYTHONPATH="$DIR"
export ENABLE_REAL_TRADING=false
export ADVERSE_RESEARCH_MODE=shadow_on

echo "Starting TrendFollow council feeder (WIRE=NO)..."
setsid nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.run_trend_council_feeder \
  --interval 2.0 \
  >> "$LOG" 2>&1 < /dev/null &
NEW_PID=$!
disown "$NEW_PID" 2>/dev/null || true
echo "$NEW_PID" > "$PID_FILE"
sleep 4
if ! ps -p "$NEW_PID" >/dev/null 2>&1; then
  echo "ERROR: feeder failed. See $LOG" >&2
  tail -n 40 "$LOG" >&2 || true
  exit 1
fi
echo "TrendFollow council feeder started PID=$NEW_PID"
echo "Log: $LOG"
echo "State: $DIR/configs/agents_council_state.json"
