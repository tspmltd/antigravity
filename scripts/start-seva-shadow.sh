#!/bin/bash
# CSR-EV002: Start SEVA Shadow Runner (WIRE=NO)
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$DIR/data/seva_shadow.pid"
STOP_FLAG="$DIR/data/SEVA_SHADOW_STOP.flag"
LOG_FILE="$DIR/logs/seva_shadow.log"

rm -f "$STOP_FLAG"

if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if kill -0 "$PID" 2>/dev/null; then
        echo "SEVA Shadow Runner is already running (PID: $PID)"
        exit 0
    else
        rm -f "$PID_FILE"
    fi
fi

echo "Starting SEVA Shadow Runner (CSR-EV002, WIRE=NO)..."
mkdir -p "$DIR/logs" "$DIR/data"
cd "$DIR"
nohup env PYTHONPATH="$DIR" "$DIR/venv/bin/python3" "$DIR/antigravity/quant_pipeline/run_seva_shadow.py" \
    --interval 1.0 \
    --report-interval 900.0 \
    --source shared_feeder >> "$LOG_FILE" 2>&1 &

sleep 3

if [ -f "$PID_FILE" ]; then
    NEW_PID=$(cat "$PID_FILE")
    echo "SEVA Shadow Runner successfully started (PID: $NEW_PID)"
    echo "Log: $LOG_FILE"
    echo "State: $DIR/data/seva_shadow_state.json"
else
    echo "Failed to start SEVA Shadow Runner. Check $LOG_FILE"
    exit 1
fi
