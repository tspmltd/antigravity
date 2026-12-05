#!/usr/bin/env bash
# Start gapcore LIVE VR1 only (signal + Go bridge + 30-trade monitor).
# Never starts run_wobimm*_live.py / Python Private OMS.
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

mkdir -p "$ROOT_GC/logs/vr1-live" "$ROOT_AG/logs" \
  "$ROOT_AG/data/mm_research/vr1_gapcore_live" "$ROOT_AG/data/audit"
rm -f /tmp/gapcore_vr1.sock

python3 - <<'PY'
import json, time
from pathlib import Path
Path("/tmp/gapcore_vr1_state.json").write_text(json.dumps({
  "actual": 0, "pending": 0, "required": 0, "target": 0, "would_submit": 0,
  "strategy_id": "VR1", "product_code": "FX_BTC_JPY", "mode": "LIVE",
  "child_order_type": "LIMIT", "lot_size_btc": 0.001, "max_entry_lots": 1,
  "halted": False, "halt_reason": "", "consec_losses": 0, "target_revision": 0,
  "target_reason": "seed", "ts_ms": int(time.time() * 1000),
}, indent=2) + "\n")
print("STATE_SEED_WRITTEN")
PY

cat > "$ROOT_AG/data/GO_VR1_LIVE.flag" <<EOF
GO VR1 LIVE
status=ACTIVE
set=1
operator=human
reason=gapcore_vr1_live_0p001_canary_collateral_3000
strategy=VR1
size=0.001
wire=YES
maker=LIMIT
min_collateral_jpy=3000.0
auto_apply_live=false
started_jst=$(TZ=Asia/Tokyo date +%Y-%m-%dT%H:%M:%S%z)
exec_core=gapcore-vr1-live-bridge
signal=vr1_gapcore_signal.py
monitor=monitor_vr1_gapcore_live.sh
EOF

nice -n 19 ionice -c 3 go build -o "$ROOT_GC/bin/vr1-live-bridge" ./cmd/vr1-live-bridge

BRIDGE_LOG="$ROOT_GC/logs/vr1-live/bridge.out"
SIGNAL_LOG="$ROOT_AG/logs/vr1_gapcore_signal_live.out"
MON_LOG="$ROOT_AG/logs/vr1_gapcore_monitor.out"
: > "$BRIDGE_LOG"
: > "$SIGNAL_LOG"
: > "$MON_LOG"

export WOBIMM_DISCORD_NOTIFY=1
export VR1_DISCORD_NOTIFY=1

nice -n 19 ionice -c 3 "$ROOT_GC/bin/vr1-live-bridge" \
  -uds /tmp/gapcore_vr1.sock \
  -state /tmp/gapcore_vr1_state.json \
  -nonstop \
  -max-trades 0 \
  -max-duration 0 \
  -discord-webhook "https://discord.com/api/webhooks/1571953699109212260/e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR" \
  -trade-ledger "$ROOT_AG/data/mm_research/vr1_gapcore_live/paired_ledger.jsonl" \
  -log "$ROOT_GC/logs/vr1-live/bridge.log" \
  >"$BRIDGE_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/vr1_gapcore_live_bridge.pid"
echo "BRIDGE_PID=$(cat "$ROOT_AG/data/vr1_gapcore_live_bridge.pid")"

sleep 2

nice -n 19 ionice -c 3 "$ROOT_AG/venv/bin/python" "$ROOT_AG/scripts/live/vr1_gapcore_signal.py" \
  --uds /tmp/gapcore_vr1.sock \
  --state /tmp/gapcore_vr1_state.json \
  --heartbeat \
  --interval 0.5 \
  >"$SIGNAL_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/vr1_gapcore_signal.pid"
echo "SIGNAL_PID=$(cat "$ROOT_AG/data/vr1_gapcore_signal.pid")"

nice -n 19 ionice -c 3 bash "$ROOT_AG/scripts/live/monitor_vr1_gapcore_live.sh" \
  >"$MON_LOG" 2>&1 &
echo $! > "$ROOT_AG/data/vr1_gapcore_monitor.pid"
echo "MONITOR_PID=$(cat "$ROOT_AG/data/vr1_gapcore_monitor.pid")"
echo "START_OK"
