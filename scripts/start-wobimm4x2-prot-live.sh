#!/usr/bin/env bash
# WOBIMM4x2_PROT LIVE starter — single-strategy · LIMIT · 0.001 BTC
# REAL requires ALL of:
#   1) data/GO_WOBIMM_LIVE.flag status=ACTIVE strategy=WOBIMM4x2_PROT
#   2) CONFIRM_GO=WOBIMM_LIVE
#   3) ENABLE_REAL_TRADING=true (operator / wobimm-live.env — never written by this script into .env)
#   4) AUTO_APPLY_LIVE=false
#   5) LIVE_STRATEGY=WOBIMM4x2_PROT
#   6) runner --real --confirm-go WOBIMM
#   7) WOBIMM_LIVE_STOP.flag absent
set -euo pipefail

AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
DRY_RUN="${DRY_RUN:-1}"
SIZE="${SIZE:-0.001}"
INTERVAL="${INTERVAL:-1.0}"
REPORT_INTERVAL="${REPORT_INTERVAL:-3600}"
MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"
GO_FLAG="$AG/data/GO_WOBIMM_LIVE.flag"
STOP_FLAG="$AG/data/WOBIMM_LIVE_STOP.flag"
ENV_FILE="$AG/data/wobimm-live.env"
LOG="$AG/logs/wobimm4x2_prot_live.log"
PIDF="$AG/data/wobimm4x2_prot_live.pid"
PY="$AG/venv/bin/python3"
NEEDLE='antigravity\.quant_pipeline\.run_wobimm4x2_prot_live([[:space:]]|$)'

mkdir -p "$AG/logs" "$AG/data" "$AG/data/mm_research/wobimm4x2_prot_live"

if [[ ! -x "$PY" ]]; then
  echo "ERROR: missing venv python $PY" >&2
  exit 1
fi

# Match python -m runners only (ignore monitor shells that embed the module path in text).
if pgrep -f "python3? .*-m ${NEEDLE}" >/dev/null 2>&1; then
  echo "REFUSE: WOBIMM4x2_PROT live already active" >&2
  exit 1
fi
if pgrep -f 'python3? .*-m antigravity\.quant_pipeline\.run_wobimm_live([[:space:]]|$)' >/dev/null 2>&1; then
  echo "REFUSE: generic WOBIMM live active" >&2
  exit 1
fi
if pgrep -f 'python3? .*-m antigravity\.quant_pipeline\.run_ms1_wobi_live' >/dev/null 2>&1; then
  echo "REFUSE: MS1 live active" >&2
  exit 1
fi

awk -v s="$SIZE" 'BEGIN{
  if (s+0 > 0.001+1e-12) { print "REFUSE: SIZE must be <= 0.001" > "/dev/stderr"; exit 2 }
}'

ARGS=(
  -u -m antigravity.quant_pipeline.run_wobimm4x2_prot_live
  --size "$SIZE"
  --interval "$INTERVAL"
  --report-interval "$REPORT_INTERVAL"
  --source "$MARKET_SOURCE"
)

if [[ "$DRY_RUN" != "0" ]]; then
  export ENABLE_REAL_TRADING=false
  echo "WOBIMM4x2_PROT LIVE DRY_RUN=1 → $LOG (size=$SIZE)"
  setsid nohup nice -n 19 ionice -c 3 "$PY" "${ARGS[@]}" >>"$LOG" 2>&1 < /dev/null &
  echo $! >"$PIDF"
  echo "pid=$(cat "$PIDF") log=$LOG"
  exit 0
fi

if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  set -a
  # shellcheck source=/dev/null
  source "$ENV_FILE"
  set +a
fi

if [[ -f "$STOP_FLAG" ]]; then
  echo "REFUSE: STOP flag present ($STOP_FLAG)" >&2
  exit 2
fi
if [[ ! -f "$GO_FLAG" ]]; then
  echo "REFUSE: $GO_FLAG missing" >&2
  exit 2
fi
if ! grep -q 'status=ACTIVE' "$GO_FLAG"; then
  echo "REFUSE: $GO_FLAG is not status=ACTIVE" >&2
  exit 2
fi
if ! grep -q 'strategy=WOBIMM4x2_PROT' "$GO_FLAG"; then
  echo "REFUSE: GO flag strategy is not WOBIMM4x2_PROT" >&2
  exit 2
fi
if [[ "${CONFIRM_GO:-}" != "WOBIMM_LIVE" ]]; then
  echo "REFUSE: set CONFIRM_GO=WOBIMM_LIVE" >&2
  exit 2
fi
if [[ "${ENABLE_REAL_TRADING:-false}" != "true" ]]; then
  echo "REFUSE: ENABLE_REAL_TRADING is not true (do not set it from this script into .env)." >&2
  exit 2
fi
if [[ "${AUTO_APPLY_LIVE:-false}" != "false" ]]; then
  echo "REFUSE: AUTO_APPLY_LIVE must be false" >&2
  exit 2
fi
if [[ "${LIVE_STRATEGY:-}" != "WOBIMM4x2_PROT" ]]; then
  echo "REFUSE: LIVE_STRATEGY must be WOBIMM4x2_PROT" >&2
  exit 2
fi

ARGS+=(--real --confirm-go WOBIMM)
echo "WOBIMM4x2_PROT LIVE REAL → $LOG (GO gates passed · size=$SIZE)"
setsid nohup nice -n 19 ionice -c 3 \
  env ENABLE_REAL_TRADING=true CONFIRM_GO=WOBIMM_LIVE \
      LIVE_STRATEGY=WOBIMM4x2_PROT AUTO_APPLY_LIVE=false \
  "$PY" "${ARGS[@]}" >>"$LOG" 2>&1 < /dev/null &
echo $! >"$PIDF"
sleep 3
if ! ps -p "$(cat "$PIDF")" >/dev/null 2>&1; then
  echo "ERROR: WOBIMM4x2_PROT live failed to start. See $LOG" >&2
  tail -n 60 "$LOG" >&2 || true
  exit 1
fi
echo "pid=$(cat "$PIDF") log=$LOG state=$AG/data/wobimm4x2_prot_live_state.json"
