#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pre-flight for TF LIVE — private REST read-only. Never sends orders."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bitflyer_client import BitFlyerClient  # noqa: E402
from scripts.live.tf_pfill_live import PRODUCT, SIZE_BTC  # noqa: E402
from scripts.live.tf_pfill_live.gates import GO_FLAG, enabled_strategies, go_status  # noqa: E402
from scripts.live.tf_pfill_live.oms import FLAT_EPS, net_from_positions  # noqa: E402

MIN_COLLATERAL_JPY = 3000.0

# This checker itself never wires
WIRE = "NO"
assert WIRE == "NO"


def _load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> int:
    _load_env()
    if not os.environ.get("BITFLYER_API_KEY") or not os.environ.get("BITFLYER_API_SECRET"):
        print("PREFLIGHT_FAIL missing BITFLYER_API_KEY/SECRET")
        return 2

    # force dry client — never real trading in preflight
    client = BitFlyerClient(enable_real_trading=False, max_order_size=SIZE_BTC)
    # Private reads still work with keys regardless of enable_real_trading
    try:
        collateral = client.get_collateral()
        positions = client.get_positions(product_code=PRODUCT) or []
        orders = client.get_child_orders(
            product_code=PRODUCT, child_order_state="ACTIVE"
        ) or []
    except Exception as exc:
        print(f"PREFLIGHT_FAIL api_error={exc}")
        return 2

    col = float((collateral or {}).get("collateral") or 0.0)
    if not isinstance(positions, list):
        positions = []
    if not isinstance(orders, list):
        orders = []
    net, _avg = net_from_positions(positions)
    active_n = len(orders)

    out = subprocess.check_output(
        [
            "bash",
            "-lc",
            "pgrep -af 'run_tf_live|run_wobimm_live|run_wobimm4x2_prot_live|"
            "run_ms1_wobi_live|run_tf2b_wobi3_live|vr1-live-bridge|wobimm-live-bridge' || true",
        ],
        text=True,
    )
    competing = [
        ln
        for ln in out.splitlines()
        if ln.strip()
        and "preflight_tf_live" not in ln
        and "pgrep" not in ln
    ]

    ok_orders = active_n == 0
    ok_flat = abs(net) < FLAT_EPS
    ok_col = col >= MIN_COLLATERAL_JPY
    ok_proc = len(competing) == 0
    go = go_status()
    strats = enabled_strategies()

    print(f"PREFLIGHT GO_TF_LIVE.status={go} path={GO_FLAG}")
    print(f"PREFLIGHT strategies={strats}")
    print(f"PREFLIGHT collateral_jpy={col:.4f} min={MIN_COLLATERAL_JPY}")
    print(f"PREFLIGHT NET_BTC={net:.8f}")
    print(f"PREFLIGHT ACTIVE_ORDERS={active_n}")
    print(f"PREFLIGHT competing_procs={competing}")
    print(
        f"PREFLIGHT checks ACTIVE_ORDERS_0={ok_orders} NET_BTC_0={ok_flat} "
        f"COLLATERAL_OK={ok_col} NO_COMPETING_LIVE={ok_proc} "
        f"GO_STOPPED={go == 'STOPPED'}"
    )
    # Pass criteria for "ready to arm later": flat + no orders + collateral.
    # GO must remain STOPPED until human GO (reported, not fail).
    if ok_orders and ok_flat and ok_col:
        print("PREFLIGHT_PASS")
        print(
            json.dumps(
                {
                    "ACTIVE_ORDERS": active_n,
                    "NET_BTC": net,
                    "collateral_jpy": col,
                    "GO_status": go,
                    "WIRE": WIRE,
                    "competing": competing,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print("PREFLIGHT_FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
