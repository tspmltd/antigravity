#!/usr/bin/env bash
# Local-1 Mac: start Forecast Feeder consumer soak (read-only, no orders).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/scripts/local1/env.local1" ]] && source "$ROOT/scripts/local1/env.local1"

: "${AGENT_MARKET_ROOT:?set AGENT_MARKET_ROOT to Feeder mirror}"
export AGENT_MARKET_ROOT
export PYTHONPATH="$ROOT:${PYTHONPATH:-}"
HOURS="${LOCAL1_FORECAST_HOURS:-3}"

cd "$ROOT"
python3 -m scripts.ops.local_agent_market_smoke
LOG="$ROOT/logs/local1_forecast_consumer.log"
PIDF="$ROOT/data/local1_forecast_consumer.pid"
mkdir -p "$ROOT/logs" "$ROOT/data"

if [[ -f "$PIDF" ]] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "Forecast consumer already running pid=$(cat "$PIDF")"
  exit 0
fi

nohup python3 -u -m antigravity.multi_asset.run_forecast_feeder_consumer \
  --hours "$HOURS" --interval 5 --demo-forecast-every 300 \
  >>"$LOG" 2>&1 &
echo $! >"$PIDF"
echo "Forecast consumer started pid=$(cat "$PIDF") hours=$HOURS log=$LOG"
