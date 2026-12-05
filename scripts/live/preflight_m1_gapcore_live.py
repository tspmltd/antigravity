#!/usr/bin/env python3
"""Read-only pre-flight for M1 gapcore LIVE — no orders, no service restarts."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False and AUTO_APPLY_LIVE is False

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
MIN_COLLATERAL_JPY = 3000.0
PRODUCT = "FX_BTC_JPY"
FLAG = AG / "data" / "GO_M1_LIVE.flag"
SHADOW_HB = AG / "data" / "live" / "unified_shadow" / "heartbeat.json"


def _load_env() -> None:
    env = AG / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _bf_private(path: str, params: dict | None = None) -> object:
    key = os.environ["BITFLYER_API_KEY"]
    secret = os.environ["BITFLYER_API_SECRET"]
    ts = str(int(time.time()))
    body = ""
    method = "GET"
    q = "?" + urllib.parse.urlencode(params) if params else ""
    text = ts + method + path + q + body
    sign = hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        "https://api.bitflyer.com" + path + q,
        headers={
            "ACCESS-KEY": key,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-SIGN": sign,
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def _parse_flag(path: Path) -> dict:
    out: dict = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _shadow_forward_gate() -> tuple[bool, str]:
    """Best-effort Shadow forward status (N>=30 gate is operator-owned)."""
    if not SHADOW_HB.exists():
        return False, "shadow_heartbeat_missing"
    try:
        hb = json.loads(SHADOW_HB.read_text())
    except Exception as e:
        return False, f"shadow_heartbeat_unreadable:{e}"
    entries = int(((hb.get("lane_b") or {}).get("lane_b_entries")) or hb.get("lane_b_entries") or 0)
    # Forward gate not yet PASS unless N>=30 closed trades logged post-1s-sync.
    # Report status only; do not invent PASS.
    if entries >= 30:
        return True, f"shadow_entries={entries} (entries_ge_30; closed_N_UNVERIFIED)"
    return False, f"shadow_entries={entries} NEED_MORE_DATA_for_N_ge_30"


def main() -> int:
    _load_env()
    flag = _parse_flag(FLAG)
    print(
        f"PREFLIGHT flag_status={flag.get('status')} wire={flag.get('wire')} "
        f"live={flag.get('live')} auto_apply_live={flag.get('auto_apply_live')}"
    )
    status_u = str(flag.get("status", "")).upper()
    wire_u = str(flag.get("wire", "")).upper()
    live_u = str(flag.get("live", "")).upper()
    staged_ok = status_u == "STAGED" and wire_u == "NO" and live_u == "OFF"
    active_ok = (
        status_u == "ACTIVE"
        and wire_u == "YES"
        and str(flag.get("auto_apply_live", "")).lower() == "false"
        and str(flag.get("enabled_slots", "")) == "P1_MS1_CSR521"
    )
    flag_gate_ok = staged_ok or active_ok
    print(f"PREFLIGHT staged_gate_ok={staged_ok} active_p1_only_ok={active_ok}")

    if not os.environ.get("BITFLYER_API_KEY") or not os.environ.get("BITFLYER_API_SECRET"):
        print("PREFLIGHT_FAIL missing BITFLYER_API_KEY/SECRET")
        return 2

    collateral = _bf_private("/v1/me/getcollateral")
    positions = _bf_private("/v1/me/getpositions", {"product_code": PRODUCT})
    orders = _bf_private(
        "/v1/me/getchildorders",
        {"product_code": PRODUCT, "child_order_state": "ACTIVE"},
    )

    col = float(collateral.get("collateral") or 0.0)
    net = 0.0
    if isinstance(positions, list):
        for p in positions:
            net += float(p.get("size") or 0.0) * (
                1.0 if str(p.get("side")).upper() == "BUY" else -1.0
            )
    active_n = len(orders) if isinstance(orders, list) else -1

    out = subprocess.check_output(
        [
            "bash",
            "-lc",
            "pgrep -af 'm1-live-bridge|vr1-live-bridge|wobimm-live-bridge|"
            "run_wobimm_live|agy-runtime100-live|gapcore-tf-live' || true",
        ],
        text=True,
    )
    competing = [
        ln
        for ln in out.splitlines()
        if ln.strip()
        and "preflight_m1" not in ln
        and "pgrep" not in ln
    ]

    # LIVE×3 must remain inactive/disabled (is-enabled returns rc=1 when disabled)
    live_units = (
        subprocess.run(
            [
                "bash",
                "-lc",
                "systemctl is-active gapcore-tf-live.service agy-tf-brain.service "
                "agy-runtime100-live.service; "
                "systemctl is-enabled gapcore-tf-live.service agy-tf-brain.service "
                "agy-runtime100-live.service || true",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .splitlines()
    )
    live_ok = live_units[:3] == ["inactive", "inactive", "inactive"] and live_units[3:6] == [
        "disabled",
        "disabled",
        "disabled",
    ]
    shadow_active = (
        subprocess.check_output(
            ["systemctl", "is-active", "agy-runtime100-shadow.service"], text=True
        ).strip()
        == "active"
    )

    gate_ok, gate_msg = _shadow_forward_gate()

    ok_orders = active_n == 0
    ok_flat = abs(net) < 0.0005
    ok_col = col >= MIN_COLLATERAL_JPY
    ok_proc = len(competing) == 0

    print(f"PREFLIGHT collateral_jpy={col:.4f} min={MIN_COLLATERAL_JPY}")
    print(f"PREFLIGHT net_position_btc={net:.8f}")
    print(f"PREFLIGHT active_orders={active_n}")
    print(f"PREFLIGHT competing_procs={competing}")
    print(f"PREFLIGHT LIVE_x3_inactive_disabled={live_ok} raw={live_units}")
    print(f"PREFLIGHT shadow_active={shadow_active}")
    print(f"PREFLIGHT shadow_forward_gate={gate_msg}")
    print(
        f"PREFLIGHT checks ACTIVE_ORDERS_0={ok_orders} NET_POSITION_BTC_0={ok_flat} "
        f"COLLATERAL_OK={ok_col} NO_COMPETING_LIVE={ok_proc} FLAG_GATE={flag_gate_ok}"
    )
    # Read-only: PASS venue flat checks even if shadow N gate incomplete.
    # Competing m1 procs are OK only when stopping them is caller's job; for restart
    # preflight expect NO_COMPETING_LIVE after stop.
    if ok_orders and ok_flat and ok_col and ok_proc and live_ok and shadow_active and flag_gate_ok:
        tag = "STAGED" if staged_ok else "ACTIVE_P1_ONLY"
        print(
            f"PREFLIGHT_PASS_{tag} (venue_flat; shadow_N_gate=" + gate_msg + ")"
        )
        return 0
    print("PREFLIGHT_FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
