# -*- coding: utf-8 -*-
"""GO_M2_LIVE.flag — real wire only when ACTIVE + env confirm."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from scripts.live.m2_portfolio_live import (
    CONFIRM_ENV,
    CONFIRM_TOKEN,
    GO_FLAG_NAME,
    ORDER_SIZE_BTC,
)

AG_ROOT = Path("/home/azureuser/antigravity")
GO_FLAG = AG_ROOT / "data" / GO_FLAG_NAME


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
    strategy: str = "M2_PORTFOLIO",
    size: str = str(ORDER_SIZE_BTC),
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


def refuse_real_wire(*, confirm_go: str = "", path: Path = GO_FLAG) -> Optional[str]:
    if not path.exists():
        return f"REFUSE: missing {path}"
    kv = parse_go_flag(path)
    if kv.get("status", "").upper() != "ACTIVE":
        return f"REFUSE: status={kv.get('status', 'MISSING')} need ACTIVE"
    if kv.get("wire", "NO").upper() != "YES":
        return f"REFUSE: wire={kv.get('wire')} need YES"
    if kv.get("live", "OFF").upper() != "ON":
        return f"REFUSE: live={kv.get('live')} need ON"
    if kv.get("auto_apply_live", "true").lower() not in ("false", "0", "no"):
        return "REFUSE: auto_apply_live must be false"
    if kv.get("strategy", "") != "M2_PORTFOLIO":
        return f"REFUSE: strategy={kv.get('strategy')} need M2_PORTFOLIO"
    if os.environ.get("CONFIRM_GO") != CONFIRM_ENV:
        return f"REFUSE: set CONFIRM_GO={CONFIRM_ENV}"
    if os.environ.get("ENABLE_REAL_TRADING", "false").lower() != "true":
        return "REFUSE: ENABLE_REAL_TRADING is not true"
    if confirm_go != CONFIRM_TOKEN:
        return f"REFUSE: --confirm-go {CONFIRM_TOKEN} required"
    return None
