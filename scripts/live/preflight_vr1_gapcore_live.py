#!/usr/bin/env python3
"""Pre-flight for VR1 gapcore LIVE — private REST read-only checks. No orders."""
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

WIRE = "NO"  # this checker does not wire orders
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

AG = Path("/home/azureuser/antigravity")
MIN_COLLATERAL_JPY = 3000.0
PRODUCT = "FX_BTC_JPY"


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
    q = ""
    if params:
        q = "?" + urllib.parse.urlencode(params)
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


def main() -> int:
    _load_env()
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
            net += float(p.get("size") or 0.0) * (1.0 if str(p.get("side")).upper() == "BUY" else -1.0)
    active_n = len(orders) if isinstance(orders, list) else -1

    # competing live processes
    out = subprocess.check_output(
        ["bash", "-lc", "pgrep -af 'wobimm-live-bridge|vr1-live-bridge|run_wobimm_live|run_wobimm4x2_prot_live|run_ms1_wobi_live' || true"],
        text=True,
    )
    competing = [
        ln
        for ln in out.splitlines()
        if ln.strip() and "preflight_vr1" not in ln and "pgrep" not in ln
    ]

    ok_orders = active_n == 0
    ok_flat = abs(net) < 0.0005
    ok_col = col >= MIN_COLLATERAL_JPY
    ok_proc = len(competing) == 0

    print(f"PREFLIGHT collateral_jpy={col:.4f} min={MIN_COLLATERAL_JPY}")
    print(f"PREFLIGHT net_position_btc={net:.8f}")
    print(f"PREFLIGHT active_orders={active_n}")
    print(f"PREFLIGHT competing_procs={competing}")
    print(
        f"PREFLIGHT checks ACTIVE_ORDERS_0={ok_orders} FLAT={ok_flat} "
        f"COLLATERAL_OK={ok_col} NO_COMPETING={ok_proc}"
    )
    if ok_orders and ok_flat and ok_col and ok_proc:
        print("PREFLIGHT_PASS")
        return 0
    print("PREFLIGHT_FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
