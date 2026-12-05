#!/usr/bin/env bash
# Stop MS1_S2_EXIT_LEAD Dry-Run. Does NOT touch Unified.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

NEEDLE='antigravity\.quant_pipeline\.run_dryrun_ms1_s2_exit_lead'
PID_FILE="$DIR/data/dryrun_ms1_s2_exit_lead.pid"
STOP_FLAG="$DIR/data/MS1_S2_EXIT_LEAD_DRYRUN_STOP.flag"

touch "$STOP_FLAG"

pids=()
if [[ -f "$PID_FILE" ]]; then
  p="$(cat "$PID_FILE" || true)"
  [[ -n "${p:-}" ]] && pids+=("$p")
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  pids+=("$p")
done < <(pgrep -f "python.*-m ${NEEDLE}" || true)

if [[ ${#pids[@]} -eq 0 ]]; then
  echo "MS1_S2_EXIT_LEAD: not running"
  rm -f "$PID_FILE"
  exit 0
fi

mapfile -t pids < <(printf '%s\n' "${pids[@]}" | awk 'NF && !seen[$0]++')
for p in "${pids[@]}"; do
  echo "Stopping MS1_S2_EXIT_LEAD pid=$p"
  kill "$p" 2>/dev/null || true
done
sleep 1
for p in "${pids[@]}"; do
  kill -9 "$p" 2>/dev/null || true
done
rm -f "$PID_FILE"
echo "MS1_S2_EXIT_LEAD stopped"
