# -*- coding: utf-8 -*-
"""GO_TF_LIVE.flag + strategy enable gates. Real wire only when all gates pass."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

AG_ROOT = Path("/home/azureuser/antigravity")
GO_FLAG = AG_ROOT / "data" / "GO_TF_LIVE.flag"
CONFIRM_ENV = "TF_PFILL_LIVE_GO"
CONFIRM_TOKEN = "TF_PFILL_LIVE_CONFIRM"

# Default LIVE allowlist; RSI is opt-in via flag/env.
LIVE_CORE_STRATEGIES: Tuple[str, ...] = (
    "TF_OVERHEAT_STALL_900",
    "TF_BB_REENTRY_900",
)
LIVE_OPTIONAL_RSI = "TF_RSI_STALL_1200"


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


def rsi_enabled(path: Path = GO_FLAG) -> bool:
    """RSI strategy toggle: GO flag enable_rsi=1/true OR env TF_LIVE_ENABLE_RSI=1."""
    env = os.environ.get("TF_LIVE_ENABLE_RSI", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    kv = parse_go_flag(path)
    return kv.get("enable_rsi", "0").strip().lower() in ("1", "true", "yes", "on")


def enabled_strategies(path: Path = GO_FLAG) -> List[str]:
    ids = list(LIVE_CORE_STRATEGIES)
    if rsi_enabled(path):
        ids.append(LIVE_OPTIONAL_RSI)
    return ids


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
    if os.environ.get("CONFIRM_GO") != CONFIRM_ENV:
        return f"REFUSE: set CONFIRM_GO={CONFIRM_ENV}"
    if os.environ.get("ENABLE_REAL_TRADING", "false").lower() != "true":
        return "REFUSE: ENABLE_REAL_TRADING is not true"
    if confirm_go != CONFIRM_TOKEN:
        return f"REFUSE: --confirm-go {CONFIRM_TOKEN} required"
    return None


def wire_mode_label(*, armed: bool) -> str:
    return "YES" if armed else "NO"
