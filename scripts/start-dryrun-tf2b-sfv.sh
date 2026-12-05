#!/usr/bin/env bash
# Start TF2B_SFV Dry-Run (StateA × FBV × Sentinel · WIRE=NO).
# Never touches LIVE / PAPER / FBV / 10.15 shadow / feeder.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

LOG_FILE="$DIR/logs/dryrun_tf2b_sfv.log"
PID_FILE="$DIR/data/dryrun_tf2b_sfv.pid"
STOP_FLAG="$DIR/data/TF2B_SFV_DRYRUN_STOP.flag"
MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"
REPORT_INTERVAL="${REPORT_INTERVAL:-3600}"
INTERVAL="${INTERVAL:-1.0}"
NEEDLE='antigravity.quant_pipeline.run_dryrun_tf2b_sfv'

mkdir -p "$DIR/logs" "$DIR/data" "$DIR/data/mm_research/tf2b_sfv_dryrun"
rm -f "$STOP_FLAG"

is_sfv_pid() {
  local p="${1:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  # python module only — never match shell wrappers that mention the needle
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q "python[0-9.]* .*-m ${NEEDLE}"
}

STOP_PIDS=()
if [[ -f "$PID_FILE" ]]; then
  OLD="$(cat "$PID_FILE" || true)"
  if is_sfv_pid "${OLD:-}"; then
    STOP_PIDS+=("$OLD")
  fi
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  is_sfv_pid "$p" || continue
  STOP_PIDS+=("$p")
done < <(pgrep -f "python.*-m ${NEEDLE}" || true)

if [[ ${#STOP_PIDS[@]} -gt 0 ]]; then
  mapfile -t STOP_PIDS < <(printf '%s\n' "${STOP_PIDS[@]}" | awk 'NF && !seen[$0]++')
fi

if [[ ${#STOP_PIDS[@]} -gt 0 ]]; then
  for p in "${STOP_PIDS[@]}"; do
    [[ -n "$p" ]] || continue
    echo "Stopping TF2B_SFV dryrun pid=$p"
    kill "$p" 2>/dev/null || true
  done
  sleep 1
  for p in "${STOP_PIDS[@]}"; do
    [[ -n "$p" ]] || continue
    if ps -p "$p" >/dev/null 2>&1; then
      echo "Force-killing TF2B_SFV dryrun pid=$p"
      kill -9 "$p" 2>/dev/null || true
    fi
  done
  sleep 1
fi

if pgrep -f "python.*-m ${NEEDLE}" >/dev/null; then
  echo "WARNING: TF2B_SFV dryrun still alive; aborting to avoid duplicates"
  pgrep -af "python.*-m ${NEEDLE}" || true
  exit 1
fi

export ENABLE_REAL_TRADING=false
export MARKET_SOURCE

if [[ -f "$LOG_FILE" ]] && [[ "$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)" -gt 50000000 ]]; then
  mv "$LOG_FILE" "${LOG_FILE}.1"
fi

echo "Starting TF2B_SFV Dry-Run (StateA × FBV × Sentinel)..."
echo "  MARKET_SOURCE=$MARKET_SOURCE report=${REPORT_INTERVAL}s WIRE=NO"

nohup setsid "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.run_dryrun_tf2b_sfv \
  --symbol FX_BTC_JPY \
  --interval "$INTERVAL" \
  --report-interval "$REPORT_INTERVAL" \
  --market-source "$MARKET_SOURCE" \
  >> "$LOG_FILE" 2>&1 &

PID=$!
disown "$PID" || true
echo "$PID" > "$PID_FILE"
echo "✅ TF2B_SFV dryrun started PID=$PID"
echo "  Discord every ${REPORT_INTERVAL}s · Stop: $DIR/scripts/stop-dryrun-tf2b-sfv.sh"
