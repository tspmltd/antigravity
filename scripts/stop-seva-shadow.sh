#!/bin/bash
# CSR-EV002: Stop SEVA Shadow Runner
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$DIR/data/seva_shadow.pid"
STOP_FLAG="$DIR/data/SEVA_SHADOW_STOP.flag"

touch "$STOP_FLAG"
echo "Stop flag placed at $STOP_FLAG"

if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    echo "Stopping SEVA Shadow Runner (PID: $PID)..."
    kill -15 "$PID" 2>/dev/null || true
    
    # Wait for process termination
    for i in {1..10}; do
        if ! kill -0 "$PID" 2>/dev/null; then
            echo "SEVA Shadow Runner stopped gracefully."
            rm -f "$PID_FILE" "$STOP_FLAG"
            exit 0
        fi
        sleep 0.5
    done
    
    echo "Process did not terminate gracefully, sending SIGKILL..."
    kill -9 "$PID" 2>/dev/null || true
    rm -f "$PID_FILE" "$STOP_FLAG"
    echo "SEVA Shadow Runner killed."
else
    echo "SEVA Shadow Runner is not running (no PID file)."
    rm -f "$STOP_FLAG"
fi
