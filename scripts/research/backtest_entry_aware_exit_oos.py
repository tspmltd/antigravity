#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry-Aware Exit OOS backtest — entry never vetoed; exit sensitivity by POST tag.

Compares Baseline_No_IH / Standard_IH_Exit / Entry_Aware_IH_Exit on same Test 25%.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

# Force-cross slip + virtual exit (liveparity-aligned)
try:
    from scripts.research.ml_auto_trainer import FORCE_CROSS_SLIP_BP as _FX
except Exception:
    _FX = -1.5
FORCE_CROSS_SLIP_BP = float(_FX)
VIRTUAL_EXIT_BP = -2.0
EXIT_CROSS_BP = VIRTUAL_EXIT_BP + FORCE_CROSS_SLIP_BP  # -3.5
EXIT_MAKER_BP = VIRTUAL_EXIT_BP  # -2.0

from antigravity.quant_pipeline.distilled_policy import (  # noqa: E402
    decide_ih_exit_mode,
    decide_ih_exit_mode_for_regime,
    get_policy_lut,
    thresholds_for_entry_regime,
)
from scripts.research.backtest_entry_ev_oos import (  # noqa: E402
    asof_feature_lake,
    assign_cells,
    load_ledger_trades,
    time_split,
)
from scripts.research.build_entry_ev_lut import PRIOR, build_lut  # noqa: E402

JST = timezone(timedelta(hours=9))
OUT_JSON = ROOT / "data" / "audit" / "entry_aware_exit_oos.json"
HARDSTOP_BP = 4.0


def _enrich_hold(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize hold/drawdown/mfe fields for IH LUT lookup."""
    out = []
    for r in rows:
        rr = dict(r)
        rr["hold_s"] = float(r.get("hold_s") or 0.0)
        mae = float(r.get("mae_bp") or 0.0)
        rr["drawdown_bp"] = abs(mae)
        rr["mfe_recovery_bp"] = max(0.0, float(r.get("mfe_bp") or 0.0))
        out.append(rr)
    return out


def tag_from_train_lut(cell: str, table: Dict[str, Any]) -> str:
    return str((table.get(cell) or {}).get("regime_tag") or "NEUTRAL")


def simulate_policy(
    rows: List[Dict[str, Any]],
    *,
    mode: str,
    entry_table: Dict[str, Any],
) -> Dict[str, Any]:
    """Apply exit policy; entry always kept (Skip_N=0)."""
    lut = get_policy_lut()
    pnls: List[float] = []
    hard_n = 0
    win_n = 0
    trig_n = 0
    bad_exit_n = 0  # early exit where virtual < actual (opportunity loss analog)
    skip_n = 0  # entry skips — must stay 0
    by_tag = {"FAVORABLE": 0, "NEUTRAL": 0, "TOXIC_INLET": 0}

    for r in rows:
        tag = tag_from_train_lut(str(r.get("cell") or ""), entry_table)
        by_tag[tag] = by_tag.get(tag, 0) + 1
        actual = float(r["realized_pnl_bp"])
        hold = float(r.get("hold_s") or 0.0)
        dd = float(r.get("drawdown_bp") or 0.0)
        mfe = float(r.get("mfe_recovery_bp") or 0.0)

        mode_exit: Optional[str] = None
        if mode == "Baseline_No_IH":
            mode_exit = None
        elif mode == "Standard_IH_Exit":
            mode_exit, _, _ = decide_ih_exit_mode(
                hold, dd, mfe, lut=lut, prefer_lut_p_threshold=True
            )
        elif mode == "Entry_Aware_IH_Exit":
            mode_exit, _, _ = decide_ih_exit_mode_for_regime(
                hold, dd, mfe, entry_regime_tag=tag, lut=lut
            )
        else:
            raise ValueError(mode)

        if mode_exit is None:
            pnl = actual
        else:
            trig_n += 1
            virt = EXIT_CROSS_BP if mode_exit == "CROSS" else EXIT_MAKER_BP
            pnl = float(virt)
            if virt < actual:
                bad_exit_n += 1

        pnls.append(pnl)
        if pnl > 0:
            win_n += 1
        if pnl <= -HARDSTOP_BP or (mode_exit is None and bool(r.get("hardstop"))):
            hard_n += 1

    n = len(pnls)
    bad_skip_pct = (100.0 * bad_exit_n / trig_n) if trig_n else 0.0
    return {
        "policy": mode,
        "N": n,
        "Skip_N": skip_n,
        "OOS_Sum_bp": round(sum(pnls), 6) if n else 0.0,
        "WinRate_pct": round(100.0 * win_n / n, 4) if n else 0.0,
        "HardStop_Rate_pct": round(100.0 * hard_n / n, 4) if n else 0.0,
        "Trig_N": trig_n,
        "BadSkip_pct": round(bad_skip_pct, 4),
        "entry_tag_counts": by_tag,
        "EXIT_CROSS_BP": EXIT_CROSS_BP,
        "EXIT_MAKER_BP": EXIT_MAKER_BP,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Entry-Aware Exit OOS backtest")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    ap.add_argument("--train-frac", type=float, default=0.75)
    args = ap.parse_args(argv)

    print(
        f"[entry_aware_oos] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    raw = load_ledger_trades()
    joined = asof_feature_lake(raw)
    joined = assign_cells(joined)
    joined = _enrich_hold(joined)
    train, test = time_split(joined, frac=float(args.train_frac))
    train_lut = build_lut(train, prior=PRIOR)
    table = train_lut.get("table") or {}
    print(
        f"[entry_aware_oos] train={len(train)} test={len(test)} "
        f"entry_lut_cells={len(table)}",
        flush=True,
    )

    results = {}
    for mode in ("Baseline_No_IH", "Standard_IH_Exit", "Entry_Aware_IH_Exit"):
        m = simulate_policy(test, mode=mode, entry_table=table)
        results[mode] = m
        print(
            f"[entry_aware_oos] {mode} OOS_Sum_bp={m['OOS_Sum_bp']:+.4f} "
            f"HardStop_Rate%={m['HardStop_Rate_pct']:.2f} "
            f"WinRate%={m['WinRate_pct']:.2f} BadSkip%={m['BadSkip_pct']:.2f} "
            f"Trig_N={m['Trig_N']} Skip_N={m['Skip_N']}",
            flush=True,
        )

    b = results["Baseline_No_IH"]["OOS_Sum_bp"]
    s = results["Standard_IH_Exit"]["OOS_Sum_bp"]
    e = results["Entry_Aware_IH_Exit"]["OOS_Sum_bp"]
    beats_both = e > b and e > s
    # Always assert entry never skipped
    assert all(results[k]["Skip_N"] == 0 for k in results)

    wire_decision = {
        "beats_baseline": bool(e > b),
        "beats_standard_ih": bool(e > s),
        "beats_both": bool(beats_both),
        "lane_b_wire": bool(beats_both),
        "shadow_rule_wire": True,  # always observe Rule_ENTRY_AWARE_IH
    }
    print(
        f"[entry_aware_oos] decision lane_b_wire={wire_decision['lane_b_wire']} "
        f"shadow_rule_wire=True e={e:+.4f} b={b:+.4f} s={s:+.4f}",
        flush=True,
    )

    out = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "train_n": len(train),
        "test_n": len(test),
        "policies": results,
        "wire_decision": wire_decision,
        "thresholds": {
            "FAVORABLE": thresholds_for_entry_regime("FAVORABLE"),
            "NEUTRAL": thresholds_for_entry_regime("NEUTRAL"),
            "TOXIC_INLET": thresholds_for_entry_regime("TOXIC_INLET"),
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    # machine-readable flag for wiring step
    flag = ROOT / "data" / "audit" / "entry_aware_exit_wire_flag.json"
    flag.write_text(
        json.dumps(
            {
                "lane_b_wire": wire_decision["lane_b_wire"],
                "shadow_rule_wire": True,
                "ts_jst": out["ts_jst"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # Observe-only regime tag LUT for SHADOW Entry-Aware CF (not an entry veto)
    tag_lut_path = ROOT / "data" / "config" / "entry_regime_tag_lut.json"
    tag_doc = {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "purpose": "POST_frozen_entry_regime_tag_for_exit_cf_only",
        "entry_veto": False,
        "built_jst": out["ts_jst"],
        "prior": PRIOR,
        "n_traces": train_lut.get("n_traces"),
        "table": table,
    }
    tag_lut_path.parent.mkdir(parents=True, exist_ok=True)
    tmp2 = tag_lut_path.with_suffix(".tmp")
    tmp2.write_text(json.dumps(tag_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp2, tag_lut_path)
    print(f"[entry_aware_oos] tag_lut={tag_lut_path}", flush=True)
    print(f"[entry_aware_oos] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
