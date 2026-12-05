#!/usr/bin/env bash
# Stop TF2B_RVL Dry-Run.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

PID_FILE="$DIR/data/dryrun_tf2b_rvl.pid"
STOP_FLAG="$DIR/data/TF2B_RVL_DRYRUN_STOP.flag"
NEEDLE='antigravity.quant_pipeline.run_dryrun_tf2b_rvl'

touch "$STOP_FLAG"

is_rvl_pid() {
  local p="${1:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q "python[0-9.]* .*-m ${NEEDLE}"
}

STOP_PIDS=()
if [[ -f "$PID_FILE" ]]; then
  OLD="$(cat "$PID_FILE" || true)"
  if is_rvl_pid "${OLD:-}"; then
    STOP_PIDS+=("$OLD")
  fi
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  is_rvl_pid "$p" || continue
  STOP_PIDS+=("$p")
done < <(pgrep -f "python.*-m ${NEEDLE}" || true)

if [[ ${#STOP_PIDS[@]} -gt 0 ]]; then
  mapfile -t STOP_PIDS < <(printf '%s\n' "${STOP_PIDS[@]}" | awk 'NF && !seen[$0]++')
fi

if [[ ${#STOP_PIDS[@]} -eq 0 ]]; then
  echo "No active TF2B_RVL dryrun process found."
  rm -f "$STOP_FLAG" "$PID_FILE"
  exit 0
fi

for p in "${STOP_PIDS[@]}"; do
  [[ -n "$p" ]] || continue
  echo "Stopping TF2B_RVL dryrun pid=$p..."
  kill "$p" 2>/dev/null || true
done

for i in {1..10}; do
  ALIVE=0
  for p in "${STOP_PIDS[@]}"; do
    if ps -p "$p" >/dev/null 2>&1; then
      ALIVE=1
      break
    fi
  done
  if [[ $ALIVE -eq 0 ]]; then
    break
  fi
  sleep 0.5
done

for p in "${STOP_PIDS[@]}"; do
  if ps -p "$p" >/dev/null 2>&1; then
    echo "Force-killing pid=$p..."
    kill -9 "$p" 2>/dev/null || true
  fi
done

rm -f "$STOP_FLAG" "$PID_FILE"
echo "✅ TF2B_RVL dryrun stopped cleanly."
