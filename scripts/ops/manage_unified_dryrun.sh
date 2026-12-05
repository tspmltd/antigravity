#!/usr/bin/env bash
# Unified DRYRUN Platform Management Script
# Usage:
#   ./manage_unified_dryrun.sh start    # Stops legacy processes and starts unified platform
#   ./manage_unified_dryrun.sh stop     # Stops unified platform
#   ./manage_unified_dryrun.sh status   # Shows running status and leaderboard summary
#   ./manage_unified_dryrun.sh report   # Displays current leaderboard table

set -euo pipefail

ROOT_DIR="/home/azureuser/antigravity"
PYTHON="${ROOT_DIR}/venv/bin/python3"
PID_FILE="${ROOT_DIR}/data/unified_dryrun_platform.pid"
LOG_FILE="${ROOT_DIR}/data/mm_research/unified_dryrun/platform.log"
LEADERBOARD="${ROOT_DIR}/data/mm_research/unified_dryrun/leaderboard.md"

mkdir -p "$(dirname "${LOG_FILE}")"

stop_legacy() {
    echo "=== Stopping legacy individual dryrun processes ==="
    pkill -9 -f "run_dryrun_wobimm" 2>/dev/null || true
    pkill -9 -f "run_dryrun_ms1" 2>/dev/null || true
    pkill -9 -f "run_dryrun_ms2" 2>/dev/null || true
    pkill -9 -f "run_dryrun_abs1" 2>/dev/null || true
    pkill -9 -f "run_dryrun_tf1" 2>/dev/null || true
    pkill -9 -f "run_dryrun_tf2" 2>/dev/null || true
    pkill -9 -f "run_dryrun_vr1" 2>/dev/null || true
    echo "Legacy processes stopped."
}

start_platform() {
    if [ -f "${PID_FILE}" ]; then
        PID=$(cat "${PID_FILE}")
        if kill -0 "${PID}" 2>/dev/null; then
            echo "Unified DRYRUN Platform is already running with PID ${PID}."
            return 0
        fi
        rm -f "${PID_FILE}"
    fi

    stop_legacy
    echo "=== Starting Unified Multi-Strategy DRYRUN Platform ==="
    export PYTHONPATH="${ROOT_DIR}"
    export ENABLE_REAL_TRADING=false

    setsid nohup nice -n 10 "${PYTHON}" -u -m antigravity.quant_pipeline.run_unified_dryrun_platform \
        --interval 1.0 \
        --report-interval 1800 \
        >> "${LOG_FILE}" 2>&1 < /dev/null &
    
    NEW_PID=$!
    disown "${NEW_PID}" 2>/dev/null || true
    echo "${NEW_PID}" > "${PID_FILE}"
    echo "Started with PID ${NEW_PID}. Log: ${LOG_FILE}"
    sleep 2
    if kill -0 "${NEW_PID}" 2>/dev/null; then
        echo "SUCCESS: Platform is active and healthy."
    else
        echo "ERROR: Platform failed to start. Recent log:"
        tail -n 20 "${LOG_FILE}"
        return 1
    fi
}

stop_platform() {
    if [ -f "${PID_FILE}" ]; then
        PID=$(cat "${PID_FILE}")
        echo "Stopping Unified DRYRUN Platform (PID ${PID})..."
        kill -TERM "${PID}" 2>/dev/null || true
        for _ in {1..10}; do
            if ! kill -0 "${PID}" 2>/dev/null; then
                break
            fi
            sleep 0.5
        done
        rm -f "${PID_FILE}"
        echo "Stopped."
    else
        echo "PID file not found. Process may not be running."
        pkill -f "run_unified_dryrun_platform" 2>/dev/null || true
    fi
}

status_platform() {
    echo "=== Unified DRYRUN Platform Status ==="
    if [ -f "${PID_FILE}" ] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
        PID=$(cat "${PID_FILE}")
        echo "Status: RUNNING (PID ${PID})"
        ps -p "${PID}" -o pid,ni,%cpu,%mem,etime,cmd
    else
        echo "Status: STOPPED"
    fi
    echo ""
    if [ -f "${LEADERBOARD}" ]; then
        echo "=== Current Leaderboard Snapshot ==="
        head -n 25 "${LEADERBOARD}"
    fi
}

case "${1:-status}" in
    start)
        start_platform
        ;;
    stop)
        stop_platform
        ;;
    restart)
        stop_platform
        sleep 1
        start_platform
        ;;
    status)
        status_platform
        ;;
    report)
        if [ -f "${LEADERBOARD}" ]; then
            cat "${LEADERBOARD}"
        else
            echo "Leaderboard not generated yet."
        fi
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|report}"
        exit 1
        ;;
esac
