#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 LIVE promotion Pre-Flight audit (Step1). LIVE stays OFF.

Computes M2 dryrun gates, 0.001 BTC JPY risk, safety checklist.
Writes data/audit/m2_live_promotion_audit.json + data/config/m2_live_preflight.json.
Does not restart services or arm real trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

JST = timezone(timedelta(hours=9))
OUT_AUDIT = ROOT / "data" / "audit" / "m2_live_promotion_audit.json"
OUT_CFG = ROOT / "data" / "config" / "m2_live_preflight.json"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"


def _metrics_row(pnls: Sequence[float]) -> Dict[str, Any]:
    import math
    import numpy as np

    arr = __import__("numpy").asarray([float(x) for x in pnls], dtype="float64")
    n = int(arr.size)
    if n == 0:
        return {
            "N": 0,
            "Net_bp": 0.0,
            "WR_pct": 0.0,
            "PF": None,
            "MaxDD_bp": 0.0,
            "Calmar": None,
            "Mean_bp": 0.0,
            "Worst_bp": 0.0,
        }
    total = float(arr.sum())
    wins = int((arr > 0).sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    pf = (gp / gl) if gl > 0 else (float("inf") if gp > 0 else None)
    eq = arr.cumsum()
    peak = __import__("numpy").maximum.accumulate(eq)
    dd = float((eq - peak).min())
    calmar = (total / abs(dd)) if abs(dd) > 1e-12 else None
    return {
        "N": n,
        "Net_bp": round(total, 6),
        "WR_pct": round(100.0 * wins / n, 4),
        "PF": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "MaxDD_bp": round(dd, 6),
        "Calmar": (None if calmar is None else round(calmar, 6)),
        "Mean_bp": round(float(arr.mean()), 6),
        "Worst_bp": round(float(arr.min()), 6),
    }


def gate_strat(row: Dict[str, Any], *, n_min: int) -> str:
    """Per-leg sample-size gate (N>=30). Full PF/Calmar gates apply to M2."""
    n = int(row.get("N") or 0)
    return "PASS" if n >= n_min else "FAIL"


def gate_m2(row: Dict[str, Any], strat_rows: Dict[str, Dict[str, Any]]) -> str:
    from scripts.live.m2_portfolio_live import (
        GATE_CALMAR_MIN,
        GATE_M2_N_MIN,
        GATE_PF_MIN,
        GATE_STRAT_N_MIN,
    )

    strat_ok = all(
        int(r.get("N") or 0) >= GATE_STRAT_N_MIN for r in strat_rows.values()
    )
    n = int(row.get("N") or 0)
    pf = row.get("PF")
    net = float(row.get("Net_bp") or 0.0)
    cal = row.get("Calmar")
    ok = (
        strat_ok
        and n >= GATE_M2_N_MIN
        and pf is not None
        and float(pf) >= GATE_PF_MIN
        and net > 0.0
        and cal is not None
        and float(cal) >= GATE_CALMAR_MIN
    )
    return "PASS" if ok else "FAIL"


def sim_model2_accepted(
    trades: Sequence[Any],
) -> Tuple[List[Any], List[float], int, int]:
    """Return accepted trades, pnls (with netting on last), skipped, netted."""
    from scripts.research.backtest_3strategies_portfolio import (
        NETTING_SAVE_BP,
        STRAT_OVERHEAT,
        TREND_STRATS,
        _open_trend_same_dir,
    )

    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    accepted: List[Any] = []
    open_pos: List[Any] = []
    skipped = 0
    netted_events = 0
    netting_credit = 0.0
    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in TREND_STRATS:
            if _open_trend_same_dir([(p, 1.0) for p in open_pos], t):
                skipped += 1
                continue
        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in TREND_STRATS and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted_events += 1
                        netting_credit += float(NETTING_SAVE_BP)
        elif t.strategy_id in TREND_STRATS:
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted_events += 1
                        netting_credit += float(NETTING_SAVE_BP)
        open_pos.append(t)
        accepted.append(t)
    pnls = [float(t.pnl_bp) for t in accepted]
    if netting_credit > 0 and pnls:
        pnls[-1] = float(pnls[-1]) + float(netting_credit)
    return accepted, pnls, skipped, netted_events


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="M2 LIVE promotion preflight")
    ap.add_argument("--ledger", type=Path, default=TF_LEDGER)
    ap.add_argument("--out", type=Path, default=OUT_AUDIT)
    ap.add_argument("--cfg", type=Path, default=OUT_CFG)
    args = ap.parse_args(argv)

    print(
        f"[m2_pf] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )

    from scripts.research.backtest_3strategies_portfolio import (
        ALL_STRATS,
        load_trades,
        sim_model2,
    )
    from scripts.live.m2_portfolio_live import (
        BTCJPY_REF,
        DAILY_LOSS_CAP_JPY,
        GATE_STRAT_N_MIN,
        MAX_GROSS_EXPOSURE_BTC,
        ORDER_SIZE_BTC,
        STRATEGIES,
    )
    from scripts.live.m2_portfolio_live.preflight import (
        daily_pnl_series,
        jpy_risk_block,
        recommend_daily_cap,
        safety_checklist,
    )

    trades = load_trades(args.ledger)
    print(f"[m2_pf] ledger={args.ledger} n_raw={len(trades)}", flush=True)

    strat_metrics: Dict[str, Dict[str, Any]] = {}
    for sid in ALL_STRATS:
        rows = [t for t in trades if t.strategy_id == sid]
        m = _metrics_row([t.pnl_bp for t in rows])
        m["strategy_id"] = sid
        m["判定"] = gate_strat(m, n_min=GATE_STRAT_N_MIN)
        strat_metrics[sid] = m
        print(
            f"[m2_pf] STRAT {sid} N={m['N']} Net={m['Net_bp']:+.3f} WR={m['WR_pct']:.1f}% "
            f"PF={m['PF']} MaxDD={m['MaxDD_bp']:+.3f} Calmar={m['Calmar']} 判定={m['判定']}",
            flush=True,
        )

    accepted, pnls, skipped, netted = sim_model2_accepted(trades)
    m2 = _metrics_row(pnls)
    m2["strategy_id"] = "M2_CAP_NETTING"
    m2["Skipped_Dup_N"] = skipped
    m2["Netted_N"] = netted
    m2["判定"] = gate_m2(m2, strat_metrics)
    # cross-check vs library sim
    lib = sim_model2(trades)
    print(
        f"[m2_pf] M2 N={m2['N']} Skip={skipped} Net={m2['Net_bp']:+.3f} WR={m2['WR_pct']:.1f}% "
        f"PF={m2['PF']} MaxDD={m2['MaxDD_bp']:+.3f} Calmar={m2['Calmar']} 判定={m2['判定']} "
        f"lib_N={lib.trades_n} lib_Net={lib.total_net_bp:+.3f}",
        flush=True,
    )

    risk = jpy_risk_block(pnls, size_btc=ORDER_SIZE_BTC, btcjpy=BTCJPY_REF)
    daily_bp = daily_pnl_series(accepted, pnls)
    daily = recommend_daily_cap(daily_bp, size_btc=ORDER_SIZE_BTC, btcjpy=BTCJPY_REF)
    print(
        f"[m2_pf] JPY size={ORDER_SIZE_BTC} notional={risk['notional_jpy']:.0f} "
        f"Total={risk['Total_Net_jpy']:+.2f} Mean={risk['Mean_jpy']:+.2f} "
        f"Worst={risk['Max_single_loss_jpy']:+.2f} MaxDD={risk['MaxDD_jpy']:+.2f} "
        f"max_day_loss={daily['max_daily_loss_jpy']:+.2f} cap={daily['recommended_cap_jpy']}",
        flush=True,
    )

    safety = safety_checklist()
    print(f"[m2_pf] safety_all_ok={safety.get('all_ok')} checks={ {k: v.get('ok') if isinstance(v, dict) else v for k,v in safety.items()} }", flush=True)

    preflight_cfg = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "note": "Pre-Flight only. Explicit GO required before any real wire.",
        },
        "strategies": list(STRATEGIES),
        "order_size_btc": ORDER_SIZE_BTC,
        "max_gross_exposure_btc": MAX_GROSS_EXPOSURE_BTC,
        "daily_loss_cap_jpy": daily["recommended_cap_jpy"],
        "daily_loss_cap_bp": daily["recommended_cap_bp"],
        "dup_cap_enabled": True,
        "internal_netting_enabled": True,
        "api_429_policy": "FAST_FAIL_NO_RETRY",
        "kill_switch_on_live_off": True,
        "armed": False,
    }
    args.cfg.parent.mkdir(parents=True, exist_ok=True)
    tmp_c = args.cfg.with_suffix(".tmp")
    tmp_c.write_text(json.dumps(preflight_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_c, args.cfg)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "source_ledger": str(args.ledger),
        "promotion_gates": {
            "M2_N_min": 60,
            "strat_N_min": 30,
            "PF_min": 1.50,
            "Net_bp_gt": 0.0,
            "Calmar_min": 5.0,
        },
        "strategies": strat_metrics,
        "M2": m2,
        "lib_model2_crosscheck": {
            "Trades_N": lib.trades_n,
            "Skipped_Dup_N": lib.skipped_dup_n,
            "Netted_N": lib.netted_n,
            "Total_Net_bp": lib.total_net_bp,
            "Profit_Factor": lib.pf,
            "Max_DD_bp": lib.max_dd_bp,
            "Calmar_Ratio": lib.calmar,
        },
        "jpy_risk_0_001btc": risk,
        "daily_loss": daily,
        "safety": safety,
        "preflight_config_path": str(args.cfg),
        "overall_判定": m2["判定"] if safety.get("all_ok") else "FAIL_SAFETY",
        "services_untouched": [
            "agy-tf-dryrun.service",
            "agy-unified-dryrun.service",
            "agy-market-feeder.service",
            "ML_INVENTORY_HAZARD_20261123_085100",
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    blob = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, args.out)
    sha8 = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:8]
    print(
        f"[m2_pf] saved={args.out} cfg={args.cfg} overall={report['overall_判定']} sha8={sha8}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
