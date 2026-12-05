#!/usr/bin/env python3
"""Research → Go live_exec_params.json bridge (HIGH_CANCEL_1s + IH15).

Governance:
  WIRE=NO, ENFORCE=0, LIVE=OFF, AUTO_APPLY_LIVE=False
  Never starts / restarts LIVE processes. Only writes whitelist keys within
  WHITELIST_BOUNDS so Go ParamsLoader can hot-reload.

Usage:
  nice -n 19 ionice -c 3 python3 scripts/research/apply_go_research_params_bridge.py \\
      [--dry-run] [--params PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False

JST = timezone(timedelta(hours=9))
ROOT = Path("/home/azureuser/antigravity")
PARAMS_PATH = ROOT / "data" / "live_exec_params.json"
CHALLENGERS_DIR = ROOT / "data" / "strategies" / "challengers"

# Safe clamps (must stay in sync with live_execution_rd_loop.WHITELIST_BOUNDS).
BRIDGE_BOUNDS = {
    "cancel_velocity_1s_max": (0.0, 10.0),
    "ih_min_hold_sec": (0.0, 90.0),
    "ih_min_dd_bp": (0.0, 10.0),
    "ih_max_mfe_rec": (0.0, 5.0),
}

# Defaults from Go LIVE offline eval (176 trades) + Factory PASS.
DEFAULT_HIGH_CANCEL_1S = 1.39576
DEFAULT_IH = {
    "ih_min_hold_sec": 5.0,
    "ih_min_dd_bp": 2.0,
    "ih_max_mfe_rec": 0.5,
}

PASS_HIGH_CANCEL_IDS = (
    "CH_20261117060539_WOBIMM4X2_HIGH_CANCEL_VELOCITY",
)


def _clamp(key: str, val: float) -> float:
    lo, hi = BRIDGE_BOUNDS[key]
    return max(lo, min(hi, float(val)))


def extract_high_cancel_1s_threshold(
    challengers_dir: Path = CHALLENGERS_DIR,
    preferred_ids: tuple = PASS_HIGH_CANCEL_IDS,
) -> Optional[float]:
    """Read ALLOW_ONLY_IF cancel_velocity_qty_1s threshold from PASS challenger."""
    for cid in preferred_ids:
        path = challengers_dir / f"{cid}.json"
        if not path.exists():
            continue
        obj = json.loads(path.read_text(encoding="utf-8"))
        if str(obj.get("backtest", {}).get("verdict") or "") != "PASS" and obj.get(
            "status"
        ) not in ("ACTIVE_ARENA", "PROMOTED_HOLD", "PASS"):
            # Prefer PASS/ACTIVE; still allow explicit preferred id if present.
            pass
        for g in obj.get("entry_gates") or []:
            if g.get("feature") == "cancel_velocity_qty_1s" and g.get("op") == "<=":
                return float(g["threshold"])
    # Fallback: newest WOBIMM4X2 HIGH_CANCEL with PASS verdict.
    cands = sorted(challengers_dir.glob("CH_*_WOBIMM4X2_HIGH_CANCEL_VELOCITY.json"))
    for path in reversed(cands):
        obj = json.loads(path.read_text(encoding="utf-8"))
        if str(obj.get("backtest", {}).get("verdict") or "") != "PASS":
            continue
        for g in obj.get("entry_gates") or []:
            if g.get("feature") == "cancel_velocity_qty_1s" and g.get("op") == "<=":
                return float(g["threshold"])
    return None


def build_bridge_whitelist_patch(
    high_cancel_1s: Optional[float] = None,
    ih: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    thr = DEFAULT_HIGH_CANCEL_1S if high_cancel_1s is None else float(high_cancel_1s)
    ih_src = dict(DEFAULT_IH)
    if ih:
        ih_src.update(ih)
    return {
        "cancel_velocity_1s_max": _clamp("cancel_velocity_1s_max", thr),
        "ih_min_hold_sec": _clamp("ih_min_hold_sec", ih_src["ih_min_hold_sec"]),
        "ih_min_dd_bp": _clamp("ih_min_dd_bp", ih_src["ih_min_dd_bp"]),
        "ih_max_mfe_rec": _clamp("ih_max_mfe_rec", ih_src["ih_max_mfe_rec"]),
    }


def apply_bridge_to_params(
    params_obj: Dict[str, Any],
    patch: Optional[Dict[str, float]] = None,
    *,
    cycle_suffix: str = "HC1S_IH15",
) -> Dict[str, Any]:
    """Merge bridge keys into whitelist; force AUTO_APPLY_LIVE=false."""
    assert AUTO_APPLY is False
    out = deepcopy(params_obj)
    wl = dict(out.get("whitelist") or {})
    p = patch or build_bridge_whitelist_patch(
        extract_high_cancel_1s_threshold(), DEFAULT_IH
    )
    wl.update(p)
    out["whitelist"] = wl
    hl = dict(out.get("hard_locks") or {})
    hl["AUTO_APPLY_LIVE"] = False
    out["hard_locks"] = hl
    prev_cycle = str(out.get("cycle_id") or "EXEC")
    out["cycle_id"] = f"{prev_cycle}_{cycle_suffix}"
    out["updated_jst"] = datetime.now(JST).isoformat()
    out["notes"] = (
        str(out.get("notes") or "")
        + f" | bridge {cycle_suffix}: cancel_velocity_1s_max={p['cancel_velocity_1s_max']} "
        f"ih=({p['ih_min_hold_sec']},{p['ih_min_dd_bp']},{p['ih_max_mfe_rec']}) "
        "AUTO_APPLY_LIVE=false"
    ).strip(" |")
    return out


def save_params_atomic(obj: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--params", type=Path, default=PARAMS_PATH)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Override HIGH_CANCEL 1s max (default: PASS challenger or 1.39576)",
    )
    args = ap.parse_args(argv)

    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    # Refuse if caller tries to enable live apply via env.
    if os.environ.get("AUTO_APPLY_LIVE", "").lower() in ("1", "true", "yes"):
        print("REFUSE: AUTO_APPLY_LIVE env set; bridge writes params only", file=sys.stderr)
        return 2

    thr = args.threshold
    if thr is None:
        thr = extract_high_cancel_1s_threshold()
    patch = build_bridge_whitelist_patch(thr, DEFAULT_IH)
    if args.params.exists():
        base = json.loads(args.params.read_text(encoding="utf-8"))
    else:
        base = {"cycle_id": "BRIDGE_INIT", "whitelist": {}, "hard_locks": {}}
    out = apply_bridge_to_params(base, patch)
    print(json.dumps({"patch": patch, "cycle_id": out["cycle_id"], "dry_run": args.dry_run}, ensure_ascii=False))
    if args.dry_run:
        return 0
    save_params_atomic(out, args.params)
    print(f"SAVED {args.params}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
