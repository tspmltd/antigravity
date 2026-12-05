#!/usr/bin/env bash
# WOBIMM LIVE starter — Pure Maker LIMIT MM
# Default DRY_RUN=1 (paper quotes, no venue POST).
# Real orders require ALL of:
#   1) data/GO_WOBIMM_LIVE.flag present with status=ACTIVE
#   2) CONFIRM_GO=WOBIMM_LIVE in this shell
#   3) ENABLE_REAL_TRADING=true already set by operator (never written by this script)
#   4) runner --confirm-go WOBIMM
#   5) SIZE <= 0.001
#   6) WOBIMM_LIVE_STOP.flag absent
set -euo pipefail

AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
DRY_RUN="${DRY_RUN:-1}"
SIZE="${SIZE:-0.001}"
INTERVAL="${INTERVAL:-5.0}"
REPORT_INTERVAL="${REPORT_INTERVAL:-3600}"
MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"
GO_FLAG="$AG/data/GO_WOBIMM_LIVE.flag"
STOP_FLAG="$AG/data/WOBIMM_LIVE_STOP.flag"
LOG="$AG/logs/wobimm_live.log"
PIDF="$AG/data/wobimm_live.pid"
PY="$AG/venv/bin/python3"
NEEDLE='antigravity\.quant_pipeline\.run_wobimm_live([[:space:]]|$)'

mkdir -p "$AG/logs" "$AG/data" "$AG/data/mm_research/wobimm_live"

if [[ ! -x "$PY" ]]; then
  echo "ERROR: missing venv python $PY" >&2
  exit 1
fi

if pgrep -f "python.*-m ${NEEDLE}" >/dev/null 2>&1; then
  echo "REFUSE: WOBIMM live already active" >&2
  exit 1
fi
if pgrep -f 'antigravity\.quant_pipeline\.run_micro_live_soak_csr574' >/dev/null 2>&1; then
  echo "REFUSE: TF2BP soak runner active" >&2
  exit 1
fi
if pgrep -f 'antigravity\.quant_pipeline\.run_peg2b_live_trial' >/dev/null 2>&1; then
  echo "REFUSE: PEG2-B live trial active" >&2
  exit 1
fi

awk -v s="$SIZE" 'BEGIN{
  if (s+0 > 0.001+1e-12) { print "REFUSE: SIZE must be <= 0.001" > "/dev/stderr"; exit 2 }
}'

ARGS=(
  -u -m antigravity.quant_pipeline.run_wobimm_live
  --size "$SIZE"
  --interval "$INTERVAL"
  --report-interval "$REPORT_INTERVAL"
  --source "$MARKET_SOURCE"
)

# Never write ENABLE_REAL_TRADING=true into .env from this script.
if [[ "$DRY_RUN" != "0" ]]; then
  export ENABLE_REAL_TRADING=false
  echo "WOBIMM LIVE DRY_RUN=1 → $LOG (size=$SIZE)"
  setsid nohup "$PY" "${ARGS[@]}" >>"$LOG" 2>&1 < /dev/null &
  echo $! >"$PIDF"
  echo "pid=$(cat "$PIDF") log=$LOG"
  exit 0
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
if [[ "${CONFIRM_GO:-}" != "WOBIMM_LIVE" ]]; then
  echo "REFUSE: set CONFIRM_GO=WOBIMM_LIVE" >&2
  exit 2
fi
if [[ "${ENABLE_REAL_TRADING:-false}" != "true" ]]; then
  echo "REFUSE: ENABLE_REAL_TRADING is not true (do not set it from this script)." >&2
  exit 2
fi

ARGS+=(--real --confirm-go WOBIMM)
echo "WOBIMM LIVE REAL → $LOG (GO gates passed · size=$SIZE)"
setsid nohup env ENABLE_REAL_TRADING=true CONFIRM_GO=WOBIMM_LIVE \
  "$PY" "${ARGS[@]}" >>"$LOG" 2>&1 < /dev/null &
echo $! >"$PIDF"
sleep 2
if ! ps -p "$(cat "$PIDF")" >/dev/null 2>&1; then
  echo "ERROR: WOBIMM live failed to start. See $LOG" >&2
  tail -n 40 "$LOG" >&2 || true
  exit 1
fi
echo "pid=$(cat "$PIDF") log=$LOG state=$AG/data/wobimm_live_state.json"
