#!/usr/bin/env bash
# Start M1 gapcore LIVE (signal + Go bridge). Refuses unless GO_M1_LIVE.flag is
# status=ACTIVE wire=YES and confirm token is M1_P1_ONLY or M1_P1_P2.
set -euo pipefail
ROOT_AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
ROOT_GC="${GAPCORE_ROOT:-/home/azureuser/gapcore-platform}"
cd "$ROOT_GC"

FLAG="$ROOT_AG/data/GO_M1_LIVE.flag"
CONFIRM_GO="${1:-}"
SLOTS_ARG="${2:-}"

status="$(awk -F= '/^status=/{print $2}' "$FLAG" | tr -d '[:space:]')"
wire="$(awk -F= '/^wire=/{print $2}' "$FLAG" | tr -d '[:space:]')"
enabled_slots="$(awk -F= '/^enabled_slots=/{print $2}' "$FLAG" | tr -d '[:space:]')"
max_gross_btc="$(awk -F= '/^max_gross_btc=/{print $2}' "$FLAG" | tr -d '[:space:]')"
lot_btc="$(awk -F= '/^lot_btc=/{print $2}' "$FLAG" | tr -d '[:space:]')"

if [[ "$CONFIRM_GO" != "M1_P1_ONLY" && "$CONFIRM_GO" != "M1_P1_P2" ]]; then
  echo "REFUSE_START status=$status wire=$wire confirm=$CONFIRM_GO (need ACTIVE + YES + M1_P1_ONLY|M1_P1_P2)" >&2
  exit 2
fi
if [[ "$status" != "ACTIVE" || "$wire" != "YES" ]]; then
  echo "REFUSE_START status=$status wire=$wire confirm=$CONFIRM_GO (need ACTIVE + YES + M1_P1_ONLY|M1_P1_P2)" >&2
  exit 2
fi

if [[ -z "$enabled_slots" ]]; then
  if [[ "$CONFIRM_GO" == "M1_P1_ONLY" ]]; then
    enabled_slots="P1_MS1_CSR521"
  else
    enabled_slots="P1_MS1_CSR521|P2_VR1_3STATE"
  fi
fi
if [[ -n "$SLOTS_ARG" ]]; then
  enabled_slots="$SLOTS_ARG"
fi
if [[ -z "$max_gross_btc" ]]; then
  if [[ "$CONFIRM_GO" == "M1_P1_ONLY" ]]; then
    max_gross_btc="0.001"
  else
    max_gross_btc="0.002"
  fi
fi
if [[ -z "$lot_btc" ]]; then
  lot_btc="0.001"
fi

if [[ -f "$ROOT_AG/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_AG/.env"
  set +a
fi
if [[ -z "${BITFLYER_API_KEY:-}" || -z "${BITFLYER_API_SECRET:-}" ]]; then
  echo "FATAL: BITFLYER_API_KEY/SECRET missing" >&2
  exit 1
fi

# Prevent duplicate launch
if pgrep -af 'm1-live-bridge|m1_gapcore_signal.py' | grep -vE 'pgrep|start_m1_gapcore_live' >/dev/null 2>&1; then
  echo "REFUSE_START: m1-live-bridge or m1_gapcore_signal.py already running" >&2
  pgrep -af 'm1-live-bridge|m1_gapcore_signal.py' || true
  exit 4
fi

mkdir -p "$ROOT_GC/logs/m1-live" "$ROOT_AG/logs" "$ROOT_AG/data/audit"

# Clean stale UDS if unattached
if [[ -S /tmp/gapcore_m1.sock ]]; then
  if ! ss -xlp 2>/dev/null | grep -q gapcore_m1.sock; then
    rm -f /tmp/gapcore_m1.sock
    echo "STALE_UDS_REMOVED /tmp/gapcore_m1.sock"
  else
    echo "FATAL: /tmp/gapcore_m1.sock already attached" >&2
    exit 5
  fi
fi
rm -f /tmp/gapcore_m1.sock

echo "BUILD m1-live-bridge"
nice -n 19 ionice -c 3 go build -o "$ROOT_GC/bin/m1-live-bridge" ./cmd/m1-live-bridge

BRIDGE_LOG="$ROOT_GC/logs/m1-live/bridge.out"
SIGNAL_LOG="$ROOT_AG/logs/m1_gapcore_signal_live.out"
: > "$BRIDGE_LOG"
: > "$SIGNAL_LOG"

echo "START_BRIDGE slots=$enabled_slots max_gross_btc=$max_gross_btc lot_btc=$lot_btc confirm=$CONFIRM_GO"
nice -n 19 ionice -c 3 "$ROOT_GC/bin/m1-live-bridge" \
  -uds /tmp/gapcore_m1.sock \
  -state /tmp/gapcore_m1_state.json \
  -state-dir /tmp/gapcore-m1-live \
  -live-flag "$FLAG" \
  -confirm-go "$CONFIRM_GO" \
  -staged=false \
  -slots "$enabled_slots" \
  -max-gross-btc "$max_gross_btc" \
  -log "$ROOT_GC/logs/m1-live/bridge.log" \
  >"$BRIDGE_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/m1_gapcore_live_bridge.pid"
echo "BRIDGE_PID=$(cat "$ROOT_AG/data/m1_gapcore_live_bridge.pid")"

sleep 2
if ! kill -0 "$(cat "$ROOT_AG/data/m1_gapcore_live_bridge.pid")" 2>/dev/null; then
  echo "FATAL: m1-live-bridge exited early" >&2
  tail -n 80 "$BRIDGE_LOG" >&2 || true
  exit 6
fi

PY="${ROOT_AG}/venv/bin/python3"
if [[ ! -x "$PY" ]]; then
  PY="python3"
fi
echo "START_SIGNAL slots=$enabled_slots py=$PY"
nice -n 19 ionice -c 3 "$PY" "$ROOT_AG/scripts/live/m1_gapcore_signal.py" \
  --uds /tmp/gapcore_m1.sock \
  --state /tmp/gapcore_m1_state.json \
  --feeder-sock /tmp/agy_feeder_live.sock \
  --slots "$enabled_slots" \
  >"$SIGNAL_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/m1_gapcore_signal_live.pid"
echo "SIGNAL_PID=$(cat "$ROOT_AG/data/m1_gapcore_signal_live.pid")"

echo "STARTED_NOW bridge_pid=$(cat "$ROOT_AG/data/m1_gapcore_live_bridge.pid") signal_pid=$(cat "$ROOT_AG/data/m1_gapcore_signal_live.pid") slots=$enabled_slots"
