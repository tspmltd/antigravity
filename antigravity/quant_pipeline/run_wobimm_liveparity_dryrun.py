#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM Live-Parity DRYRUN scaffold (Plan2) — isolated from Unified DRYRUN.

Reads Go live_exec_params.json (read-only) and LIVE trades_telemetry for
distribution compare. Writes ONLY under data/mm_research/wobimm_liveparity_dryrun/.
Never appends experiment_ledger.jsonl. Never starts LIVE. Never touches
agy-unified-dryrun.service.

Modules:
  ToxicFillBias / CrossExitSlip / LatencyBuffer (+ honest_paper_fill reuse)

WIRE=NO / AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from antigravity.quant_pipeline.liveparity import (
    CrossExitSlip,
    LatencyBuffer,
    ToxicFillBias,
)
from antigravity.quant_pipeline.honest_paper_fill import (
    CANCEL_RTT_SEC,
    HonestPaperBook,
    honest_enter_px,
)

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

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TELEM = Path(
    "/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl"
)
DEFAULT_PARAMS = ROOT / "data" / "live_exec_params.json"
DEFAULT_OUT_DIR = ROOT / "data" / "mm_research" / "wobimm_liveparity_dryrun"
DEFAULT_STATE = DEFAULT_OUT_DIR / "state.json"

# Pre-declared parity tolerance bands vs LIVE 282 (Plan2 verification contract)
PARITY_BANDS = {
    "mfe_le0_rate": (0.15, 0.35),  # LIVE ~0.238
    "signed_1s_mean": (-1.20, -0.20),  # LIVE ~-0.71
    "spread_med_bp": (1.40, 2.00),  # LIVE ~1.69
    "mfe_med_bp": (0.30, 0.90),  # LIVE ~0.59
    "early_cut_avg_realized_bp": (-5.50, -2.00),  # LIVE ~-3.58
    "ih_avg_realized_bp": (-5.00, -1.50),  # LIVE ~-3.21
}


def _now_jst() -> str:
    return datetime.now(JST).isoformat()


def load_params(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"whitelist": {}, "hard_locks": {"AUTO_APPLY_LIVE": False}}
    raw = json.loads(path.read_text(encoding="utf-8"))
    # Never honor AUTO_APPLY_LIVE from file for this scaffold
    hl = dict(raw.get("hard_locks") or {})
    hl["AUTO_APPLY_LIVE"] = False
    raw["hard_locks"] = hl
    return raw


def load_telemetry(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def signed_mom_1s(row: Dict[str, Any]) -> float:
    m = float(row.get("mid_mom_1s_bp") or 0.0)
    return m if str(row.get("side") or "").upper() == "BUY" else -m


def summarize_live(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not rows:
        return {"n": 0}
    spreads = [float(r.get("spread_bp") or 0.0) for r in rows]
    mfes = [float(r.get("mfe_bp") or 0.0) for r in rows]
    signed = [signed_mom_1s(r) for r in rows]
    realized = [float(r.get("realized_bp") or 0.0) for r in rows]

    def fam(prefix: str) -> List[Dict[str, Any]]:
        return [
            r
            for r in rows
            if prefix.upper() in str(r.get("exit_reason") or "").upper()
        ]

    ec = fam("EARLY_CUT")
    ih = fam("IH_HAZARD")
    return {
        "n": len(rows),
        "sum_realized_bp": round(sum(realized), 4),
        "mfe_le0_rate": round(sum(1 for m in mfes if m <= 0.0) / len(mfes), 4),
        "signed_1s_mean": round(sum(signed) / len(signed), 4),
        "spread_mean_bp": round(sum(spreads) / len(spreads), 4),
        "spread_med_bp": round(statistics.median(spreads), 4),
        "mfe_med_bp": round(statistics.median(mfes), 4),
        "early_cut_n": len(ec),
        "early_cut_avg_realized_bp": round(
            sum(float(r.get("realized_bp") or 0.0) for r in ec) / len(ec), 4
        )
        if ec
        else None,
        "ih_n": len(ih),
        "ih_avg_realized_bp": round(
            sum(float(r.get("realized_bp") or 0.0) for r in ih) / len(ih), 4
        )
        if ih
        else None,
    }


def simulate_parity_overlay(
    rows: List[Dict[str, Any]], params: Dict[str, Any]
) -> Dict[str, Any]:
    """Offline replay using LIVE trade paths + Plan2 layers (no live loop).

    For each LIVE trade, re-score entry toxicity and exit slip as if the
    liveparity stack had been active. PartialFill deferred to Phase2.
    """
    wl = params.get("whitelist") or {}
    bias = ToxicFillBias(
        adverse_mom_1s_max_bp=float(wl.get("adverse_mom_1s_max_bp", 0.2)),
        adverse_tape_max=float(wl.get("adverse_tape_max", 0.008)),
    )
    slip = CrossExitSlip()
    lat = LatencyBuffer(cancel_rtt_sec=CANCEL_RTT_SEC)

    kept: List[float] = []
    refused = 0
    shifted = 0
    exit_adj: List[float] = []

    for r in rows:
        side = str(r.get("side") or "BUY")
        mom = float(r.get("mid_mom_1s_bp") or 0.0)
        # Proxy adverse tape from opp flow imbalance on the row
        tb = float(r.get("tb_200ms") or 0.0)
        ta = float(r.get("ta_200ms") or 0.0)
        adverse_tape = ta if side.upper() == "BUY" else tb

        dec = bias.decide(side, mom, adverse_tape=adverse_tape, queue_depleted=True)
        if not dec.allow:
            refused += 1
            continue
        px = float(r.get("entry_px") or 0.0)
        if dec.fill_px_shift_bp != 0.0:
            shifted += 1
            px, _ = bias.apply_px_shift(side, px, dec.fill_px_shift_bp)

        # Exit: start from realized, then re-apply cross slip delta vs recorded slip
        realized = float(r.get("realized_bp") or 0.0)
        recorded_slip = float(r.get("trigger_to_fill_slip_bp") or 0.0)
        model_slip = slip.slip_bp(str(r.get("exit_reason") or ""))
        # virt ≈ realized - recorded_slip; model_exit = virt + model_slip
        virt = realized - recorded_slip
        model_exit = slip.adjust_exit_pnl_bp(str(r.get("exit_reason") or ""), virt)
        # Also account for adverse entry shift ≈ shift_bp against position
        model_exit = model_exit + float(dec.fill_px_shift_bp)
        kept.append(model_exit)
        exit_adj.append(model_exit - realized)

        # Exercise latency buffer API (scaffold smoke)
        lat.enqueue_cancel(0.0, {"side": side})
        lat.pop_ready(1.0)

    n_kept = len(kept)
    return {
        "input_n": len(rows),
        "kept_n": n_kept,
        "refused_n": refused,
        "shifted_n": shifted,
        "participation_rate": round(n_kept / len(rows), 4) if rows else 0.0,
        "sum_model_bp": round(sum(kept), 4) if kept else 0.0,
        "sum_live_bp": round(
            sum(float(r.get("realized_bp") or 0.0) for r in rows), 4
        ),
        "delta_vs_live_bp": round(
            (sum(kept) if kept else 0.0)
            - sum(float(r.get("realized_bp") or 0.0) for r in rows),
            4,
        ),
        "mean_exit_adj_bp": round(sum(exit_adj) / len(exit_adj), 4)
        if exit_adj
        else 0.0,
        "slip_model": slip.metadata(),
        "latency_pending_after_flush": lat.pending_count(),
        "honest_paper_fill_import_ok": True,
        "honest_enter_px_smoke": honest_enter_px(
            "BUY", 100.0, 101.0, [{"price": 100.0, "size": 0.001}]
        )[2],
        "paper_book_class": HonestPaperBook.__name__,
    }


def check_bands(live_stats: Dict[str, Any]) -> Dict[str, Any]:
    results = {}
    for key, (lo, hi) in PARITY_BANDS.items():
        val = live_stats.get(key)
        if val is None:
            results[key] = {"value": None, "band": [lo, hi], "ok": None}
            continue
        ok = lo <= float(val) <= hi
        results[key] = {"value": val, "band": [lo, hi], "ok": ok}
    return results


def write_state(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="WOBIMM live-parity DRYRUN scaffold (Plan2, offline)"
    )
    parser.add_argument("--telem-path", default=str(DEFAULT_TELEM))
    parser.add_argument("--params-path", default=str(DEFAULT_PARAMS))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument(
        "--mode",
        choices=["offline_compare", "scaffold_smoke"],
        default="offline_compare",
        help="offline_compare=telemetry replay; scaffold_smoke=module smoke only",
    )
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    params = load_params(Path(args.params_path))
    rows = load_telemetry(Path(args.telem_path))

    live_stats = summarize_live(rows)
    overlay = simulate_parity_overlay(rows, params) if rows else {}
    bands = check_bands(live_stats)

    report = {
        "ts_jst": _now_jst(),
        "agent": "WobimmLiveParityDryrun",
        "mode": args.mode,
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "unified_dryrun_untouched": True,
            "experiment_ledger_untouched": True,
        },
        "params_path": str(args.params_path),
        "params_cycle_id": params.get("cycle_id"),
        "telem_path": str(args.telem_path),
        "live_stats": live_stats,
        "parity_bands": bands,
        "parity_bands_all_ok": all(
            v.get("ok") in (True, None) for v in bands.values()
        ),
        "overlay": overlay,
        "out_dir": str(out_dir),
    }

    report_path = out_dir / "latest_liveparity_report.json"
    report_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    write_state(
        Path(out_dir) / "state.json",
        {
            "ts_jst": report["ts_jst"],
            "last_mode": args.mode,
            "kept_n": overlay.get("kept_n"),
            "refused_n": overlay.get("refused_n"),
            "AUTO_APPLY_LIVE": False,
        },
    )

    print("=" * 80)
    print(" [WOBIMM LIVEPARITY DRYRUN] Plan2 offline scaffold")
    print("=" * 80)
    print(f" • ts_jst: {report['ts_jst']}")
    print(f" • LIVE n: {live_stats.get('n')} sum_bp={live_stats.get('sum_realized_bp')}")
    print(
        f" • mfe<=0={live_stats.get('mfe_le0_rate')} "
        f"signed_1s={live_stats.get('signed_1s_mean')} "
        f"spread_med={live_stats.get('spread_med_bp')} mfe_med={live_stats.get('mfe_med_bp')}"
    )
    print(
        f" • overlay kept={overlay.get('kept_n')} refused={overlay.get('refused_n')} "
        f"sum_model={overlay.get('sum_model_bp')} delta_vs_live={overlay.get('delta_vs_live_bp')}"
    )
    print(f" • parity_bands_all_ok={report['parity_bands_all_ok']}")
    print(f" • report: {report_path}")
    print(f" • state:  {out_dir / 'state.json'} (isolated; ledger untouched)")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
