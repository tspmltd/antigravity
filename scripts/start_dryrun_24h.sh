#!/usr/bin/env bash
# Start DRYRUN only. Never starts LIVE. Never touches SHADOW / market feeder.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

LOG_FILE="$DIR/logs/dryrun_umm_tf2bp_24h.log"
PID_FILE="$DIR/data/dryrun_umm_tf2bp.pid"
# D3 default: shared_feeder. Rollback: MARKET_SOURCE=live_board_feed ./scripts/start_dryrun_24h.sh
MARKET_SOURCE="${MARKET_SOURCE:-shared_feeder}"

# 既存プロセスがあれば停止（DRYRUN のみ）
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if ps -p "$OLD_PID" > /dev/null 2>&1; then
        echo "Existing dryrun process $OLD_PID is running. Stopping..."
        kill "$OLD_PID" || true
        sleep 2
    fi
fi
# Also stop any stray dryrun (watchdog may own it). Use -9 so we don't leave
# two writers on the same log (double-counted TF2B entries).
for pid in $(pgrep -f 'antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h' || true); do
    echo "Stopping dryrun pid=$pid"
    kill "$pid" 2>/dev/null || true
done
sleep 1
for pid in $(pgrep -f 'antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h' || true); do
    echo "Force-killing dryrun pid=$pid"
    kill -9 "$pid" 2>/dev/null || true
done
# Brief window for watchdog not to race; it will adopt if we die later.
sleep 2
if pgrep -f 'antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h' >/dev/null; then
    echo "WARNING: dryrun still alive after kill; aborting start to avoid duplicates"
    pgrep -af 'antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h' || true
    exit 1
fi

echo "Starting 24-hour UMM & TF2BP Dry-run observation..."
echo "  MARKET_SOURCE=$MARKET_SOURCE"
mkdir -p "$DIR/logs" "$DIR/data"

export MARKET_SOURCE
nohup "$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.run_dryrun_umm_tf2bp_24h \
    --symbol FX_BTC_JPY \
    --hours 24.0 \
    --interval 2.0 \
    --report-interval 900.0 \
    --market-source "$MARKET_SOURCE" \
    >> "$LOG_FILE" 2>&1 &

PID=$!
disown "$PID" || true
echo "$PID" > "$PID_FILE"
echo "✅ Started successfully with PID $PID"
echo "  LIVE untouched · SHADOW untouched · feeder untouched"
echo "  Rollback: MARKET_SOURCE=live_board_feed $0"
