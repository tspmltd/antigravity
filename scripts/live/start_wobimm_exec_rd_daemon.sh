#!/usr/bin/env bash
# Bounded Live Auto-R&D daemon launcher (Pattern B).
# Requires GO ACTIVE + LIVE already started (or daemon will start LIVE).
set -euo pipefail
AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
PY="$AG/venv/bin/python3"
LOG="$AG/logs/wobimm4x2_prot_exec_rd_daemon.log"
PIDF="$AG/data/wobimm4x2_prot_exec_rd_daemon.pid"
mkdir -p "$AG/logs" "$AG/data/audit"

if pgrep -f 'live_execution_rd_loop.py --daemon-auto-restart' >/dev/null 2>&1; then
  echo "REFUSE: daemon already running" >&2
  exit 1
fi

export PYTHONPATH="$AG${PYTHONPATH:+:$PYTHONPATH}"
export ANTIGRAVITY_ROOT="$AG"

setsid nohup nice -n 19 ionice -c 3 \
  "$PY" scripts/research/live_execution_rd_loop.py --daemon-auto-restart \
  --daemon-target-trades "${TARGET_TRADES:-15}" \
  --daemon-max-minutes "${MAX_MINUTES:-180}" \
  >>"$LOG" 2>&1 < /dev/null &
echo $! >"$PIDF"
sleep 1
if ! ps -p "$(cat "$PIDF")" >/dev/null 2>&1; then
  echo "ERROR: daemon failed to start; see $LOG" >&2
  tail -n 40 "$LOG" >&2 || true
  exit 1
fi
echo "daemon_pid=$(cat "$PIDF") log=$LOG"
