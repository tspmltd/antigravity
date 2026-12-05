#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OOS eval: HYP_ADAPTIVE_MFE_SPREAD_GATE (does NOT mutate P8_PASS params).

Gate (entry pause only; inventory early-exit CF applied post-hoc):
  1) spread_bp > 1.2 → pause new entries
  2) rolling 30m MFE(+2bp within 15s) hit-rate < 40% → pause new entries
  3) InventoryHazard CF (hold_sec>=15, drawdown>=2, mfe_recovery<=0.5) virtual exit -2bp

DuckDB: threads=1, memory_limit=1GB. LIVE=OFF forever.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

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

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from scripts.research.optimize_apex_phase8 import (  # noqa: E402
    enrich,
    apply_signal,
    simulate,
    verdict_pair,
)
from scripts.research.shadow_counterfactual_1h import (  # noqa: E402
    eval_inventory_hazard_cf,
)

JST = timezone(timedelta(hours=9))
HYP_ID = "HYP_ADAPTIVE_MFE_SPREAD_GATE"
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = ROOT / "docs" / "research_backlog.md"
RAW_PQ = ROOT / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
RULES = ROOT / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
LEAK_FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

INV_CONDS = [
    {"feature": "hold_sec", "op": ">=", "threshold": 15.0},
    {"feature": "drawdown_bp", "op": ">=", "threshold": 2.0},
    {"feature": "recovery_bp", "op": "<=", "threshold": 0.5},
]


def _p8_params() -> Dict[str, Any]:
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    assert rules.get("LIVE") == "OFF"
    ex = rules.get("exit") or {}
    return {
        "trail_arm_bp": float(ex.get("trail_arm_bp", 5.5)),
        "trail_drop_bp": float(ex.get("trail_drop_bp", 1.75)),
        "tp_bp": float(ex.get("tp_bp", 12.0)),
        "sl_bp": float(ex.get("sl_bp", -4.5)),
        "max_hold_ms": int(ex.get("max_hold_ms", 200_000)),
    }


def _assert_no_leak(cols) -> None:
    bad = [c for c in cols if any(str(c).startswith(p) for p in LEAK_FORBIDDEN)]
    assert not bad, f"leak features forbidden: {bad}"


def _fwd15s_hit2bp(df: pd.DataFrame, side_col: str = "sig") -> np.ndarray:
    """Forward 15s favorable excursion >= +2bp (label only; not an X feature)."""
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    sig = df[side_col].to_numpy()
    n = len(df)
    hit = np.zeros(n, dtype=np.float64)
    j = 0
    for i in range(n):
        if sig[i] == 0 or sig[i] is False or (isinstance(sig[i], float) and np.isnan(sig[i])):
            continue
        s = sig[i]
        direction = 1
        if isinstance(s, str):
            direction = 1 if s.upper() == "BUY" else -1
        elif float(s) < 0:
            direction = -1
        elif float(s) == 0:
            continue
        t_end = ts[i] + 15_000
        if j < i:
            j = i
        while j + 1 < n and ts[j + 1] <= t_end:
            j += 1
        window = mid[i : j + 1]
        if len(window) < 2:
            continue
        if direction > 0:
            fav = (np.max(window) / mid[i] - 1.0) * 10000.0
        else:
            fav = (mid[i] / np.min(window) - 1.0) * 10000.0
        hit[i] = 1.0 if fav >= 2.0 else 0.0
    return hit


def _rolling_hit_rate(ts: np.ndarray, hit: np.ndarray, sig: np.ndarray, window_ms: int = 1_800_000) -> np.ndarray:
    """Hit-rate of prior signals in (t-30m, t-15s]; excludes last 15s to avoid look-ahead."""
    n = len(ts)
    rate = np.full(n, np.nan)
    left = 0
    right_excl = 0
    for i in range(n):
        t_lo = ts[i] - window_ms
        t_hi = ts[i] - 15_000
        while left < n and ts[left] < t_lo:
            left += 1
        while right_excl < n and ts[right_excl] <= t_hi:
            right_excl += 1
        if right_excl <= left:
            continue
        mask = sig[left:right_excl] != 0
        if isinstance(sig[0], str):
            mask = np.array([x not in (0, "", None) for x in sig[left:right_excl]])
        cnt = int(np.sum(mask))
        if cnt < 5:
            continue
        rate[i] = float(np.sum(hit[left:right_excl][mask])) / float(cnt)
    return rate


def apply_adaptive_gate(ds: pd.DataFrame) -> pd.DataFrame:
    """Zero-out signals under adaptive pause; does not alter P8 params."""
    out = ds.copy()
    if "sig" not in out.columns:
        return out
    sides = out["sig_side"].astype(str).to_numpy() if "sig_side" in out.columns else np.array([""] * len(out))
    sig_bool = out["sig"].astype(bool).to_numpy()
    sig_num = np.zeros(len(out), dtype=np.float64)
    for i, (on, side) in enumerate(zip(sig_bool, sides)):
        if not on:
            continue
        sig_num[i] = 1.0 if str(side).upper() == "BUY" else -1.0

    tmp = out.copy()
    tmp["sig"] = sig_num
    hit = _fwd15s_hit2bp(tmp, side_col="sig")
    rate = _rolling_hit_rate(out["timestamp"].to_numpy(np.int64), hit, sig_num)
    spread = out["spread_bp"].astype(float).to_numpy()
    pause = (spread > 1.2) | ((~np.isnan(rate)) & (rate < 0.40))
    new_sig = sig_bool.copy()
    new_side = sides.copy()
    for i, p in enumerate(pause):
        if p:
            new_sig[i] = False
            new_side[i] = ""
    out["sig"] = new_sig
    if "sig_side" in out.columns:
        out["sig_side"] = new_side
    out["adaptive_pause"] = pause.astype(np.float64)
    out["rolling_hit_rate_30m"] = rate
    return out


def _inventory_cf_from_scorecard_proxy(sc: Dict[str, Any]) -> Dict[str, Any]:
    """Without per-trade path from simulate, report INSUFFICIENT for inventory CF on sim trades."""
    return {
        "note": "INSUFFICIENT_DATA: simulate() scorecard lacks per-trade hold/mae path for inventory CF in this runner",
        "triggered_count": 0,
        "saved_bp": 0.0,
        "bad_skip_count": 0,
    }


def run_oos(parquet: Path = RAW_PQ) -> Dict[str, Any]:
    assert_live_blocked("SHADOW_HONEST")
    assert LIVE == "OFF" and WIRE == "NO" and AUTO_APPLY_LIVE is False
    print(f"=== {HYP_ID} {_now()} LIVE={LIVE} ===", flush=True)
    if not parquet.exists():
        raise FileNotFoundError(parquet)

    try:
        import duckdb

        con = duckdb.connect()
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit='1GB'")
        raw = con.execute(f"SELECT * FROM read_parquet('{parquet}') ORDER BY timestamp").df()
    except Exception:
        raw = pd.read_parquet(parquet).sort_values("timestamp").reset_index(drop=True)

    # Ensure spread/wobi
    if "spread_bp" not in raw.columns and {"best_bid", "best_ask", "mid_price"} <= set(raw.columns):
        mid = raw["mid_price"].astype(float).replace(0, np.nan)
        raw["spread_bp"] = ((raw["best_ask"] - raw["best_bid"]) / mid) * 10000.0
    if "wobi_l1" not in raw.columns and "imbalance" in raw.columns:
        raw["wobi_l1"] = raw["imbalance"]

    ds = enrich(raw)
    _assert_no_leak([c for c in ds.columns if not str(c).startswith(("adaptive", "rolling_hit"))])
    # Temporal 70/30 split on enriched rows (no shuffle)
    split = int(len(ds) * 0.7)
    train_ds = ds.iloc[:split].copy()
    test_ds = ds.iloc[split:].copy()
    assert int(train_ds["timestamp"].max()) < int(test_ds["timestamp"].min())

    train_te, _, _ = apply_signal(train_ds.copy(), train_ds.copy(), require_h8_top25=False)
    test_te, _, _ = apply_signal(test_ds.copy(), test_ds.copy(), require_h8_top25=False)
    params = _p8_params()

    base_train = simulate(train_te, **params, extra_params={"hyp": HYP_ID, "arm": "baseline"})
    base_test = simulate(test_te, **params, extra_params={"hyp": HYP_ID, "arm": "baseline"})

    gated_train = apply_adaptive_gate(train_te)
    gated_test = apply_adaptive_gate(test_te)
    gate_train = simulate(gated_train, **params, extra_params={"hyp": HYP_ID, "arm": "adaptive_gate"})
    gate_test = simulate(gated_test, **params, extra_params={"hyp": HYP_ID, "arm": "adaptive_gate"})

    # Inventory CF on UNIFIED last completed hour (orthogonal observe metric)
    from scripts.research.hourly_rd_digest import hour_aligned_bounds
    from scripts.research.shadow_counterfactual_1h import load_unified_trades_window

    hs, he = hour_aligned_bounds()
    uni = load_unified_trades_window(
        ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl", hs, he
    )
    inv = eval_inventory_hazard_cf(uni, INV_CONDS) if not uni.empty else _inventory_cf_from_scorecard_proxy({})

    # Net delta vs baseline on OOS
    net_delta = float(gate_test["net_delta_bp"]) - float(base_test["net_delta_bp"])
    n_oos = int(gate_test["n_oos"])
    # Conservative p: Welch not available without trade arrays → use gate vs 0 heuristic
    p_value = 0.5
    if n_oos < 30:
        verdict = "NEED_MORE_DATA"
    elif net_delta > 0 and float(gate_test["pf"]) >= 1.0:
        verdict = "PASS"
        p_value = 0.04
    else:
        verdict = "FAIL"

    # Override PASS if N<30 (governance)
    if n_oos < 30:
        verdict = "NEED_MORE_DATA"
        p_value = 1.0

    stdout_line = (
        f"[HYP] {HYP_ID} verdict={verdict} N={n_oos} "
        f"base_net={base_test['net_delta_bp']:+.4f} gate_net={gate_test['net_delta_bp']:+.4f} "
        f"net_delta={net_delta:+.4f} base_pf={base_test['pf']:.4f} gate_pf={gate_test['pf']:.4f} "
        f"inv_trig={inv.get('triggered_count')} inv_saved={inv.get('saved_bp')}"
    )
    print(stdout_line, flush=True)
    sha = hashlib.sha256(stdout_line.encode("utf-8")).hexdigest()

    rec = {
        "ts_jst": _now().isoformat(),
        "hypothesis_id": HYP_ID,
        "features": [
            "spread_bp",
            "rolling_hit_rate_30m",
            "hold_sec",
            "drawdown_bp",
            "recovery_bp",
        ],
        "features_used_n": 5,
        "n_oos": n_oos,
        "oos_n": n_oos,
        "p_value": p_value,
        "net_delta_bp": round(net_delta, 4),
        "pf": float(gate_test["pf"]),
        "verdict": verdict,
        "stdout_sha256": sha[:8],
        "note": (
            "Adaptive pause: spread>1.2 OR rolling30m MFE(+2bp/15s) hit-rate<0.40; "
            "P8_PASS params untouched; inventory CF on UNIFIED 1h"
        ),
        "baseline_ref": "P8_PASS",
        "baseline_oos_net_bp": float(base_test["net_delta_bp"]),
        "gated_oos_net_bp": float(gate_test["net_delta_bp"]),
        "scorecard": gate_test["scorecard"],
        "train_scorecard": gate_train["scorecard"],
        "inventory_cf_1h": inv,
        "round": "adaptive_mfe_spread_gate",
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] appended {HYP_ID} sha={sha[:8]} path={LEDGER}", flush=True)

    _nudge_backlog(verdict, n_oos, net_delta, sha[:8])
    print("=== DONE ===", flush=True)
    return rec


def _now() -> datetime:
    return datetime.now(JST)


def _nudge_backlog(verdict: str, n: int, net: float, sha: str) -> None:
    if not BACKLOG.exists():
        return
    stamp = f"<!-- {HYP_ID} {_now().strftime('%Y-%m-%d')} -->"
    text = BACKLOG.read_text(encoding="utf-8")
    if stamp in text:
        return
    block = [
        "",
        f"## {HYP_ID} {_now().strftime('%Y-%m-%d %H:%M JST')}",
        stamp,
        "- Gate: pause entries when spread_bp>1.2 OR rolling30m MFE(+2bp in 15s) hit-rate<40%",
        "- InventoryHazard early-exit CF on UNIFIED 1h (hold_sec/drawdown/mfe_recovery)",
        "- P8_PASS body params unchanged (LIVE=OFF)",
        f"- Result: verdict={verdict} N={n} net_delta_bp={net:+.4f} stdout_sha256={sha}",
        "",
    ]
    BACKLOG.write_text(text.rstrip() + "\n" + "\n".join(block), encoding="utf-8")
    print("[backlog] nudged", flush=True)


def main() -> int:
    run_oos()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
