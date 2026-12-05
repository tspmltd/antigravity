#!/usr/bin/env bash
# VR1 LIVE monitor: fire Discord summary at 30 trades / 60m / kill-switch.
set -euo pipefail
ROOT_AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
ROOT_GC="${GAPCORE_ROOT:-/home/azureuser/gapcore-platform}"
LEDGER="$ROOT_AG/data/mm_research/vr1_gapcore_live/paired_ledger.jsonl"
DRY_LEDGER="$ROOT_AG/data/mm_research/unified_dryrun/unified_ledger.jsonl"
BRIDGE_OUT="$ROOT_GC/logs/vr1-live/bridge.out"
GO_FLAG="$ROOT_AG/data/GO_VR1_LIVE.flag"
WEBHOOK="${VR1_DISCORD_WEBHOOK:-https://discord.com/api/webhooks/1571953699109212260/e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR}"
T0=$(date +%s)
MAX_TRADES=30
MAX_MIN=60

echo "[monitor] VR1 start t0=$T0 ledger=$LEDGER"

while true; do
  sleep 15
  now=$(date +%s)
  elapsed_min=$(( (now - T0) / 60 ))
  n=0
  if [[ -f "$LEDGER" ]]; then
    n=$(wc -l < "$LEDGER" | tr -d ' ')
  fi
  halted=0
  if [[ -f "$BRIDGE_OUT" ]] && grep -qE "session_loss_|consec_loss_|max_abs_open_breach|HALT|STOP" "$BRIDGE_OUT"; then
    halted=1
  fi
  flag_status=$(grep -E '^status=' "$GO_FLAG" 2>/dev/null | head -1 | cut -d= -f2 || echo UNKNOWN)
  if [[ "$flag_status" != "ACTIVE" ]]; then
    echo "[monitor] GO flag status=$flag_status -> exit"
    break
  fi

  fire=0
  reason=""
  if (( n >= MAX_TRADES )); then fire=1; reason="trades_${n}"; fi
  if (( elapsed_min >= MAX_MIN )); then fire=1; reason="time_${elapsed_min}m"; fi
  if (( halted == 1 )); then fire=1; reason="kill_switch"; fi

  if (( fire == 1 )); then
    echo "[monitor] FIRE reason=$reason n=$n elapsed_min=$elapsed_min"
    export VR1_MON_LEDGER="$LEDGER"
    export VR1_MON_DRY="$DRY_LEDGER"
    export VR1_MON_WEBHOOK="$WEBHOOK"
    export VR1_MON_REASON="$reason"
    nice -n 19 ionice -c 3 "$ROOT_AG/venv/bin/python" - <<'PY'
import json, os, urllib.request
from pathlib import Path
from datetime import datetime, timezone, timedelta
JST = timezone(timedelta(hours=9))
ledger = Path(os.environ["VR1_MON_LEDGER"])
dry = Path(os.environ["VR1_MON_DRY"])
reason = os.environ.get("VR1_MON_REASON", "")
rows = []
if ledger.exists():
    for line in ledger.read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
rets = [float(r.get("ret_bp") or r.get("pnl_bp") or 0) for r in rows]
n = len(rets)
s = sum(rets)
dry_rets = []
if dry.exists():
    for line in dry.read_text().splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("strategy") == "VR1" and d.get("sim_model") == "liveparity_v1":
            dry_rets.append(float(d.get("ret_bp") or 0))
dry_tail = dry_rets[-max(n, 1):] if dry_rets else []
mean = (s / n) if n else 0.0
msg = (
    f"[VR1 LIVE EVAL] reason={reason} n={n} sum_bp={s:.4f}\n"
    f"live_mean={mean:.4f} dry_tail_n={len(dry_tail)} dry_sum={sum(dry_tail):.4f}\n"
    f"ts={datetime.now(JST).isoformat()}"
)
req = urllib.request.Request(
    os.environ["VR1_MON_WEBHOOK"],
    data=json.dumps({"username": "gapcore-vr1-monitor", "content": msg}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        print("DISCORD_EVAL http", resp.status)
except Exception as e:
    print("DISCORD_EVAL_ERR", e)
print(msg)
PY
    break
  fi
done
echo "[monitor] done"
