#!/usr/bin/env bash
# Start MS1_ENTRY_S123 Dry-Run (MS1_S1 / MS1_S2 / MS1_S3 · WIRE=NO).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"
REPORT_INTERVAL="${REPORT_INTERVAL:-3600}"
INTERVAL="${INTERVAL:-1.0}"
SETS="${SETS:-S1 S2 S3}"

mkdir -p "$DIR/logs" "$DIR/data" \
  "$DIR/data/mm_research/ms1_entry_s123/s1" \
  "$DIR/data/mm_research/ms1_entry_s123/s2" \
  "$DIR/data/mm_research/ms1_entry_s123/s3"

export PYTHONPATH="$DIR"
export ENABLE_REAL_TRADING=false

is_pid() {
  local p="${1:-}" needle="${2:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q "python[0-9.]* .*-m ${needle}"
}

start_one() {
  local set_id="$1"
  local slug
  slug="$(echo "$set_id" | tr '[:upper:]' '[:lower:]')"
  local log_file="$DIR/logs/dryrun_ms1_${slug}.log"
  local pid_file="$DIR/data/dryrun_ms1_${slug}.pid"
  local stop_flag="$DIR/data/MS1_${set_id}_DRYRUN_STOP.flag"
  local needle='antigravity\.quant_pipeline\.run_dryrun_ms1_entry_s123'

  rm -f "$stop_flag"

  local stop_pids=()
  if [[ -f "$pid_file" ]]; then
    local old
    old="$(cat "$pid_file" || true)"
    if is_pid "${old:-}" "$needle"; then
      stop_pids+=("$old")
    fi
  fi
  while read -r p; do
    [[ -n "$p" ]] || continue
    # only kill matching --set
    tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q -- "--set[= ]${set_id}([[:space:]]|$)" || continue
    stop_pids+=("$p")
  done < <(pgrep -f "python.*-m ${needle}" || true)
  if [[ ${#stop_pids[@]} -gt 0 ]]; then
    mapfile -t stop_pids < <(printf '%s\n' "${stop_pids[@]}" | awk 'NF && !seen[$0]++')
  fi
  if [[ ${#stop_pids[@]} -gt 0 ]]; then
    for p in "${stop_pids[@]}"; do
      echo "Stopping existing MS1_${set_id} pid=$p"
      kill "$p" 2>/dev/null || true
    done
    sleep 1
    for p in "${stop_pids[@]}"; do
      kill -9 "$p" 2>/dev/null || true
    done
  fi
  rm -f "$pid_file"

  echo "Starting MS1_${set_id} (MS1_ENTRY_S123 · WIRE=NO)..."
  setsid nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.run_dryrun_ms1_entry_s123 \
    --set "$set_id" \
    --interval "$INTERVAL" \
    --report-interval "$REPORT_INTERVAL" \
    --source "$MARKET_SOURCE" \
    >> "$log_file" 2>&1 < /dev/null &
  local new_pid=$!
  disown "$new_pid" 2>/dev/null || true
  echo "$new_pid" > "$pid_file"
  sleep 1
  if ! ps -p "$new_pid" >/dev/null 2>&1; then
    echo "ERROR: MS1_${set_id} failed. See $log_file" >&2
    tail -n 40 "$log_file" >&2 || true
    return 1
  fi
  echo "MS1_${set_id} started PID=$new_pid  log=$log_file"
}

for s in $SETS; do
  start_one "$s"
done

echo "MS1_ENTRY_S123 umbrella up · sets=[$SETS]"
