#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MM revival OOS BT: Quote Skew + InventoryHazard exit (Models A–D).

Uses Unified DRYRUN ledger (MS1x2_PROT + elite strategies). Offline only.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
Does NOT modify pinned ML_INVENTORY_HAZARD / PIN=1 live rules.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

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
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TOP5_JSON = ROOT / "data" / "audit" / "mm_agent_features_top5.json"
OUT_JSON = ROOT / "data" / "audit" / "mm_revival_oos_report.json"
EXP_LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"

ELITE7 = (
    "MS1x2_PROT",
    "MS1x2_PROT_MLB",
    "VR1_PROT",
    "VR1",
    "MS1_D1xS10_PROT",
    "MS1_D1xS10",
    "MS1_D2xS10_PROT",
    "MS1_D2xS10",
)
FOCUS = "MS1x2_PROT"
CROSS_FRICTION_BP = 1.0
SKEW_BP = 1.5
SKEW_FILL_RATE = 0.65  # when toxic: deeper quote → lower fill
ZERO_MFE_BP = 0.5
TRAIN_FRAC = 0.75
OOS_MIN_N = 50
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


@dataclass
class Trade:
    strategy: str
    side: str
    entry_ts: float
    exit_ts: float
    hold_s: float
    ret_bp: float
    mfe_bp: float
    mae_bp: float
    entry_tag: str
    liveparity: Dict[str, Any]


def _to_ts(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        if fv > 1e12:
            return fv / 1000.0
        return fv
    try:
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return float(dt.timestamp())
    except Exception:
        return None


def assert_no_leak_feature_names(names: Sequence[str]) -> None:
    bad = []
    for n in names:
        nl = str(n).lower()
        if any(nl.startswith(p) or f"_{p}" in nl for p in LEAK_PREFIXES):
            bad.append(n)
    assert not bad, f"LEAK_FEATURES:{bad}"


def load_trades(
    path: Path = UNIFIED_LEDGER,
    strategies: Sequence[str] = (FOCUS,),
) -> List[Trade]:
    out: List[Trade] = []
    if not path.exists():
        return out
    want = set(strategies)
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            strat = str(o.get("strategy") or "")
            if strat not in want:
                continue
            et = _to_ts(o.get("entry_time") or o.get("time"))
            xt = _to_ts(o.get("exit_time") or o.get("time"))
            if et is None or xt is None or xt < et:
                continue
            lp = o.get("liveparity") if isinstance(o.get("liveparity"), dict) else {}
            out.append(
                Trade(
                    strategy=strat,
                    side=str(o.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    hold_s=float(o.get("hold_s") or max(0.0, xt - et)),
                    ret_bp=float(o.get("ret_bp") or 0.0),
                    mfe_bp=float(o.get("mfe_bp") or 0.0),
                    mae_bp=float(o.get("mae_bp") or 0.0),
                    entry_tag=str(o.get("entry_tag") or ""),
                    liveparity=dict(lp),
                )
            )
    out.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy))
    return out


def time_split(
    trades: List[Trade], train_frac: float = TRAIN_FRAC
) -> Tuple[List[Trade], List[Trade]]:
    assert 0.0 < train_frac < 1.0
    if not trades:
        return [], []
    n = len(trades)
    cut = max(1, min(n - 1, int(math.floor(n * train_frac))))
    train = trades[:cut]
    test = trades[cut:]
    if train and test:
        assert train[-1].entry_ts <= test[0].entry_ts
        # strict temporal: train max entry < test min entry when possible
        assert max(t.entry_ts for t in train) <= min(t.entry_ts for t in test) or (
            max(t.entry_ts for t in train) == min(t.entry_ts for t in test)
        )
    return train, test


def fit_toxic_refuse_threshold(train: List[Trade], q: float = 0.75) -> float:
    """Train-only calibration for toxic_refuse quantile (causal)."""
    xs = [float(t.liveparity.get("toxic_refuse") or 0.0) for t in train]
    if not xs:
        return float("inf")
    return float(np.quantile(np.asarray(xs, dtype=np.float64), q))


def toxic_at_entry(t: Trade, refuse_thr: float = float("inf")) -> bool:
    """Entry-time toxicity proxy (no path labels).

    Uses train-calibrated toxic_refuse threshold and/or toxic_shift>0.
    """
    shift = int(t.liveparity.get("toxic_shift") or 0)
    if shift > 0:
        return True
    refuse = float(t.liveparity.get("toxic_refuse") or 0.0)
    return refuse >= float(refuse_thr)


def _path_ret_at_age(t: Trade, age: float) -> float:
    """Piecewise path proxy from recorded extrema (CF reconstruction).

    Adverse excursion scaled by 0.6 to avoid over-firing vs full MAE path.
    """
    hold = max(float(t.hold_s), 1e-6)
    age = min(max(age, 0.0), hold)
    frac = age / hold
    mae = max(0.0, float(t.mae_bp)) * 0.6
    ret = float(t.ret_bp)
    if frac <= 0.5:
        return -mae * (frac / 0.5)
    return -mae + (ret + mae) * ((frac - 0.5) / 0.5)


def simulate_ih_exit(t: Trade, friction_bp: float = CROSS_FRICTION_BP) -> Tuple[float, bool]:
    """Model B: InventoryHazard early exit using distilled_policy (read-only)."""
    try:
        from antigravity.quant_pipeline.distilled_policy import (
            decide_ih_exit_mode,
            get_policy_lut,
        )

        lut = get_policy_lut()
    except Exception:
        decide_ih_exit_mode = None  # type: ignore
        lut = None

    hold = float(t.hold_s)
    if hold < 10.0 or decide_ih_exit_mode is None:
        return float(t.ret_bp), False
    # require meaningful adverse excursion before considering IH CF
    if float(t.mae_bp) < 2.0:
        return float(t.ret_bp), False

    running_mfe = 0.0
    ages = list(np.arange(10.0, hold + 1e-9, 5.0))
    if not ages or ages[-1] < hold:
        ages.append(hold)
    for age in ages:
        ret_t = _path_ret_at_age(t, float(age))
        running_mfe = max(running_mfe, ret_t)
        dd = max(0.0, -ret_t)
        mfe_rec = max(0.0, running_mfe + min(0.0, ret_t))
        mode, p_h, _cev = decide_ih_exit_mode(
            float(age), float(dd), float(mfe_rec), lut=lut
        )
        # only emergency CROSS with p>=0.65 and dd>=2.0 counts as early cut
        if mode == "CROSS" and float(p_h) >= 0.65 and dd >= 2.0:
            return float(ret_t) - float(friction_bp), True
    return float(t.ret_bp), False


def _stable_unit(key: str) -> float:
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return int(h[:8], 16) / 0xFFFFFFFF


def simulate_quote_skew(
    t: Trade,
    *,
    skew_bp: float = SKEW_BP,
    fill_rate: float = SKEW_FILL_RATE,
    refuse_thr: float = float("inf"),
) -> Tuple[Optional[float], bool, bool]:
    """Model C: when toxic, skew quote deeper — may miss fill or improve entry.

    Returns (pnl_or_None, filled, skewed).
    """
    if not toxic_at_entry(t, refuse_thr=refuse_thr):
        return float(t.ret_bp), True, False
    u = _stable_unit(f"{t.strategy}|{t.entry_ts:.6f}|{t.side}|skew")
    if u > float(fill_rate):
        return None, False, True  # no fill
    # filled after safer skew: credit partial skew as entry improvement
    improved = float(t.ret_bp) + float(skew_bp) * 0.75
    return improved, True, True


def metrics_from_pnls(
    pnls: Sequence[float],
    *,
    attempted_n: int,
    filled_n: int,
    zero_mfe_n: int,
) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in pnls], dtype=np.float64)
    n = int(arr.size)
    fill_rate = (100.0 * filled_n / attempted_n) if attempted_n > 0 else 0.0
    zm_rate = (100.0 * zero_mfe_n / filled_n) if filled_n > 0 else 0.0
    if n == 0:
        return {
            "OOS_N": 0,
            "Attempted_N": attempted_n,
            "Filled_N": 0,
            "Fill_Rate_pct": round(fill_rate, 4),
            "Zero_MFE_pct": round(zm_rate, 4),
            "Total_Net_bp": 0.0,
            "Median_bp": None,
            "Leave_top3_net_bp": None,
            "WinRate_pct": 0.0,
            "PF": None,
            "MaxDD_bp": 0.0,
        }
    total = float(arr.sum())
    med = float(np.median(arr))
    top3 = np.sort(arr)[::-1][:3]
    l3 = float(arr.sum() - top3.sum()) if n > 3 else 0.0
    wins = int((arr > 0).sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = None
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    return {
        "OOS_N": n,
        "Attempted_N": attempted_n,
        "Filled_N": filled_n,
        "Fill_Rate_pct": round(fill_rate, 4),
        "Zero_MFE_pct": round(zm_rate, 4),
        "Total_Net_bp": round(total, 6),
        "Median_bp": round(med, 6),
        "Leave_top3_net_bp": round(l3, 6),
        "WinRate_pct": round(100.0 * wins / n, 4),
        "PF": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "MaxDD_bp": round(dd, 6),
    }


def run_model_a(trades: List[Trade]) -> Dict[str, Any]:
    pnls = [t.ret_bp for t in trades]
    zm = sum(1 for t in trades if t.mfe_bp < ZERO_MFE_BP)
    m = metrics_from_pnls(pnls, attempted_n=len(trades), filled_n=len(trades), zero_mfe_n=zm)
    m["model"] = "A_BASELINE_MS1x2_PROT"
    m["Skipped_N"] = 0
    m["IH_Exit_N"] = 0
    m["Skewed_N"] = 0
    return m


def run_model_b(trades: List[Trade]) -> Dict[str, Any]:
    pnls: List[float] = []
    ih_n = 0
    zm = 0
    for t in trades:
        pnl, fired = simulate_ih_exit(t)
        if fired:
            ih_n += 1
        pnls.append(pnl)
        mfe_proxy = t.mfe_bp if not fired else max(0.0, pnl)
        if mfe_proxy < ZERO_MFE_BP:
            zm += 1
    m = metrics_from_pnls(pnls, attempted_n=len(trades), filled_n=len(trades), zero_mfe_n=zm)
    m["model"] = "B_INVENTORY_HAZARD_EXIT"
    m["Skipped_N"] = 0
    m["IH_Exit_N"] = ih_n
    m["Skewed_N"] = 0
    return m


def _rolling_refuse_thr(
    history: List[float], q: float = 0.75, window: int = 100
) -> float:
    if not history:
        return float("inf")
    window = history[-window:] if window > 0 else history
    return float(np.quantile(np.asarray(window, dtype=np.float64), q))


def run_model_c(
    trades: List[Trade],
    *,
    refuse_history: List[float],
    q: float = 0.75,
    window: int = 100,
) -> Dict[str, Any]:
    """Causal rolling toxic threshold: thr from past refuses only (train+seen OOS)."""
    hist = list(refuse_history)
    pnls: List[float] = []
    skew_n = 0
    skip = 0
    zm = 0
    thr_last = float("nan")
    for t in trades:
        thr = _rolling_refuse_thr(hist, q=q, window=window)
        thr_last = thr
        pnl, filled, skewed = simulate_quote_skew(t, refuse_thr=thr)
        hist.append(float(t.liveparity.get("toxic_refuse") or 0.0))
        if skewed:
            skew_n += 1
        if not filled or pnl is None:
            skip += 1
            continue
        pnls.append(float(pnl))
        if t.mfe_bp < ZERO_MFE_BP:
            zm += 1
    m = metrics_from_pnls(
        pnls, attempted_n=len(trades), filled_n=len(pnls), zero_mfe_n=zm
    )
    m["model"] = "C_QUOTE_SKEW"
    m["Skipped_N"] = skip
    m["IH_Exit_N"] = 0
    m["Skewed_N"] = skew_n
    m["toxic_refuse_thr_last"] = thr_last
    return m


def run_model_d(
    trades: List[Trade],
    *,
    refuse_history: List[float],
    q: float = 0.75,
    window: int = 100,
) -> Dict[str, Any]:
    hist = list(refuse_history)
    pnls: List[float] = []
    skew_n = 0
    skip = 0
    ih_n = 0
    zm = 0
    thr_last = float("nan")
    for t in trades:
        thr = _rolling_refuse_thr(hist, q=q, window=window)
        thr_last = thr
        pnl_c, filled, skewed = simulate_quote_skew(t, refuse_thr=thr)
        hist.append(float(t.liveparity.get("toxic_refuse") or 0.0))
        if skewed:
            skew_n += 1
        if not filled or pnl_c is None:
            skip += 1
            continue
        t2 = Trade(
            strategy=t.strategy,
            side=t.side,
            entry_ts=t.entry_ts,
            exit_ts=t.exit_ts,
            hold_s=t.hold_s,
            ret_bp=float(pnl_c),
            mfe_bp=t.mfe_bp + (float(pnl_c) - t.ret_bp) * 0.5,
            mae_bp=max(0.0, t.mae_bp - (float(pnl_c) - t.ret_bp) * 0.25),
            entry_tag=t.entry_tag,
            liveparity=t.liveparity,
        )
        pnl, fired = simulate_ih_exit(t2)
        if fired:
            ih_n += 1
        pnls.append(pnl)
        mfe_proxy = t2.mfe_bp if not fired else max(0.0, pnl)
        if mfe_proxy < ZERO_MFE_BP:
            zm += 1
    m = metrics_from_pnls(
        pnls, attempted_n=len(trades), filled_n=len(pnls), zero_mfe_n=zm
    )
    m["model"] = "D_SKEW_PLUS_IH"
    m["Skipped_N"] = skip
    m["IH_Exit_N"] = ih_n
    m["Skewed_N"] = skew_n
    m["toxic_refuse_thr_last"] = thr_last
    return m


def gate_verdict(model: Dict[str, Any], baseline: Dict[str, Any]) -> str:
    n = int(model.get("OOS_N") or 0)
    if n < OOS_MIN_N:
        return "NEED_MORE_DATA"
    net = float(model.get("Total_Net_bp") or 0.0)
    base_net = float(baseline.get("Total_Net_bp") or 0.0)
    pf = model.get("PF")
    dd = float(model.get("MaxDD_bp") or 0.0)
    base_dd = float(baseline.get("MaxDD_bp") or 0.0)
    # MaxDD improvement: less negative (closer to 0) is better
    dd_ok = dd > base_dd  # e.g. -50 > -80
    pf_ok = pf is not None and float(pf) > 1.20
    net_ok = net > base_net and net > 0.0
    if n >= OOS_MIN_N and net_ok and pf_ok and dd_ok:
        return "PASS"
    return "FAIL_SHADOW_ONLY"


def load_top5_feature_ids(path: Path = TOP5_JSON) -> List[str]:
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        ids = [str(x.get("feature_id")) for x in (doc.get("top5") or []) if x.get("feature_id")]
        assert_no_leak_feature_names(ids)
        return ids
    except Exception:
        return []


def append_experiment_ledger(row: Dict[str, Any], path: Path = EXP_LEDGER) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="MM revival OOS BT Models A-D")
    ap.add_argument("--ledger", type=Path, default=UNIFIED_LEDGER)
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    ap.add_argument("--focus", type=str, default=FOCUS)
    args = ap.parse_args(argv)

    print(
        f"[mm_rev] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    top5_ids = load_top5_feature_ids()
    print(f"[mm_rev] top5_features={top5_ids}", flush=True)
    assert_no_leak_feature_names(top5_ids)

    focus_trades = load_trades(args.ledger, strategies=(args.focus,))
    elite_trades = load_trades(args.ledger, strategies=ELITE7)
    print(
        f"[mm_rev] ledger={args.ledger} focus={args.focus} N={len(focus_trades)} "
        f"elite7_N={len(elite_trades)}",
        flush=True,
    )
    train, test = time_split(focus_trades, TRAIN_FRAC)
    print(
        f"[mm_rev] split train={len(train)} oos={len(test)} "
        f"train_entry_max<{ 'OK' if (not train or not test or max(t.entry_ts for t in train) <= min(t.entry_ts for t in test)) else 'BORDER' }",
        flush=True,
    )

    refuse_hist = [float(t.liveparity.get("toxic_refuse") or 0.0) for t in train]
    refuse_thr0 = fit_toxic_refuse_threshold(train, q=0.75)
    print(
        f"[mm_rev] toxic_refuse_thr_train_p75={refuse_thr0:.4f} "
        f"(C/D use causal rolling p75)",
        flush=True,
    )
    models = {
        "A": run_model_a(test),
        "B": run_model_b(test),
        "C": run_model_c(test, refuse_history=refuse_hist, q=0.75),
        "D": run_model_d(test, refuse_history=refuse_hist, q=0.75),
    }
    base = models["A"]
    for k, m in models.items():
        m["verdict"] = gate_verdict(m, base) if k != "A" else "BASELINE"
        print(
            f"[mm_rev] Model{k} OOS_N={m['OOS_N']} Fill={m['Fill_Rate_pct']:.1f}% "
            f"ZeroMFE={m['Zero_MFE_pct']:.1f}% Net={m['Total_Net_bp']:+.3f} "
            f"WR={m['WinRate_pct']:.1f}% PF={m['PF']} MaxDD={m['MaxDD_bp']:+.3f} "
            f"Skip={m['Skipped_N']} IH={m['IH_Exit_N']} Skew={m['Skewed_N']} "
            f"verdict={m['verdict']}",
            flush=True,
        )

    # elite context (Model A only on each)
    elite_by = {}
    for sid in ELITE7:
        rows = [t for t in elite_trades if t.strategy == sid]
        _, te = time_split(rows, TRAIN_FRAC) if rows else ([], [])
        if te:
            elite_by[sid] = run_model_a(te)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "source": str(args.ledger),
        "focus_strategy": args.focus,
        "train_frac": TRAIN_FRAC,
        "train_n": len(train),
        "oos_n_raw": len(test),
        "params": {
            "cross_friction_bp": CROSS_FRICTION_BP,
            "skew_bp": SKEW_BP,
            "skew_fill_rate": SKEW_FILL_RATE,
            "oos_min_n": OOS_MIN_N,
        },
        "top5_features_used_for_skew_context": top5_ids,
        "models": models,
        "elite7_baseline_oos": elite_by,
        "notes": {
            "causal": "time-ordered split; toxic_at_entry uses liveparity/entry_tag only",
            "ih_path": "piecewise mae→ret path proxy + distilled_policy.decide_ih_exit_mode read-only",
            "pin_untouched": "ML_INVENTORY_HAZARD PIN=1 / live services not modified",
        },
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)

    # append experiment ledger for each non-baseline model
    stdout_sha = hashlib.sha256(
        json.dumps(models, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    for key in ("B", "C", "D"):
        m = models[key]
        delta = float(m["Total_Net_bp"]) - float(base["Total_Net_bp"])
        append_experiment_ledger(
            {
                "ts_jst": datetime.now(JST).isoformat(),
                "hypothesis_id": f"MM_REVIVAL_MODEL_{key}_{datetime.now(JST).strftime('%Y%m%d_%H%M%S')}",
                "family": "MM_REVIVAL_QUOTE_SKEW_IH",
                "features": top5_ids,
                "features_used_n": len(top5_ids),
                "n_oos": int(m["OOS_N"]),
                "oos_n": int(m["OOS_N"]),
                "p_value": None,
                "net_delta_bp": round(delta, 6),
                "leave_top3_net_bp": m.get("Leave_top3_net_bp"),
                "PF": m.get("PF"),
                "verdict": m.get("verdict"),
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                "note": (
                    f"Model{key} vs A; Fill={m['Fill_Rate_pct']}% ZeroMFE={m['Zero_MFE_pct']}% "
                    f"MaxDD={m['MaxDD_bp']}; friction={CROSS_FRICTION_BP}bp skew={SKEW_BP}bp"
                ),
                "stdout_sha256": stdout_sha,
                "report_path": str(args.out),
            }
        )

    print(f"[mm_rev] saved={args.out} ledger_append=3 sha8={stdout_sha}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
