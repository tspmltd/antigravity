#!/usr/bin/env bash
# Bounded Live Auto-R&D monitor: wait N new trades or max minutes, then evaluate.
# On kill/STOP/GO=STOPPED: evaluate FULL session (NEW since BASE_N), not TARGET_TRADES only.
# No auto-restart.
set -euo pipefail
AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
PY="$AG/venv/bin/python3"
GAPCORE="${GAPCORE_ROOT:-/home/azureuser/gapcore-platform}"
GO_TELEMETRY="$GAPCORE/logs/wobimm4x2-prot/trades_telemetry.jsonl"
LEGACY_LEDGER="$AG/data/mm_research/wobimm4x2_prot_live/paired_ledger.jsonl"
if [[ -s "$GO_TELEMETRY" ]]; then
  LEDGER="$GO_TELEMETRY"
else
  LEDGER="$LEGACY_LEDGER"
fi
# Allow explicit override (PAPER / tests)
if [[ -n "${TELEMETRY_PATH:-}" ]]; then
  LEDGER="$TELEMETRY_PATH"
fi
STATE="$AG/data/wobimm4x2_prot_live_state.json"
STOP="$AG/data/WOBIMM_LIVE_STOP.flag"
GO_FLAG="$AG/data/GO_WOBIMM_LIVE.flag"
PIDF="$AG/data/wobimm4x2_prot_live.pid"
LOG="$AG/logs/wobimm4x2_prot_exec_rd_monitor.log"
TARGET_TRADES="${TARGET_TRADES:-15}"
MAX_MINUTES="${MAX_MINUTES:-180}"
POLL_SEC="${POLL_SEC:-30}"
# BASE_N: override to preserve progress across monitor restarts (default=current ledger lines)
NOTIFY_DISCORD="${NOTIFY_DISCORD:-1}"
SKIP_EVALUATE="${SKIP_EVALUATE:-0}"

mkdir -p "$AG/logs" "$AG/data"
if [[ -n "${BASE_N:-}" ]]; then
  :
elif [[ -f "$LEDGER" ]]; then
  BASE_N=$(wc -l < "$LEDGER" | tr -d ' ')
else
  BASE_N=0
fi
START_TS="${START_TS_EPOCH:-$(date +%s)}"
echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] MONITOR_START base_n=$BASE_N target=$TARGET_TRADES max_min=$MAX_MINUTES notify_discord=$NOTIFY_DISCORD" | tee -a "$LOG"

session_n() {
  local cur=0
  if [[ -f "$LEDGER" ]]; then
    cur=$(wc -l < "$LEDGER" | tr -d ' ')
  fi
  local n=$(( cur - BASE_N ))
  if [[ "$n" -lt 1 ]]; then
    n=1
  fi
  echo "$n"
}

go_stopped() {
  if [[ -f "$GO_FLAG" ]] && grep -q 'status=STOPPED' "$GO_FLAG" 2>/dev/null; then
    return 0
  fi
  return 1
}

evaluate() {
  local why="$1"
  local last_n="$2"
  if [[ "$SKIP_EVALUATE" == "1" ]]; then
    echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] EVALUATE_SKIPPED why=$why last_n=$last_n (daemon owns eval)" | tee -a "$LOG"
    return 0
  fi
  echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] EVALUATE why=$why last_n=$last_n" | tee -a "$LOG"
  local notify_args=()
  if [[ "$NOTIFY_DISCORD" == "1" ]]; then
    notify_args=(--notify-discord --notify-why "$why")
  fi
  nice -n 19 ionice -c 3 "$PY" scripts/research/live_execution_rd_loop.py \
    --evaluate --auto-tune-bounded --last-n "$last_n" --min-n 20 \
    "${notify_args[@]}" \
    2>&1 | tee -a "$LOG"
}

while true; do
  NOW=$(date +%s)
  ELAP=$(( (NOW - START_TS) / 60 ))
  CUR_N=0
  if [[ -f "$LEDGER" ]]; then
    CUR_N=$(wc -l < "$LEDGER" | tr -d ' ')
  fi
  NEW=$(( CUR_N - BASE_N ))
  ALIVE=0
  if [[ -f "$PIDF" ]] && ps -p "$(cat "$PIDF" 2>/dev/null || echo 0)" >/dev/null 2>&1; then
    ALIVE=1
  fi
  if pgrep -f 'python3? .*-m antigravity\.quant_pipeline\.run_wobimm4x2_prot_live' >/dev/null 2>&1; then
    ALIVE=1
  fi
  echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] tick new=$NEW/$TARGET_TRADES elap_min=$ELAP alive=$ALIVE stop=$([[ -f $STOP ]] && echo 1 || echo 0) go_stopped=$(go_stopped && echo 1 || echo 0)" | tee -a "$LOG"

  if [[ -f "$STOP" ]] || go_stopped; then
    SN=$(session_n)
    evaluate "STOP_OR_GO_STOPPED" "$SN"
    echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] MONITOR_DONE abort=KILL session_n=$SN" | tee -a "$LOG"
    exit 0
  fi
  if [[ "$ALIVE" -eq 0 ]]; then
    SN=$(session_n)
    evaluate "PROCESS_GONE" "$SN"
    echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] MONITOR_DONE abort=PROCESS_GONE session_n=$SN" | tee -a "$LOG"
    exit 0
  fi
  if [[ "$NEW" -ge "$TARGET_TRADES" ]]; then
    # Mid-window checkpoint uses TARGET_TRADES; kill path uses full session_n.
    evaluate "TARGET_TRADES" "$TARGET_TRADES"
    echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] MONITOR_DONE reason=TARGET_TRADES" | tee -a "$LOG"
    exit 0
  fi
  if [[ "$ELAP" -ge "$MAX_MINUTES" ]]; then
    SN=$(session_n)
    evaluate "MAX_MINUTES" "$SN"
    echo "[$(date '+%Y-%m-%dT%H:%M:%S%z')] MONITOR_DONE reason=MAX_MINUTES session_n=$SN" | tee -a "$LOG"
    exit 0
  fi
  sleep "$POLL_SEC"
done
