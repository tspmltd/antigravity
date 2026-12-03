#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Long-horizon (1–2y) TF Gate v2 audit — F1/F2/F3 focused grids (trials=75).

Primary data: data/mm_research/long_horizon_ohlcv/btc_jpy_{15m,30m}_gmo.parquet
Cross-check: frozen params on local mid_horizon_lab bars_{15m,30m}.parquet (49d).
READ-ONLY. No ledger / LIVE / feeder / shadow edits.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402
from scripts.research.mid_horizon_tf_v2_bt import (  # noqa: E402
    plateau_3x3,
    simulate_m1,
    simulate_m2,
    simulate_m3,
    slice_metrics,
    trades_to_arrays,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "long_horizon_tf_v2_bt.md"
OUT_JSON = OUT_DIR / "long_horizon_tf_v2_bt.json"
LONG_DIR = ROOT / "data" / "mm_research" / "long_horizon_ohlcv"
LOCAL_DIR = ROOT / "data" / "mm_research" / "mid_horizon_lab"
FETCH_META = LONG_DIR / "fetch_meta.json"

TRAIN_FRAC = 0.60
N_FOLDS = 5
EXEC_MODEL = "HONEST_TAKER"
C_RT_PRIMARY = 2.50
C_RT_GRID = (1.50, 2.50, 3.00, 4.00)

# F1 M2 15m boundary-shifted
F1_EMA_FAST = [8, 10, 12, 16, 20]
F1_Z_TH = [0.0, 0.1, 0.2, 0.3, 0.4]
# F2 M1 30m
F2_N_ENTRY = [12, 16, 20, 28, 36]
F2_EXIT_RATIO = [0.25, 0.35, 0.45, 0.55, 0.65]
# F3 M3 30m
F3_K_ATR = [1.5, 2.0, 2.5, 3.0, 3.5]
F3_M_TRAIL = [2.0, 2.5, 3.0, 3.5, 4.0]

BAR_HOURS = {"15m": 0.25, "30m": 0.5}


def load_parquet(path: Path) -> Dict[str, Any]:
    import duckdb

    assert path.exists(), path
    con = duckdb.connect(":memory:")
    con.execute("SET threads TO 1; SET memory_limit='1GB';")
    df = con.execute(
        f"""
        SELECT ts_ms, ts_jst, open, high, low, close, volume
        FROM '{path.resolve()}'
        ORDER BY ts_ms
        """
    ).fetchdf()
    con.close()
    ts_ms = df["ts_ms"].to_numpy(dtype=np.int64)
    dt = np.diff(ts_ms.astype(np.float64), prepend=float(ts_ms[0]))
    med = float(np.median(dt[1:])) if len(dt) > 1 else 1.0
    gap_after = np.zeros(len(ts_ms), dtype=np.bool_)
    gap_after[:-1] = dt[1:] > 2.5 * med
    return {
        "path": str(path),
        "ts_ms": ts_ms,
        "ts_jst": df["ts_jst"].astype(str).to_numpy(),
        "open": df["open"].to_numpy(dtype=np.float64),
        "high": df["high"].to_numpy(dtype=np.float64),
        "low": df["low"].to_numpy(dtype=np.float64),
        "close": df["close"].to_numpy(dtype=np.float64),
        "volume": df["volume"].to_numpy(dtype=np.float64),
        "spread_bp_med": np.full(len(ts_ms), np.nan),
        "n": int(len(ts_ms)),
        "span_days": float((ts_ms[-1] - ts_ms[0]) / 1000.0 / 86400.0),
        "n_gaps": int(gap_after.sum()),
        "median_dt_ms": med,
        "gap_after": gap_after,
    }


def eval_one(
    *,
    family: str,
    arch: str,
    tf: str,
    params: Dict[str, Any],
    bar: Dict[str, Any],
    entry_i: np.ndarray,
    gross: np.ndarray,
    hold: np.ndarray,
    trials_tested: int,
    plateau_flag: bool,
    c_rt: float = C_RT_PRIMARY,
) -> Dict[str, Any]:
    n = bar["n"]
    split = int(n * TRAIN_FRAC)
    fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)
    bh = BAR_HOURS[tf]
    tr = slice_metrics(entry_i, gross, hold, 0, split, c_rt, bh, split)
    oo = slice_metrics(entry_i, gross, hold, split, n, c_rt, bh, n - split)
    folds = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        fs = slice_metrics(entry_i, gross, hold, a, b, c_rt, bh, b - a)
        folds.append(
            {
                "fold": f + 1,
                "pf": fs["PF"],
                "N": fs["N"],
                "net_bp": fs["net_bp"],
                "WR%": fs["WR"],
                "MaxDD_bp": fs["MaxDD_bp"],
                "span_days": round((bar["ts_ms"][b - 1] - bar["ts_ms"][a]) / 1000.0 / 86400.0, 3),
            }
        )
    wf_pass = sum(1 for f in folds if f["pf"] > 1.0)
    p = oo["p_value"]
    adj = p * float(trials_tested)
    gate_entry = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "exec_model": EXEC_MODEL,
        "train_pf": tr["PF"],
        "oos_pf": oo["PF"],
        "oos_n": oo["N"],
        "oos_net_bp": oo["net_bp"],
        "plateau_3x3_pass": plateau_flag,
        "trials_tested": trials_tested,
        "p_value": p,
        "adjusted_p_value": adj,
        "wf_folds": folds,
    }
    ok, reasons = evaluate_v2_gates(gate_entry)
    return {
        "family": family,
        "archetype": arch,
        "timeframe": tf,
        "params": params,
        "exec_model": EXEC_MODEL,
        "c_rt": c_rt,
        "train_pf": tr["PF"],
        "train_n": tr["N"],
        "train_net_bp": tr["net_bp"],
        "oos_pf": oo["PF"],
        "oos_n": oo["N"],
        "oos_net_bp": oo["net_bp"],
        "WR%": oo["WR"],
        "Avg_Win_bp": oo["Avg_Win_bp"],
        "Avg_Loss_bp": oo["Avg_Loss_bp"],
        "Payoff": oo["Payoff"],
        "Avg_Hold_h": oo["Avg_Hold_h"],
        "Time_In_Market%": oo["Time_In_Market%"],
        "MaxDD_bp": oo["MaxDD_bp"],
        "wf_folds": folds,
        "wf_pass": wf_pass,
        "plateau_3x3_pass": plateau_flag,
        "p_value": p,
        "p_raw": p,
        "adjusted_p_value": round(adj, 8),
        "trials_tested": trials_tested,
        "gate_v2_ok": bool(ok),
        "gate_v2_reasons": reasons,
        "dataset_span_days": round(bar["span_days"], 3),
        "dataset_path": bar["path"],
    }


def run_family(
    family: str,
    arch: str,
    tf: str,
    bar: Dict[str, Any],
    axis1: List[Any],
    axis2: List[Any],
    sim_fn,
    param_builder,
    trials_tested: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    shape = (len(axis1), len(axis2))
    train_pf = np.full(shape, np.nan)
    oos_pf = np.full(shape, np.nan)
    oos_n = np.full(shape, 0.0)
    raw: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    stubs = []
    for i, a1 in enumerate(axis1):
        for j, a2 in enumerate(axis2):
            params = param_builder(a1, a2)
            trades = sim_fn(bar, params)
            e_i, gross, hold = trades_to_arrays(trades)
            raw[(i, j)] = (e_i, gross, hold)
            n = bar["n"]
            split = int(n * TRAIN_FRAC)
            bh = BAR_HOURS[tf]
            tr = slice_metrics(e_i, gross, hold, 0, split, C_RT_PRIMARY, bh, split)
            oo = slice_metrics(e_i, gross, hold, split, n, C_RT_PRIMARY, bh, n - split)
            train_pf[i, j] = tr["PF"]
            oos_pf[i, j] = oo["PF"]
            oos_n[i, j] = oo["N"]
            stubs.append((i, j, params))
    out = []
    for i, j, params in stubs:
        e_i, gross, hold = raw[(i, j)]
        pflag = bool(plateau_3x3(train_pf, oos_pf, oos_n, i, j))
        rec = eval_one(
            family=family,
            arch=arch,
            tf=tf,
            params=params,
            bar=bar,
            entry_i=e_i,
            gross=gross,
            hold=hold,
            trials_tested=trials_tested,
            plateau_flag=pflag,
            c_rt=C_RT_PRIMARY,
        )
        rec["_raw"] = (e_i, gross, hold)
        out.append(rec)
    return out, {"train_pf": train_pf, "oos_pf": oos_pf, "oos_n": oos_n}


def cost_and_folds(rec: Dict[str, Any], bar: Dict[str, Any]) -> Dict[str, Any]:
    e_i, gross, hold = rec["_raw"]
    n = bar["n"]
    split = int(n * TRAIN_FRAC)
    fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)
    bh = BAR_HOURS[rec["timeframe"]]
    cost_table = {}
    folds_by_cost = {}
    for c in C_RT_GRID:
        tr = slice_metrics(e_i, gross, hold, 0, split, c, bh, split)
        oo = slice_metrics(e_i, gross, hold, split, n, c, bh, n - split)
        folds = []
        for f in range(N_FOLDS):
            a, b = int(fold_edges[f]), int(fold_edges[f + 1])
            fs = slice_metrics(e_i, gross, hold, a, b, c, bh, b - a)
            folds.append(
                {
                    "fold": f + 1,
                    "pf": fs["PF"],
                    "N": fs["N"],
                    "net_bp": fs["net_bp"],
                    "WR%": fs["WR"],
                    "MaxDD_bp": fs["MaxDD_bp"],
                }
            )
        cost_table[str(c)] = {
            "train_pf": tr["PF"],
            "train_n": tr["N"],
            "oos_pf": oo["PF"],
            "oos_n": oo["N"],
            "oos_net_bp": oo["net_bp"],
            "WR%": oo["WR"],
            "Payoff": oo["Payoff"],
            "Avg_Hold_h": oo["Avg_Hold_h"],
            "MaxDD_bp": oo["MaxDD_bp"],
        }
        folds_by_cost[str(c)] = folds
    return {"cost_table": cost_table, "folds_by_cost": folds_by_cost}


def frozen_local_crosscheck(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Apply frozen params on local 49d bitFlyer-derived bars (no re-tune)."""
    tf = rec["timeframe"]
    path = LOCAL_DIR / f"bars_{tf}.parquet"
    if not path.exists():
        return {"ok": False, "reason": "missing_local", "path": str(path)}
    bar = load_parquet(path)
    bar["bar_hours"] = BAR_HOURS[tf]
    params = rec["params"]
    if rec["archetype"] == "M2":
        trades = simulate_m2(bar, int(params["EMA_fast"]), float(params["z_th"]))
    elif rec["archetype"] == "M1":
        trades = simulate_m1(bar, int(params["N_entry"]), float(params["exit_ratio"]))
    else:
        trades = simulate_m3(bar, float(params["k_atr"]), float(params["m_trail"]))
    e_i, gross, hold = trades_to_arrays(trades)
    n = bar["n"]
    split = int(n * TRAIN_FRAC)
    out = {"ok": True, "path": str(path), "span_days": round(bar["span_days"], 3), "by_crt": {}}
    for c in (2.50, 3.00):
        tr = slice_metrics(e_i, gross, hold, 0, split, c, BAR_HOURS[tf], split)
        oo = slice_metrics(e_i, gross, hold, split, n, c, BAR_HOURS[tf], n - split)
        out["by_crt"][str(c)] = {
            "train_pf": tr["PF"],
            "train_n": tr["N"],
            "oos_pf": oo["PF"],
            "oos_n": oo["N"],
            "oos_net_bp": oo["net_bp"],
            "WR%": oo["WR"],
            "MaxDD_bp": oo["MaxDD_bp"],
            "Payoff": oo["Payoff"],
            "Avg_Hold_h": oo["Avg_Hold_h"],
        }
    return out


def main() -> None:
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()

    path_15 = LONG_DIR / "btc_jpy_15m_gmo.parquet"
    path_30 = LONG_DIR / "btc_jpy_30m_gmo.parquet"
    if not path_15.exists() or not path_30.exists():
        raise SystemExit(
            f"Missing long OHLCV. Run scripts/research/fetch_long_ohlcv_btc.py first. "
            f"have_15={path_15.exists()} have_30={path_30.exists()}"
        )

    print("[long_tf] load long OHLCV…", flush=True)
    bar15 = load_parquet(path_15)
    bar30 = load_parquet(path_30)
    bar15["bar_hours"] = 0.25
    bar30["bar_hours"] = 0.5
    fetch_meta = {}
    if FETCH_META.exists():
        fetch_meta = json.loads(FETCH_META.read_text(encoding="utf-8"))

    trials_tested = 3 * 5 * 5  # 75
    print(f"[long_tf] trials_tested={trials_tested}", flush=True)

    all_recs: List[Dict[str, Any]] = []

    # F1
    print("[long_tf] F1 M2 15m…", flush=True)

    def sim_m2(bar, params):
        return simulate_m2(bar, int(params["EMA_fast"]), float(params["z_th"]))

    f1, _ = run_family(
        "F1",
        "M2",
        "15m",
        bar15,
        F1_EMA_FAST,
        F1_Z_TH,
        sim_m2,
        lambda a, b: {"EMA_fast": a, "EMA_slow": int(3 * a), "z_th": b},
        trials_tested,
    )
    all_recs.extend(f1)

    # F2
    print("[long_tf] F2 M1 30m…", flush=True)

    def sim_m1(bar, params):
        return simulate_m1(bar, int(params["N_entry"]), float(params["exit_ratio"]))

    f2, _ = run_family(
        "F2",
        "M1",
        "30m",
        bar30,
        F2_N_ENTRY,
        F2_EXIT_RATIO,
        sim_m1,
        lambda a, b: {"N_entry": a, "exit_ratio": b},
        trials_tested,
    )
    all_recs.extend(f2)

    # F3
    print("[long_tf] F3 M3 30m…", flush=True)

    def sim_m3(bar, params):
        return simulate_m3(bar, float(params["k_atr"]), float(params["m_trail"]))

    f3, _ = run_family(
        "F3",
        "M3",
        "30m",
        bar30,
        F3_K_ATR,
        F3_M_TRAIL,
        sim_m3,
        lambda a, b: {"k_atr": a, "m_trail": b, "EMA_base": 20, "ATR_n": 14},
        trials_tested,
    )
    all_recs.extend(f3)

    passed = [r for r in all_recs if r["gate_v2_ok"]]
    best_by_fam: Dict[str, Any] = {}
    anatomy: Dict[str, Any] = {}
    for fam, bar in (("F1", bar15), ("F2", bar30), ("F3", bar30)):
        cand = [r for r in all_recs if r["family"] == fam]
        cand.sort(
            key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"], r["wf_pass"]),
            reverse=True,
        )
        best = cand[0]
        best_by_fam[fam] = {k: v for k, v in best.items() if k != "_raw"}
        anat = cost_and_folds(best, bar)
        anat["local_crosscheck"] = frozen_local_crosscheck(best)
        anatomy[fam] = anat
        anatomy[fam]["best_params"] = best["params"]
        anatomy[fam]["best_gate_ok"] = best["gate_v2_ok"]
        anatomy[fam]["best_reasons"] = best["gate_v2_reasons"]

    if passed:
        verdict = "GO"
    else:
        near = [
            r
            for r in all_recs
            if r["train_pf"] >= 1.15
            and r["oos_pf"] >= 1.20
            and r["oos_n"] >= 30
            and r["oos_net_bp"] > 0
            and r["wf_pass"] >= 4
        ]
        verdict = "CONDITIONAL" if near else "NO-GO"

    report = {
        "schema": "long_horizon_tf_v2_bt/v1",
        "exec_model": EXEC_MODEL,
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "cost_contract": {
            "c_rt_primary_bp": C_RT_PRIMARY,
            "c_rt_grid_bp": list(C_RT_GRID),
            "fill_rule": "signal_close_t_exec_open_t_plus_1",
        },
        "dataset": {
            "15m": {
                "path": bar15["path"],
                "rows": bar15["n"],
                "span_days": round(bar15["span_days"], 3),
                "ts_min": str(bar15["ts_jst"][0]),
                "ts_max": str(bar15["ts_jst"][-1]),
                "n_gaps": bar15["n_gaps"],
            },
            "30m": {
                "path": bar30["path"],
                "rows": bar30["n"],
                "span_days": round(bar30["span_days"], 3),
                "ts_min": str(bar30["ts_jst"][0]),
                "ts_max": str(bar30["ts_jst"][-1]),
                "n_gaps": bar30["n_gaps"],
            },
            "fetch_meta_overlap": fetch_meta.get("overlap"),
            "source": "GMO_Coin_public BTC/JPY",
        },
        "grid": {
            "F1_EMA_fast": F1_EMA_FAST,
            "F1_z_th": F1_Z_TH,
            "F2_N_entry": F2_N_ENTRY,
            "F2_exit_ratio": F2_EXIT_RATIO,
            "F3_k_atr": F3_K_ATR,
            "F3_m_trail": F3_M_TRAIL,
            "trials_tested": trials_tested,
        },
        "trials_tested": trials_tested,
        "n_gate_pass": len(passed),
        "verdict": verdict,
        "best_by_family": best_by_fam,
        "anatomy": {
            fam: {
                "cost_table": anatomy[fam]["cost_table"],
                "folds_by_cost": anatomy[fam]["folds_by_cost"],
                "local_crosscheck": anatomy[fam]["local_crosscheck"],
                "best_params": anatomy[fam]["best_params"],
                "best_gate_ok": anatomy[fam]["best_gate_ok"],
                "best_reasons": anatomy[fam]["best_reasons"],
            }
            for fam in ("F1", "F2", "F3")
        },
        "passed": [{k: v for k, v in r.items() if k != "_raw"} for r in passed],
        "top20": [
            {k: v for k, v in r.items() if k != "_raw"}
            for r in sorted(
                all_recs, key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"]), reverse=True
            )[:20]
        ],
        "all_results": [{k: v for k, v in r.items() if k != "_raw"} for r in all_recs],
        "elapsed_s": round(time.time() - t_all, 1),
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines: List[str] = []
    lines.append("# Long-Horizon TF Gate v2 Audit (1–2y BTC/JPY)\n\n")
    lines.append(f"- exec_model: `{EXEC_MODEL}` | c_rt primary={C_RT_PRIMARY}bp\n")
    lines.append(f"- trials_tested: **{trials_tested}** | gate_pass: **{len(passed)}**\n")
    lines.append(f"- **Verdict: {verdict}** | elapsed {report['elapsed_s']}s\n\n")

    lines.append("## Table 1 — Dataset + F1/F2/F3 best\n\n")
    lines.append("| TF | source | rows | span_days | ts_min | ts_max | gaps |\n")
    lines.append("|---|---|---:|---:|---|---|---:|\n")
    for tf, b in (("15m", bar15), ("30m", bar30)):
        lines.append(
            f"| {tf} | GMO BTC/JPY | {b['n']} | {b['span_days']:.3f} | {b['ts_jst'][0]} | "
            f"{b['ts_jst'][-1]} | {b['n_gaps']} |\n"
        )
    ov = fetch_meta.get("overlap") or {}
    lines.append(
        f"\nOverlap vs local 15m: corr={ov.get('ret_pearson_corr')} "
        f"n={ov.get('n_overlap_bars')} ratio_med={ov.get('price_ratio_median')}\n\n"
    )
    lines.append(
        "| Fam | Arch/TF | params | TrainPF/N | OOS_PF/N | WR% | Payoff | Hold_h | "
        "OOS_sum | MaxDD | WF | plat | p_raw | p_adj | Gate |\n"
    )
    lines.append(
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|\n"
    )
    for fam in ("F1", "F2", "F3"):
        b = best_by_fam[fam]
        lines.append(
            f"| {fam} | {b['archetype']}/{b['timeframe']} | `{b['params']}` | "
            f"{b['train_pf']}/{b['train_n']} | {b['oos_pf']}/{b['oos_n']} | "
            f"{b['WR%']} | {b['Payoff']} | {b['Avg_Hold_h']} | {b['oos_net_bp']} | "
            f"{b['MaxDD_bp']} | {b['wf_pass']}/5 | {b['plateau_3x3_pass']} | "
            f"{b['p_raw']} | {b['adjusted_p_value']} | "
            f"{'PASS' if b['gate_v2_ok'] else 'FAIL'} |\n"
        )

    lines.append("\n## Table 2 — WF + cost + local 49d cross-check\n\n")
    for fam in ("F1", "F2", "F3"):
        an = anatomy[fam]
        b = best_by_fam[fam]
        lines.append(f"### {fam} `{b['params']}`\n\n")
        lines.append("| c_rt | Fold | PF | N | net | WR% | MaxDD |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|\n")
        for c in C_RT_GRID:
            for fr in an["folds_by_cost"][str(c)]:
                lines.append(
                    f"| {c} | {fr['fold']} | {fr['pf']} | {fr['N']} | {fr['net_bp']} | "
                    f"{fr['WR%']} | {fr['MaxDD_bp']} |\n"
                )
        lines.append("\n| c_rt | TrainPF | OOS_PF | OOS_N | OOS_net | WR% | Payoff | Hold_h | MaxDD |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
        for c in C_RT_GRID:
            ct = an["cost_table"][str(c)]
            lines.append(
                f"| {c} | {ct['train_pf']} | {ct['oos_pf']} | {ct['oos_n']} | "
                f"{ct['oos_net_bp']} | {ct['WR%']} | {ct['Payoff']} | "
                f"{ct['Avg_Hold_h']} | {ct['MaxDD_bp']} |\n"
            )
        lc = an["local_crosscheck"]
        lines.append(f"\nLocal 49d cross-check: `{lc}`\n\n")

    lines.append("## Table 3 — Governance\n\n")
    lines.append("- audit_agent_work.py: run post-hoc\n")
    lines.append(f"- **Verdict: {verdict}**\n")
    lines.append(
        f"\nGovernance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(
        f"[long_tf] DONE verdict={verdict} pass={len(passed)} "
        f"elapsed={report['elapsed_s']}s → {OUT_MD}",
        flush=True,
    )


if __name__ == "__main__":
    main()
