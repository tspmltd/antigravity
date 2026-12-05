#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TOP3 / elite portfolio correlation · overlap · combined equity (offline).

Reads Unified DRYRUN liveparity_v1 ledger only. Does not modify services.
Does not append experiment_ledger.jsonl.
"""
from __future__ import annotations

import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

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

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.prot_normal_paired import leave_top_k_net_bp, profit_factor  # noqa: E402

JST = timezone(timedelta(hours=9))
DEFAULT_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
DEFAULT_OUT = ROOT / "data" / "mm_research" / "multi_strategy_corr" / "top3_portfolio_report.json"

# Expected leaderboard anchors (verification targets)
EXPECTED_N = {"VR1": 80, "VR1_PROT": 80, "MS1x2_PROT": 194}

TOP3 = ("VR1", "VR1_PROT", "MS1x2_PROT")
ELITE8 = (
    "MS1x2_PROT",
    "MS1x2_PROT_MLB",
    "VR1_PROT",
    "VR1",
    "MS1_D1xS10_PROT",
    "MS1_D1xS10",
    "MS1_D2xS10_PROT",
    "MS1_D2xS10",
)


def _parse_iso(s: str) -> datetime:
    raw = str(s).strip()
    return datetime.fromisoformat(raw)


def _to_epoch_s(dt: datetime) -> int:
    return int(dt.timestamp())


def load_trades(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if d.get("sim_model") != "liveparity_v1":
                continue
            if "strategy" not in d or "exit_time" not in d or "entry_time" not in d:
                continue
            d["_entry_dt"] = _parse_iso(d["entry_time"])
            d["_exit_dt"] = _parse_iso(d["exit_time"])
            d["_entry_s"] = _to_epoch_s(d["_entry_dt"])
            d["_exit_s"] = _to_epoch_s(d["_exit_dt"])
            d["_ret_bp"] = float(d.get("ret_bp") or 0.0)
            d["_hold_s"] = float(d.get("hold_s") or (d["_exit_s"] - d["_entry_s"]))
            d["_side"] = str(d.get("side") or "").upper()
            rows.append(d)
    rows.sort(key=lambda r: r["_exit_s"])
    return rows


def metrics_for(trades: Sequence[Dict[str, Any]], span_s: float) -> Dict[str, Any]:
    rets = [float(t["_ret_bp"]) for t in trades]
    n = len(rets)
    if n == 0:
        return {
            "N": 0,
            "Sum_bp": 0.0,
            "Mean_bp": None,
            "Median_bp": None,
            "L3_bp": None,
            "PF": None,
            "MaxDD_bp": 0.0,
            "WinRate_pct": None,
            "Avg_Hold_s": None,
            "Trades_per_hour": 0.0,
        }
    arr = np.asarray(rets, dtype=np.float64)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    maxdd = float((eq - peak).min())
    holds = [float(t["_hold_s"]) for t in trades]
    hours = max(span_s / 3600.0, 1e-9)
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = 0.0
    return {
        "N": n,
        "Sum_bp": float(arr.sum()),
        "Mean_bp": float(arr.mean()),
        "Median_bp": float(np.median(arr)),
        "L3_bp": float(leave_top_k_net_bp(rets, 3)),
        "PF": pf if math.isfinite(pf) else None,
        "MaxDD_bp": maxdd,
        "WinRate_pct": float((arr > 0).sum()) * 100.0 / n,
        "Avg_Hold_s": float(np.mean(holds)),
        "Trades_per_hour": float(n) / hours,
    }


def bucket_series(
    trades: Sequence[Dict[str, Any]],
    strategies: Sequence[str],
    *,
    bucket_s: int,
    t0: int,
    t1: int,
) -> Tuple[np.ndarray, Dict[str, np.ndarray]]:
    """Aggregate ret_bp into exit-time buckets; empty buckets = 0."""
    n_buckets = max(1, (t1 - t0) // bucket_s + 1)
    centers = np.arange(n_buckets, dtype=np.int64) * bucket_s + t0
    series: Dict[str, np.ndarray] = {
        s: np.zeros(n_buckets, dtype=np.float64) for s in strategies
    }
    for t in trades:
        sid = str(t["strategy"])
        if sid not in series:
            continue
        # exit timestamp basis (no look-ahead)
        b = (int(t["_exit_s"]) - t0) // bucket_s
        if 0 <= b < n_buckets:
            series[sid][b] += float(t["_ret_bp"])
    return centers, series


def corr_matrix(
    series: Dict[str, np.ndarray], strategies: Sequence[str], *, nonzero_only: bool
) -> Dict[str, Any]:
    names = list(strategies)
    m = len(names)
    pearson = [[None] * m for _ in range(m)]
    spearman = [[None] * m for _ in range(m)]
    for i, a in enumerate(names):
        for j, b in enumerate(names):
            xa = series[a]
            xb = series[b]
            if nonzero_only:
                mask = (xa != 0.0) | (xb != 0.0)
                xa = xa[mask]
                xb = xb[mask]
            if len(xa) < 3 or float(np.std(xa)) < 1e-15 or float(np.std(xb)) < 1e-15:
                r = None
                rho = None
            else:
                r = float(np.corrcoef(xa, xb)[0, 1])
                # Spearman via rank
                ra = xa.argsort().argsort().astype(np.float64)
                rb = xb.argsort().argsort().astype(np.float64)
                if float(ra.std()) < 1e-15 or float(rb.std()) < 1e-15:
                    rho = None
                else:
                    rho = float(np.corrcoef(ra, rb)[0, 1])
            pearson[i][j] = r
            spearman[i][j] = rho
    return {
        "strategies": names,
        "pearson_r": pearson,
        "spearman_rho": spearman,
        "n_rows": int(len(next(iter(series.values())))),
        "nonzero_only": bool(nonzero_only),
    }


def pair_key_metrics(mat: Dict[str, Any], a: str, b: str) -> Dict[str, Any]:
    names = mat["strategies"]
    i = names.index(a)
    j = names.index(b)
    return {
        "pair": f"{a}__vs__{b}",
        "pearson_r": mat["pearson_r"][i][j],
        "spearman_rho": mat["spearman_rho"][i][j],
    }


def occupancy_masks(
    trades: Sequence[Dict[str, Any]],
    strategies: Sequence[str],
    t0: int,
    t1: int,
) -> Dict[str, np.ndarray]:
    """1-second occupancy masks [t0, t1)."""
    n = max(1, t1 - t0)
    masks = {s: np.zeros(n, dtype=np.uint8) for s in strategies}
    for t in trades:
        sid = str(t["strategy"])
        if sid not in masks:
            continue
        a = max(0, int(t["_entry_s"]) - t0)
        b = min(n, max(a + 1, int(t["_exit_s"]) - t0))
        masks[sid][a:b] = 1
    return masks


def overlap_stats(
    masks: Dict[str, np.ndarray], a: str, b: str
) -> Dict[str, Any]:
    ma = masks[a].astype(bool)
    mb = masks[b].astype(bool)
    n = len(ma)
    both = ma & mb
    either = ma | mb
    only_a = ma & ~mb
    only_b = mb & ~ma
    jacc = float(both.sum()) / float(either.sum()) if either.any() else 0.0
    # complement: fraction of a-idle time where b is active
    a_idle = ~ma
    b_idle = ~mb
    comp_b_when_a_idle = (
        float((a_idle & mb).sum()) / float(a_idle.sum()) if a_idle.any() else None
    )
    comp_a_when_b_idle = (
        float((b_idle & ma).sum()) / float(b_idle.sum()) if b_idle.any() else None
    )
    return {
        "pair": f"{a}__{b}",
        "span_s": n,
        "solo_a_s": int(only_a.sum()),
        "solo_b_s": int(only_b.sum()),
        "solo_a_pct_of_span": 100.0 * float(only_a.sum()) / n,
        "solo_b_pct_of_span": 100.0 * float(only_b.sum()) / n,
        "both_s": int(both.sum()),
        "either_s": int(either.sum()),
        "jaccard": jacc,
        "complement_b_when_a_idle": comp_b_when_a_idle,
        "complement_a_when_b_idle": comp_a_when_b_idle,
        "a_active_pct_of_span": 100.0 * float(ma.sum()) / n,
        "b_active_pct_of_span": 100.0 * float(mb.sum()) / n,
    }


def simultaneous_same_dir_entries(
    trades: Sequence[Dict[str, Any]], a: str, b: str, window_s: int = 5
) -> Dict[str, Any]:
    ea = [
        (int(t["_entry_s"]), t["_side"])
        for t in trades
        if t["strategy"] == a and t["_side"] in ("BUY", "SELL")
    ]
    eb = [
        (int(t["_entry_s"]), t["_side"])
        for t in trades
        if t["strategy"] == b and t["_side"] in ("BUY", "SELL")
    ]
    ea.sort()
    eb.sort()
    hits = 0
    j0 = 0
    for ta, sa in ea:
        while j0 < len(eb) and eb[j0][0] < ta - window_s:
            j0 += 1
        j = j0
        while j < len(eb) and eb[j][0] <= ta + window_s:
            if eb[j][1] == sa:
                hits += 1
                break
            j += 1
    denom = max(len(ea), 1)
    return {
        "pair": f"{a}__{b}",
        "window_s": window_s,
        "n_entries_a": len(ea),
        "n_entries_b": len(eb),
        "n_a_with_same_dir_b_in_window": hits,
        "rate_of_a_entries": float(hits) / float(denom),
    }


def combined_portfolio(
    trades: Sequence[Dict[str, Any]],
    weights: Dict[str, float],
    *,
    t0: int,
    t1: int,
) -> Dict[str, Any]:
    """Combine trade pnls by exit time with strategy weights; equity on exit order."""
    selected = [t for t in trades if t["strategy"] in weights]
    # weighted ret
    weighted = []
    for t in sorted(selected, key=lambda x: x["_exit_s"]):
        w = float(weights[t["strategy"]])
        weighted.append(w * float(t["_ret_bp"]))
    n = len(weighted)
    if n == 0:
        return {
            "Combined_N": 0,
            "Combined_Sum_bp": 0.0,
            "Combined_PF": None,
            "Combined_MaxDD_bp": 0.0,
            "Combined_L3_bp": None,
            "Calmar_Ratio": None,
            "Sharpe_1h": None,
            "weights": weights,
        }
    arr = np.asarray(weighted, dtype=np.float64)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    maxdd = float((eq - peak).min())
    ssum = float(arr.sum())
    calmar = (ssum / abs(maxdd)) if abs(maxdd) > 1e-12 else None
    # 1h sharpe on exit-time hourly buckets (zeros included in [t0,t1])
    n_h = max(1, (t1 - t0) // 3600 + 1)
    hourly = np.zeros(n_h, dtype=np.float64)
    for t, wret in zip(sorted(selected, key=lambda x: x["_exit_s"]), weighted):
        b = (int(t["_exit_s"]) - t0) // 3600
        if 0 <= b < n_h:
            hourly[b] += wret
    std = float(hourly.std(ddof=1)) if n_h > 1 else 0.0
    sharpe = (float(hourly.mean()) / std) if std > 1e-15 else None
    pf = profit_factor(list(arr))
    return {
        "Combined_N": n,
        "Combined_Sum_bp": ssum,
        "Combined_PF": float(pf) if math.isfinite(pf) else None,
        "Combined_MaxDD_bp": maxdd,
        "Combined_L3_bp": float(leave_top_k_net_bp(list(arr), 3)),
        "Calmar_Ratio": calmar,
        "Sharpe_1h": sharpe,
        "weights": weights,
    }


def _json_safe(o: Any) -> Any:
    if isinstance(o, float):
        if not math.isfinite(o):
            return None
        return o
    if isinstance(o, dict):
        return {k: _json_safe(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_json_safe(v) for v in o]
    if isinstance(o, (np.floating,)):
        v = float(o)
        return None if not math.isfinite(v) else v
    if isinstance(o, (np.integer,)):
        return int(o)
    return o


def main() -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    print(
        f"[eval_top3] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY={AUTO_APPLY} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}"
    )
    ledger = DEFAULT_LEDGER
    if not ledger.exists():
        print(f"ERROR ledger_missing path={ledger}")
        return 2

    trades = load_trades(ledger)
    by_s: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        by_s[str(t["strategy"])].append(t)

    counts = {s: len(by_s.get(s, [])) for s in ELITE8}
    for s in sorted(by_s.keys()):
        if s not in counts:
            counts[s] = len(by_s[s])

    # verify TOP3 expected N
    verify = {}
    for s, exp in EXPECTED_N.items():
        got = counts.get(s, 0)
        verify[s] = {"expected": exp, "got": got, "match": got == exp}

    if not trades:
        print("ERROR no_liveparity_trades")
        return 3

    t0 = min(t["_entry_s"] for t in trades)
    t1 = max(t["_exit_s"] for t in trades) + 1
    span_s = float(t1 - t0)
    span_h = span_s / 3600.0

    print(f"[source] path={ledger}")
    print(f"[source] bytes={ledger.stat().st_size}")
    print(
        f"[source] window_entry_jst={datetime.fromtimestamp(t0, JST).isoformat()} "
        f"window_exit_jst={datetime.fromtimestamp(t1 - 1, JST).isoformat()} "
        f"span_h={span_h:.6f}"
    )
    print(f"[source] n_trades_liveparity_v1={len(trades)}")
    print(f"[source] strategy_counts={json.dumps(counts, sort_keys=True)}")
    print(f"[source] top3_n_verify={json.dumps(verify, sort_keys=True)}")
    print(f"[source] elite8={list(ELITE8)} active_with_trades={sum(1 for s in ELITE8 if counts.get(s,0)>0)}")

    # Step 1 baselines
    baselines = {}
    for s in ELITE8:
        baselines[s] = metrics_for(by_s.get(s, []), span_s)
        m = baselines[s]
        print(
            f"[baseline] {s} N={m['N']} Sum_bp={m['Sum_bp']:.6f} Mean_bp={m['Mean_bp']} "
            f"Median_bp={m['Median_bp']} L3_bp={m['L3_bp']} PF={m['PF']} "
            f"MaxDD_bp={m['MaxDD_bp']:.6f} WinRate%={m['WinRate_pct']} "
            f"Avg_Hold_s={m['Avg_Hold_s']} Trades_per_hour={m['Trades_per_hour']:.6f}"
        )

    # Step 2 correlations
    strategies = [s for s in ELITE8 if counts.get(s, 0) > 0]
    corr_block = {}
    for label, bs in (("15m", 900), ("1h", 3600)):
        _, series = bucket_series(trades, strategies, bucket_s=bs, t0=t0, t1=t1)
        full = corr_matrix(series, strategies, nonzero_only=False)
        nz = corr_matrix(series, strategies, nonzero_only=True)
        focus = {
            "VR1_vs_MS1x2_PROT_full": pair_key_metrics(full, "VR1", "MS1x2_PROT"),
            "VR1_PROT_vs_MS1x2_PROT_full": pair_key_metrics(full, "VR1_PROT", "MS1x2_PROT"),
            "VR1_vs_MS1x2_PROT_nonzero": pair_key_metrics(nz, "VR1", "MS1x2_PROT"),
            "VR1_PROT_vs_MS1x2_PROT_nonzero": pair_key_metrics(nz, "VR1_PROT", "MS1x2_PROT"),
        }
        corr_block[label] = {"full": full, "nonzero_buckets": nz, "focus_pairs": focus}
        print(f"[corr_{label}] focus={json.dumps(focus)}")

    # Step 3 overlap (TOP3 pairs + VR1/MS1x2)
    masks = occupancy_masks(trades, list(TOP3), t0, t1)
    overlap = {
        "VR1__MS1x2_PROT": overlap_stats(masks, "VR1", "MS1x2_PROT"),
        "VR1_PROT__MS1x2_PROT": overlap_stats(masks, "VR1_PROT", "MS1x2_PROT"),
        "VR1__VR1_PROT": overlap_stats(masks, "VR1", "VR1_PROT"),
    }
    sync_entries = {
        "VR1__MS1x2_PROT": simultaneous_same_dir_entries(trades, "VR1", "MS1x2_PROT", 5),
        "VR1_PROT__MS1x2_PROT": simultaneous_same_dir_entries(
            trades, "VR1_PROT", "MS1x2_PROT", 5
        ),
        "VR1__VR1_PROT": simultaneous_same_dir_entries(trades, "VR1", "VR1_PROT", 5),
    }
    for k, v in overlap.items():
        print(f"[overlap] {k}={json.dumps(v)}")
    for k, v in sync_entries.items():
        print(f"[sync_entry_5s] {k}={json.dumps(v)}")

    # Step 4 portfolios
    m_vr1 = baselines["VR1"]
    m_vr1p = baselines["VR1_PROT"]
    m_ms = baselines["MS1x2_PROT"]
    inv = {}
    for s, m in (("VR1", m_vr1), ("MS1x2_PROT", m_ms)):
        dd = abs(float(m["MaxDD_bp"]))
        inv[s] = (1.0 / dd) if dd > 1e-12 else 0.0
    inv_sum = sum(inv.values()) or 1.0
    inv_w = {k: v / inv_sum for k, v in inv.items()}

    portfolios = {
        "VR1_only": combined_portfolio(trades, {"VR1": 1.0}, t0=t0, t1=t1),
        "VR1_1x_plus_MS1x2_PROT_1x": combined_portfolio(
            trades, {"VR1": 1.0, "MS1x2_PROT": 1.0}, t0=t0, t1=t1
        ),
        "VR1_PROT_1x_plus_MS1x2_PROT_1x": combined_portfolio(
            trades, {"VR1_PROT": 1.0, "MS1x2_PROT": 1.0}, t0=t0, t1=t1
        ),
        "VR1_plus_MS1x2_PROT_invMaxDD": combined_portfolio(
            trades, inv_w, t0=t0, t1=t1
        ),
    }
    # DD compression vs sum of standalone |MaxDD|
    for name, combo_strats in (
        ("VR1_1x_plus_MS1x2_PROT_1x", ("VR1", "MS1x2_PROT")),
        ("VR1_PROT_1x_plus_MS1x2_PROT_1x", ("VR1_PROT", "MS1x2_PROT")),
        ("VR1_plus_MS1x2_PROT_invMaxDD", ("VR1", "MS1x2_PROT")),
    ):
        sum_abs_dd = sum(abs(float(baselines[s]["MaxDD_bp"])) for s in combo_strats)
        comb_dd = abs(float(portfolios[name]["Combined_MaxDD_bp"]))
        portfolios[name]["Standalone_SumAbsMaxDD_bp"] = sum_abs_dd
        portfolios[name]["Delta_MaxDD_bp"] = comb_dd - sum_abs_dd
        portfolios[name]["DD_compression_bp"] = sum_abs_dd - comb_dd

    for k, v in portfolios.items():
        print(f"[portfolio] {k}={json.dumps(_json_safe(v))}")

    report = {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY": AUTO_APPLY,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "source": {
            "path": str(ledger),
            "bytes": ledger.stat().st_size,
            "sim_model": "liveparity_v1",
            "n_trades": len(trades),
            "strategy_counts": counts,
            "top3_n_verify": verify,
            "window_entry_jst": datetime.fromtimestamp(t0, JST).isoformat(),
            "window_exit_jst": datetime.fromtimestamp(t1 - 1, JST).isoformat(),
            "span_h": span_h,
            "elite_list": list(ELITE8),
            "elite_active_with_trades": sum(1 for s in ELITE8 if counts.get(s, 0) > 0),
        },
        "baselines": baselines,
        "correlations": corr_block,
        "overlap": overlap,
        "sync_same_dir_entries_5s": sync_entries,
        "portfolios": portfolios,
    }
    out = DEFAULT_OUT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(_json_safe(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[wrote] path={out} bytes={out.stat().st_size}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
