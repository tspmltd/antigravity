#!/usr/bin/env bash
# Start gapcore LIVE WOBIMM4x2_PROT (signal + Go bridge + nonstop RD daemon).
# Never starts run_wobimm4x2_prot_live.py.
set -euo pipefail
ROOT_AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
ROOT_GC="${GAPCORE_ROOT:-/home/azureuser/gapcore-platform}"
cd "$ROOT_GC"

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

mkdir -p "$ROOT_GC/logs/wobimm-live" "$ROOT_AG/logs" "$ROOT_AG/data" \
  "$ROOT_AG/data/mm_research/wobimm4x2_prot_live" "$ROOT_AG/data/audit"
rm -f /tmp/gapcore_wobimm.sock
python3 - <<'PY'
import json, time
from pathlib import Path
Path("/tmp/gapcore_wobimm_state.json").write_text(json.dumps({
  "actual": 0, "pending": 0, "required": 0, "target": 0, "would_submit": 0,
  "strategy_id": "WOBIMM4x2_PROT", "product_code": "FX_BTC_JPY", "mode": "LIVE",
  "child_order_type": "LIMIT", "lot_size_btc": 0.001, "max_entry_lots": 1,
  "halted": False, "halt_reason": "", "consec_losses": 0, "target_revision": 0,
  "target_reason": "seed", "ts_ms": int(time.time() * 1000),
}, indent=2) + "\n")
print("STATE_SEED_WRITTEN")
PY

cat > "$ROOT_AG/data/GO_WOBIMM_LIVE.flag" <<EOF
GO WOBIMM LIVE
status=ACTIVE
set=1
operator=human
reason=gapcore_live_nonstop_cycle1
strategy=WOBIMM4x2_PROT
size=0.001
wire=YES
maker=LIMIT
started_jst=$(TZ=Asia/Tokyo date +%Y-%m-%dT%H:%M:%S%z)
exec_core=gapcore-wobimm-live-bridge
signal=wobimm_gapcore_signal.py
rd_daemon=wobimm_gapcore_rd_daemon.py
EOF

# rebuild LIVE binary (exposure fix)
nice -n 19 ionice -c 3 go build -o "$ROOT_GC/bin/wobimm-live-bridge" ./cmd/wobimm-live-bridge

BRIDGE_LOG="$ROOT_GC/logs/wobimm-live/bridge.out"
SIGNAL_LOG="$ROOT_AG/logs/wobimm_gapcore_signal_live.out"
DAEMON_LOG="$ROOT_AG/logs/wobimm_gapcore_rd_daemon.out"
: > "$BRIDGE_LOG"
: > "$SIGNAL_LOG"
: > "$DAEMON_LOG"

export WOBIMM_DISCORD_NOTIFY=1

nice -n 19 ionice -c 3 "$ROOT_GC/bin/wobimm-live-bridge" \
  -uds /tmp/gapcore_wobimm.sock \
  -state /tmp/gapcore_wobimm_state.json \
  -nonstop \
  -max-trades 0 \
  -max-duration 0 \
  -trade-ledger "$ROOT_AG/data/mm_research/wobimm4x2_prot_live/paired_ledger.jsonl" \
  -log "$ROOT_GC/logs/wobimm-live/bridge.log" \
  >"$BRIDGE_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/wobimm_gapcore_live_bridge.pid"
echo "BRIDGE_PID=$(cat "$ROOT_AG/data/wobimm_gapcore_live_bridge.pid")"

sleep 2

nice -n 19 ionice -c 3 "$ROOT_AG/venv/bin/python" "$ROOT_AG/scripts/live/wobimm_gapcore_signal.py" \
  --uds /tmp/gapcore_wobimm.sock \
  --state /tmp/gapcore_wobimm_state.json \
  --heartbeat \
  --interval 0.5 \
  >"$SIGNAL_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/wobimm_gapcore_signal.pid"
echo "SIGNAL_PID=$(cat "$ROOT_AG/data/wobimm_gapcore_signal.pid")"

nice -n 19 ionice -c 3 "$ROOT_AG/venv/bin/python" "$ROOT_AG/scripts/live/wobimm_gapcore_rd_daemon.py" \
  >"$DAEMON_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/wobimm_gapcore_rd_daemon.pid"
echo "RD_DAEMON_PID=$(cat "$ROOT_AG/data/wobimm_gapcore_rd_daemon.pid")"
echo "START_OK"
