#!/usr/bin/env bash
# Stop MS1_ENTRY_S123 Dry-Run lanes (MS1_S1 / MS1_S2 / MS1_S3).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

SETS="${SETS:-S1 S2 S3}"
NEEDLE='antigravity\.quant_pipeline\.run_dryrun_ms1_entry_s123'

for set_id in $SETS; do
  slug="$(echo "$set_id" | tr '[:upper:]' '[:lower:]')"
  touch "$DIR/data/MS1_${set_id}_DRYRUN_STOP.flag"
  pid_file="$DIR/data/dryrun_ms1_${slug}.pid"
  pids=()
  if [[ -f "$pid_file" ]]; then
    p="$(cat "$pid_file" || true)"
    [[ -n "${p:-}" ]] && pids+=("$p")
  fi
  while read -r p; do
    [[ -n "$p" ]] || continue
    tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -E -q -- "--set[= ]${set_id}([[:space:]]|$)" || continue
    pids+=("$p")
  done < <(pgrep -f "python.*-m ${NEEDLE}" || true)
  if [[ ${#pids[@]} -eq 0 ]]; then
    echo "MS1_${set_id}: not running"
    rm -f "$pid_file"
    continue
  fi
  mapfile -t pids < <(printf '%s\n' "${pids[@]}" | awk 'NF && !seen[$0]++')
  for p in "${pids[@]}"; do
    echo "Stopping MS1_${set_id} pid=$p"
    kill "$p" 2>/dev/null || true
  done
  sleep 1
  for p in "${pids[@]}"; do
    kill -9 "$p" 2>/dev/null || true
  done
  rm -f "$pid_file"
done

echo "MS1_ENTRY_S123 stopped"
