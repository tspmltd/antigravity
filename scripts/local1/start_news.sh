#!/usr/bin/env bash
# Local-1 Mac: start NEWS (TDnet) with AgentMarketSource via AGENT_MARKET_ROOT.
# No bitFlyer. Confirm smoke OK first.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/scripts/local1/env.local1" ]] && source "$ROOT/scripts/local1/env.local1"

: "${AGENT_MARKET_ROOT:?set AGENT_MARKET_ROOT to Feeder mirror}"
export AGENT_MARKET_ROOT
export ENABLE_TDNET_X_POST="${ENABLE_TDNET_X_POST:-false}"
export PYTHONPATH="$ROOT:${PYTHONPATH:-}"

cd "$ROOT"
python3 -m scripts.ops.local_agent_market_smoke
LOG="$ROOT/logs/local1_news_tdnet.log"
PIDF="$ROOT/data/local1_news_tdnet.pid"
mkdir -p "$ROOT/logs" "$ROOT/data"

if [[ -f "$PIDF" ]] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "NEWS already running pid=$(cat "$PIDF")"
  exit 0
fi

nohup python3 -u -m news_pipeline.tdnet_sentinel >>"$LOG" 2>&1 &
echo $! >"$PIDF"
echo "NEWS(TDnet) started pid=$(cat "$PIDF") log=$LOG AGENT_MARKET_ROOT=$AGENT_MARKET_ROOT"
