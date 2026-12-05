# -*- coding: utf-8 -*-
"""GO_TF_EV_LIVE.flag gates — real wire only when all checks pass."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

AG_ROOT = Path("/home/azureuser/antigravity")
GO_FLAG = AG_ROOT / "data" / "GO_TF_EV_LIVE.flag"
CONFIRM_ENV = "TF_BREAKOUT_EV_LIVE_GO"
CONFIRM_TOKEN = "TF_BREAKOUT_FLOW_EV_900"
STRATEGY_ID = "TF_BREAKOUT_FLOW_EV_900"


def parse_go_flag(path: Path = GO_FLAG) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def go_status(path: Path = GO_FLAG) -> str:
    return parse_go_flag(path).get("status", "MISSING").upper()


def write_go_flag(
    *,
    status: str,
    strategy: str = STRATEGY_ID,
    size: str = "0.001",
    wire: str = "YES",
    live: str = "ON",
    auto_apply_live: str = "false",
    path: Path = GO_FLAG,
    extra: Optional[Dict[str, str]] = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"status={status}",
        f"strategy={strategy}",
        f"size={size}",
        f"wire={wire}",
        f"live={live}",
        f"auto_apply_live={auto_apply_live}",
    ]
    if extra:
        for k, v in extra.items():
            lines.append(f"{k}={v}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def refuse_real_wire(
    *,
    confirm_go: str = "",
    path: Path = GO_FLAG,
) -> Optional[str]:
    """Return refuse reason, or None if real wire is allowed."""
    if not path.exists():
        return f"REFUSE: missing {path}"
    kv = parse_go_flag(path)
    if kv.get("status", "").upper() != "ACTIVE":
        return f"REFUSE: {path} status={kv.get('status', 'MISSING')} (need ACTIVE)"
    if kv.get("wire", "NO").upper() != "YES":
        return f"REFUSE: {path} wire={kv.get('wire', 'NO')} (need YES)"
    if kv.get("live", "OFF").upper() != "ON":
        return f"REFUSE: {path} live={kv.get('live', 'OFF')} (need ON)"
    if kv.get("auto_apply_live", "true").lower() not in ("false", "0", "no"):
        return "REFUSE: auto_apply_live must be false"
    if kv.get("strategy", "") != STRATEGY_ID:
        return f"REFUSE: strategy={kv.get('strategy')} need {STRATEGY_ID}"
    if os.environ.get("CONFIRM_GO") != CONFIRM_ENV:
        return f"REFUSE: set CONFIRM_GO={CONFIRM_ENV}"
    if os.environ.get("ENABLE_REAL_TRADING", "false").lower() != "true":
        return "REFUSE: ENABLE_REAL_TRADING is not true"
    if confirm_go != CONFIRM_TOKEN:
        return f"REFUSE: --confirm-go {CONFIRM_TOKEN} required"
    return None


def wire_mode_label(*, armed: bool) -> str:
    return "YES" if armed else "NO"
