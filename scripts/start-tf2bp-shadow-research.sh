#!/usr/bin/env bash
# Start TF2BP Shadow Research (WIRE=NO). Never touches LIVE units or order API.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
LOG="$DIR/logs/tf2bp_shadow_research.log"
PIDF="$DIR/data/tf2bp_shadow_research.pid"
mkdir -p "$DIR/logs" "$DIR/data/tf2bp_shadow"

is_shadow_pid() {
  local p="${1:-}"
  [[ -n "$p" ]] || return 1
  ps -p "$p" >/dev/null 2>&1 || return 1
  tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q 'antigravity.quant_pipeline.tf2bp_shadow_research'
}

# Stop any existing shadow research (pidfile and/or orphan module match).
STOP_PIDS=()
if [[ -f "$PIDF" ]]; then
  OLD="$(cat "$PIDF" || true)"
  if is_shadow_pid "${OLD:-}"; then
    STOP_PIDS+=("$OLD")
  fi
fi
while read -r p; do
  [[ -n "$p" ]] || continue
  STOP_PIDS+=("$p")
done < <(pgrep -f 'antigravity.quant_pipeline.tf2bp_shadow_research' || true)

# unique
if [[ ${#STOP_PIDS[@]} -gt 0 ]]; then
  mapfile -t STOP_PIDS < <(printf '%s\n' "${STOP_PIDS[@]}" | awk 'NF && !seen[$0]++')
fi

for p in "${STOP_PIDS[@]:-}"; do
  echo "Stopping shadow research pid=$p"
  kill "$p" 2>/dev/null || true
done
sleep 1
for p in "${STOP_PIDS[@]:-}"; do
  if ps -p "$p" >/dev/null 2>&1; then
    echo "Force-killing shadow research pid=$p"
    kill -9 "$p" 2>/dev/null || true
  fi
done
sleep 1

if pgrep -f 'antigravity.quant_pipeline.tf2bp_shadow_research' >/dev/null; then
  echo "WARNING: shadow research still alive; aborting to avoid duplicates"
  pgrep -af 'antigravity.quant_pipeline.tf2bp_shadow_research' || true
  exit 1
fi

# Refuse accidental real-trading env in this process only
export ENABLE_REAL_TRADING=false

# Rotate oversized log (keep last copy)
if [[ -f "$LOG" ]] && [[ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 50000000 ]]; then
  mv "$LOG" "${LOG}.1"
fi

nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.tf2bp_shadow_research \
  --config "$DIR/configs/tf2bp_shadow_research.json" \
  >> "$LOG" 2>&1 &
PID=$!
disown "$PID" || true
echo "$PID" > "$PIDF"

# Confirm pidfile was also refreshed by the process itself (best-effort wait)
for _ in 1 2 3 4 5; do
  sleep 0.4
  if [[ -f "$PIDF" ]] && [[ "$(cat "$PIDF")" == "$PID" ]] && ps -p "$PID" >/dev/null 2>&1; then
    break
  fi
done
echo "$PID" > "$PIDF"

echo "TF2BP SHADOW RESEARCH started pid=$PID"
echo "  log: $LOG"
echo "  pid: $PIDF"
echo "  out: $DIR/data/tf2bp_shadow"
echo "  LIVE untouched (no stop/start of tf2bp-micro-live)"
