#!/usr/bin/env bash
# Session monitor: 30 trades / 60m / kill → Discord SESSION_EVAL, stop children.
set -euo pipefail
ROOT_AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
ROOT_GC="${GAPCORE_ROOT:-/home/azureuser/gapcore-platform}"
WEBHOOK="${WOBIMM_DISCORD_WEBHOOK:-https://discord.com/api/webhooks/1571953699109212260/e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR}"
BRIDGE_LOG="$ROOT_GC/logs/wobimm-live/bridge.log"
STATE=/tmp/gapcore_wobimm_state.json
START_EPOCH=$(date +%s)
MAX_SEC=$((60*60))
MAX_TRADES=30

post_discord() {
  local msg="$1"
  local code
  code=$(curl -sS -o /tmp/wobimm_discord_mon_resp.txt -w '%{http_code}' \
    -H 'Content-Type: application/json' \
    -d "$(python3 -c 'import json,sys; print(json.dumps({"username":"gapcore-wobimm-LIVE","content":sys.argv[1]}))' "$msg")" \
    "$WEBHOOK" || echo 000)
  echo "MONITOR_DISCORD http_status=$code"
}

stop_all() {
  local reason="$1"
  echo "MONITOR_STOP reason=$reason"
  for f in wobimm_gapcore_signal.pid wobimm_gapcore_live_bridge.pid; do
    p="$ROOT_AG/data/$f"
    if [[ -f "$p" ]]; then
      pid=$(cat "$p" || true)
      if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid" 2>/dev/null || true
      fi
    fi
  done
  # also pkill by name (never touch run_wobimm4x2_prot_live)
  pkill -f 'bin/wobimm-live-bridge' 2>/dev/null || true
  pkill -f 'scripts/live/wobimm_gapcore_signal.py' 2>/dev/null || true
  cat > "$ROOT_AG/data/GO_WOBIMM_LIVE.flag" <<EOF
GO WOBIMM LIVE
status=STOPPED
set=0
operator=monitor
reason=gapcore_live_cycle1_end:${reason}
strategy=WOBIMM4x2_PROT
size=0.001
wire=YES
maker=LIMIT
stopped_jst=$(TZ=Asia/Tokyo date +%Y-%m-%dT%H:%M:%S%z)
EOF
}

echo "MONITOR_START max_trades=$MAX_TRADES max_sec=$MAX_SEC"
while true; do
  now=$(date +%s)
  elapsed=$((now-START_EPOCH))
  trades=0
  if [[ -f "$BRIDGE_LOG" ]]; then
    trades=$(rg -c 'LIVE_FILL .* trades=' "$BRIDGE_LOG" 2>/dev/null || echo 0)
    # prefer SESSION trades counter from last LIVE_FILL line
    last=$(rg 'LIVE_FILL .* trades=' "$BRIDGE_LOG" 2>/dev/null | tail -1 || true)
    if [[ -n "$last" ]]; then
      tnum=$(echo "$last" | sed -n 's/.* trades=\([0-9][0-9]*\).*/\1/p')
      [[ -n "$tnum" ]] && trades=$tnum
    fi
  fi
  max_open="?"
  if [[ -f "$STATE" ]]; then
    max_open=$(python3 -c 'import json;d=json.load(open("/tmp/gapcore_wobimm_state.json"));print(abs(int(d.get("actual",0)))+abs(int(d.get("pending",0))))' 2>/dev/null || echo "?")
  fi
  echo "MONITOR_TICK elapsed_sec=$elapsed trades=$trades open_lots=$max_open"

  if [[ "$trades" -ge "$MAX_TRADES" ]]; then
    post_discord "[SESSION_EVAL / STOP] reason=max_trades_${MAX_TRADES} trades=$trades elapsed_sec=$elapsed open_lots=$max_open"
    stop_all "max_trades"
    exit 0
  fi
  if [[ "$elapsed" -ge "$MAX_SEC" ]]; then
    post_discord "[SESSION_EVAL / STOP] reason=max_duration trades=$trades elapsed_sec=$elapsed open_lots=$max_open"
    stop_all "max_duration"
    exit 0
  fi
  # bridge already exited?
  bpid_file="$ROOT_AG/data/wobimm_gapcore_live_bridge.pid"
  if [[ -f "$bpid_file" ]]; then
    bpid=$(cat "$bpid_file")
    if ! kill -0 "$bpid" 2>/dev/null; then
      post_discord "[SESSION_EVAL / STOP] reason=bridge_exit trades=$trades elapsed_sec=$elapsed"
      stop_all "bridge_exit"
      exit 0
    fi
  fi
  sleep 15
done
