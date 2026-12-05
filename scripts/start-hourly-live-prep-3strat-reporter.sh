#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

LOG_FILE="$DIR/logs/hourly_live_prep_3strat_reporter.log"
PID_FILE="$DIR/data/hourly_live_prep_3strat_reporter.pid"
SESSION_FILE="$DIR/data/live_prep_3strat_reporter_session.json"

mkdir -p "$DIR/logs" "$DIR/data"

# optional: reset session baseline so "since start" begins now
if [[ "${RESET_SESSION:-0}" == "1" ]]; then
  rm -f "$SESSION_FILE"
  echo "Session baseline reset."
fi

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" || true)"
  if [[ -n "${OLD_PID:-}" ]] && ps -p "$OLD_PID" >/dev/null 2>&1; then
    echo "Stopping existing reporter pid=$OLD_PID"
    kill "$OLD_PID" || true
    sleep 2
  fi
fi

# Ensure source dryrunners are up (do not restart if already running)
ensure_runner() {
  local needle="$1"
  local start_cmd="$2"
  if pgrep -f "$needle" >/dev/null 2>&1; then
    echo "OK running: $needle"
  else
    echo "Starting: $needle"
    eval "$start_cmd"
  fi
}

# CPU slim mode: keep Honest+LIVE only — do NOT auto-restart UMM/Arena
if [[ -f "$DIR/data/FLEET_CPU_SLIM.flag" ]]; then
  echo "FLEET_CPU_SLIM active — skip ensure_runner for umm_tf2bp / approved_arena"
else
  ensure_runner "run_dryrun_umm_tf2bp_24h" \
    "nohup \"$DIR/venv/bin/python3\" -u -m antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h \
      --symbol FX_BTC_JPY --hours 24.0 --interval 2.0 --report-interval 3600.0 \
      >> \"$DIR/logs/dryrun_umm_tf2bp_24h.log\" 2>&1 & echo \$! > \"$DIR/data/dryrun_umm_tf2bp.pid\""

  ensure_runner "run_dryrun_approved_arena" \
    "nohup \"$DIR/venv/bin/python3\" -u -m antigravity.quant_pipeline.run_dryrun_approved_arena \
      --symbol FX_BTC_JPY --interval 5.0 --report-interval 3600.0 \
      >> \"$DIR/logs/dryrun_approved_arena.log\" 2>&1 & echo \$! > \"$DIR/data/dryrun_approved_arena.pid\""
fi

export RESET_SESSION
nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.hourly_live_prep_3strat_reporter \
  >> "$LOG_FILE" 2>&1 &
PID=$!
disown "$PID" || true
echo "$PID" > "$PID_FILE"
echo "✅ LIVE-prep 3strat hourly reporter started pid=$PID"
echo "   log: $LOG_FILE"
