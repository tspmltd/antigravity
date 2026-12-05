#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 LIVE emergency stop — KILL_SWITCH + flatten + systemctl stop."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bitflyer_client import BitFlyerClient  # noqa: E402
from scripts.live.m2_portfolio_live import ORDER_SIZE_BTC, PRODUCT  # noqa: E402
from scripts.live.m2_portfolio_live.gates import write_go_flag  # noqa: E402
from scripts.live.m2_portfolio_live.kill_switch import KillSwitch  # noqa: E402
from scripts.live.m2_portfolio_live.runner import (  # noqa: E402
    KILL_PATH,
    flatten_all,
    venue_snapshot,
)

OUT_DIR = ROOT / "data" / "live" / "m2_portfolio_live"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M2 LIVE emergency stop")
    ap.add_argument("--no-systemctl", action="store_true")
    ap.add_argument("--reason", default="EMERGENCY_STOP")
    args = ap.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    kill = KillSwitch(KILL_PATH)
    kill.trip(str(args.reason))
    write_go_flag(
        status="STOPPED",
        wire="NO",
        live="OFF",
        extra={"reason": str(args.reason)},
    )
    print(f"[m2_emergency] kill_tripped reason={args.reason} path={KILL_PATH}", flush=True)

    # Prefer real flatten if keys present; enable_real_trading for flatten only
    client = BitFlyerClient(enable_real_trading=True, max_order_size=ORDER_SIZE_BTC)
    try:
        snap = venue_snapshot(client)
        print(
            f"[m2_emergency] before collateral={snap['collateral_jpy']:.4f} "
            f"net={snap['net_btc']:.8f} orders={snap['active_orders']}",
            flush=True,
        )
        mid = float(snap.get("avg_entry") or 0.0) or 1.0
        flatten_all(client, armed=True, bb=mid, ba=mid)
        time.sleep(1.0)
        snap2 = venue_snapshot(client)
        print(
            f"[m2_emergency] after collateral={snap2['collateral_jpy']:.4f} "
            f"net={snap2['net_btc']:.8f} orders={snap2['active_orders']}",
            flush=True,
        )
    except Exception as exc:
        print(f"[m2_emergency] flatten_err={type(exc).__name__}:{exc}", flush=True)

    if not args.no_systemctl:
        try:
            subprocess.run(
                ["sudo", "systemctl", "stop", "agy-m2-live.service"],
                check=False,
                timeout=60,
            )
            print("[m2_emergency] systemctl stop agy-m2-live.service requested", flush=True)
        except Exception as exc:
            print(f"[m2_emergency] systemctl_err={type(exc).__name__}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
