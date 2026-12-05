#!/usr/bin/env bash
# WOBIMM4x2_PROT LIVE 5m x 12 monitor. No auto-restart on kill switch.
set -uo pipefail
AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
PY="$AG/venv/bin/python3"
MONITOR="$AG/data/mm_research/wobimm4x2_prot_live/monitor_ops_1h.jsonl"
LOG="$AG/logs/wobimm4x2_prot_monitor_ops_1h.log"
mkdir -p "$(dirname "$MONITOR")" "$AG/logs"
: > "$MONITOR"
: > "$LOG"
# Tee to log file AND keep stdout for AGENT_LOOP notifications.
exec > >(tee -a "$LOG") 2>&1
echo "MONITOR_START pid=$$ ts=$(TZ=Asia/Tokyo date '+%Y-%m-%dT%H:%M:%S%z')"

for i in $(seq 1 12); do
  nice -n 19 ionice -c 3 "$PY" - "$i" <<'PY'
import json, os, sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

JST = timezone(timedelta(hours=9))
AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
tick = int(sys.argv[1])
pidf = AG / "data" / "wobimm4x2_prot_live.pid"
gof = AG / "data" / "GO_WOBIMM_LIVE.flag"
stopf = AG / "data" / "WOBIMM_LIVE_STOP.flag"
statef = AG / "data" / "wobimm4x2_prot_live_state.json"
auditf = AG / "data" / "mm_research" / "wobimm4x2_prot_live" / "audit.jsonl"
ledgerf = AG / "data" / "mm_research" / "wobimm4x2_prot_live" / "paired_ledger.jsonl"
mon = AG / "data" / "mm_research" / "wobimm4x2_prot_live" / "monitor_ops_1h.jsonl"

pid = pidf.read_text().strip() if pidf.exists() else ""
alive = 0
cmd = ""
if pid.isdigit():
    try:
        os.kill(int(pid), 0)
        alive = 1
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        alive = 0

go_txt = gof.read_text(encoding="utf-8") if gof.exists() else ""
go_active = "status=ACTIVE" in go_txt
stop_flag = stopf.exists()
state = {}
if statef.exists():
    try:
        state = json.loads(statef.read_text(encoding="utf-8"))
    except Exception:
        state = {}

for line in (AG / ".env").read_text().splitlines():
    if line.startswith("BITFLYER") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())
os.environ["ENABLE_REAL_TRADING"] = "false"
from core.bitflyer_client import BitFlyerClient
from antigravity.quant_pipeline.run_wobimm_live import _parse_venue_net

c = BitFlyerClient(enable_real_trading=False)
col = c.get_collateral() or {}
pos = c.get_positions("FX_BTC_JPY") or []
net, avg = _parse_venue_net(pos)
ords = c.get_child_orders("FX_BTC_JPY", "ACTIVE") or []

px_src = {"GETEXECUTIONS": 0, "FALLBACK": 0, "FALLBACK_EQ_ENTRY": 0, "VENUE_AVG_FALLBACK": 0, "other": 0}
if ledgerf.exists():
    for line in ledgerf.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        o = json.loads(line)
        src = o.get("px_src")
        if not src:
            continue
        if src in px_src:
            px_src[src] += 1
        else:
            px_src["other"] += 1

posts = int(state.get("posts") or 0)
cancels = int(state.get("cancels") or 0)
cxl_rate = (cancels / posts) if posts else 0.0
consec = int(state.get("consec_losses") or 0)
api_err = int(state.get("api_errors") or 0)

alerts = []
if alive == 0 or stop_flag or (not go_active):
    alerts.append("PROCESS_OR_KILL_STOP")
if consec >= 5:
    alerts.append(f"CONSEC_APPROACH_{consec}")
if api_err >= 3:
    alerts.append(f"API_ERRORS_{api_err}")

row = {
    "tick": tick,
    "of": 12,
    "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
    "alive": alive,
    "pid": pid,
    "cmd": cmd,
    "go_active": go_active,
    "stop_flag": stop_flag,
    "stop_reason": stopf.read_text(encoding="utf-8").strip() if stop_flag else "",
    "pnl_bp": state.get("pnl_bp"),
    "pnl_jpy": state.get("pnl_jpy"),
    "total_trades": state.get("total_trades"),
    "win_rate_pct": state.get("win_rate_pct"),
    "consec_losses": consec,
    "confirmed_net": state.get("confirmed_net"),
    "pos_side": state.get("pos_side"),
    "entry_px": state.get("entry_px"),
    "working": state.get("working"),
    "working_why": state.get("working_why"),
    "working_px": state.get("working_px"),
    "posts": posts,
    "cancels": cancels,
    "cxl_rate": round(cxl_rate, 4),
    "fills": state.get("fills"),
    "rejects": state.get("rejects"),
    "api_errors": api_err,
    "collateral_state": state.get("collateral"),
    "venue": {
        "net": net,
        "avg": avg,
        "n_pos": len(pos),
        "n_active": len(ords),
        "collateral": col.get("collateral"),
        "open_pnl": col.get("open_position_pnl"),
        "require_collateral": col.get("require_collateral"),
        "keep_rate": col.get("keep_rate"),
    },
    "px_src": px_src,
    "kill": state.get("kill"),
    "alerts": alerts,
}
with mon.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps(row, ensure_ascii=False) + "\n")
print(json.dumps(row, ensure_ascii=False), flush=True)
print(f"AGENT_LOOP_TICK_wobimm_ops_1h tick={tick}/12 alerts={alerts}", flush=True)
if "PROCESS_OR_KILL_STOP" in alerts:
    sys.exit(42)
sys.exit(0)
PY
  ec=$?
  if [[ $ec -eq 42 ]]; then
    echo "AGENT_LOOP_DONE_wobimm_ops_1h abort=KILL"
    exit 0
  fi
  if [[ $i -lt 12 ]]; then
    sleep 300
  fi
done

echo "AGENT_LOOP_DONE_wobimm_ops_1h complete=1"
