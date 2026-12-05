#!/usr/bin/env bash
# D0 Shared Market Feeder. Public WS only. Never starts LIVE. Never touches SHADOW/DRYRUN.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
export ANTIGRAVITY_ROOT="$DIR"
export ENABLE_REAL_TRADING=false

mkdir -p "$DIR/logs" "$DIR/data/market_feeder"
PIDF="$DIR/data/market_feeder/market_feeder.pid"
LOG="$DIR/logs/market_feeder.log"

if [[ -f "$PIDF" ]]; then
  OLD="$(cat "$PIDF" || true)"
  if [[ -n "${OLD:-}" ]] && ps -p "$OLD" >/dev/null 2>&1; then
    echo "already running pid=$OLD"
    exit 0
  fi
fi

# 2 vCPU guard: Nice=19 / idle ionice / single-thread BLAS
export OMP_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export MKL_NUM_THREADS=1
nohup /usr/bin/nice -n 19 /usr/bin/ionice -c 3 \
  "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.market_feeder_service \
  --symbol FX_BTC_JPY \
  >> "$LOG" 2>&1 &
PID=$!
disown "$PID" || true
echo "$PID" > "$PIDF"
renice -n 19 -p "$PID" >/dev/null 2>&1 || true
echo "market_feeder started pid=$PID nice=19"
echo "  log: $LOG"
echo "  latest: $DIR/data/market_feeder/latest.json"
echo "  health: $DIR/data/market_feeder/health.json"
echo "  LIVE untouched · DRYRUN/SHADOW untouched"
