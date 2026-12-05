#!/usr/bin/env python3
"""Local Track smoke: verify AgentMarketSource against Feeder IPC (Azure or mirrored).

Usage on 2017 Mac / Main PC after syncing Feeder files:
  AGENT_MARKET_ROOT=/path/to/feeder_mirror \\
    python3 -m scripts.ops.local_agent_market_smoke

No bitFlyer. No orders. Exit 0 iff market.latest/stale/health readable.
"""
from __future__ import annotations

import json
import sys

from antigravity.quant_pipeline.agent_market_source import (
    AgentMarketSource,
    resolve_feeder_paths,
    reset_default_market,
)


def main() -> int:
    reset_default_market()
    paths = resolve_feeder_paths()
    m = AgentMarketSource()
    report = {
        "paths": {k: str(v) for k, v in paths.items()},
        "stale": m.stale(),
        "board_age_ms": m.board_age(),
        "latest_mid": (m.latest() or {}).get("mid"),
        "health_connected": m.health().get("connected"),
        "exec_peek": len(m.executions(drain=False, max_rows=10)),
        "ok": False,
    }
    report["ok"] = (
        report["health_connected"] is True
        and report["stale"] is False
        and report["latest_mid"] is not None
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
