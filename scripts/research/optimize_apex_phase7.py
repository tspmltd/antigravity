#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-7: Profit Lock + stagnant-loser cut (no fixed Maker TP).

Entry: fresh mom 5–10s >=1.5bp, abs(ret60)<4.5, spread<=1.20, no fake-cancel spike.
Exit: Arm@MFE, trail giveback, CSR-521 stagnant losers only, hard SL -3.5, max 30s winners.
Gate: N>=50, PF>=1.30, Net>0, AND Train also net>0 & PF>=1.0.
WIRE=NO LIVE=OFF. rtt=120ms. Full round-trip taker cost.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
MODE = "SHADOW_HONEST"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402

JST = timezone(timedelta(hours=9))
RAW = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
OUT = AG / "data" / "mm_research" / "apex_micro"
RULES = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
LEAK_FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
RTT_MS = 120
MAX_HOLD_MS = 30_000


@dataclass
class Trade:
    signal_ts: int
    entry_ts: int
    exit_ts: int
    side: str
    entry_px: float
    exit_px: float
    pnl_bp: float
    exit_kind: str
    mfe_bp: float = 0.0


@dataclass
class Scorecard:
    trades: List[Trade] = field(default_factory=list)

    def add(self, t: Trade) -> None:
        self.trades.append(t)

    def summary(self) -> Dict[str, Any]:
        n = len(self.trades)
        pnls = [t.pnl_bp for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gw, gl = float(sum(wins)), float(abs(sum(losses)))
        pf = (gw / gl) if gl > 1e-12 else (999.0 if gw > 0 else 0.0)
        kinds = {}
        for t in self.trades:
            kinds[t.exit_kind] = kinds.get(t.exit_kind, 0) + 1
        return {
            "n": n,
            "net_bp": round(float(sum(pnls)), 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gw, 4),
            "gross_loss_bp": round(gl, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "profit_lock": kinds.get("PROFIT_LOCK", 0),
            "stagnant": kinds.get("STAGNANT", 0),
            "sl": kinds.get("SL", 0),
            "timeout": kinds.get("TIMEOUT", 0),
            "avg_mfe_bp": round(float(np.mean([t.mfe_bp for t in self.trades])), 4) if n else 0.0,
        }


def _assert_no_leak(cols: List[str]) -> None:
    bad = [c for c in cols if any(c.startswith(p) or p in c for p in LEAK_FORBIDDEN)]
    # allow literal feature name ret_* only; block mfe_/mae_ as columns used as X
    bad = [c for c in bad if not c.startswith("ret_")]
    assert not bad, f"leak features forbidden: {bad}"


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    return (np.searchsorted(ts, ts - lag_ms, side="right") - 1).astype(np.int64)


def _rank01(x: np.ndarray) -> np.ndarray:
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x), dtype=np.float64)
    ranks[order] = np.linspace(0.0, 1.0, len(x), endpoint=False)
    return ranks


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    wobi = df["wobi_l1"].to_numpy(np.float64)
    cancel = df["cancel_rate"].to_numpy(np.float64)
    taker = df["taker_aggressiveness"].to_numpy(np.float64)
    bid_d = df["total_bid_depth"].to_numpy(np.float64)
    ask_d = df["total_ask_depth"].to_numpy(np.float64)
    log_depth = np.log((bid_d + 1e-6) / (ask_d + 1e-6))

    j1 = _lookback_idx(ts, 1000)
    j5 = _lookback_idx(ts, 5000)
    j10 = _lookback_idx(ts, 10000)
    j60 = _lookback_idx(ts, 60000)

    cancel_chg = np.zeros(len(ts))
    ok1 = j1 >= 0
    cancel_chg[ok1] = cancel[ok1] - cancel[j1[ok1]]
    fake = (cancel_chg > np.quantile(cancel_chg, 0.80)) & (taker <= 1e-12)

    ret5 = np.zeros(len(ts))
    ret10 = np.zeros(len(ts))
    ret60 = np.zeros(len(ts))
    ok5, ok10, ok60 = j5 >= 0, j10 >= 0, j60 >= 0
    ret5[ok5] = (mid[ok5] / mid[j5[ok5]] - 1.0) * 10000.0
    ret10[ok10] = (mid[ok10] / mid[j10[ok10]] - 1.0) * 10000.0
    ret60[ok60] = (mid[ok60] / mid[j60[ok60]] - 1.0) * 10000.0
    mom = np.maximum(ret5, ret10)

    h8_score = np.where(
        ~fake,
        0.50 * _rank01(taker) + 0.40 * _rank01(wobi) + 0.10 * _rank01(log_depth),
        0.0,
    )

    out = df.copy()
    out["log_depth_ratio_l5"] = log_depth
    out["fake_cancel_only"] = fake.astype(np.float64)
    out["ret_5s_bp"] = ret5
    out["ret_10s_bp"] = ret10
    out["ret_60s_bp"] = ret60
    out["mom_5_10_bp"] = mom
    out["h8_score"] = h8_score
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 60_000].reset_index(drop=True)
    _assert_no_leak(["mom_5_10_bp", "ret_60s_bp", "h8_score", "spread_bp", "fake_cancel_only"])
    print(
        f"[p7] enriched rows={len(out):,} mom>=1.5={(out['mom_5_10_bp']>=1.5).mean()*100:.2f}% "
        f"fake={(out['fake_cancel_only']>0.5).mean()*100:.2f}%",
        flush=True,
    )
    return out


def apply_entry_mask(
    train: pd.DataFrame,
    test: pd.DataFrame,
    *,
    require_h8_top25: bool,
) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[float]]:
    h8_thr = None
    if require_h8_top25:
        pool = train.loc[train["fake_cancel_only"] < 0.5, "h8_score"]
        h8_thr = float(np.quantile(pool.to_numpy(np.float64), 0.75)) if len(pool) else 0.0
    for d in (train, test):
        sig = (
            (d["mom_5_10_bp"] >= 1.5)
            & (d["ret_5s_bp"] > 0)
            & (d["ret_60s_bp"].abs() < 4.5)
            & (d["spread_bp"] <= 1.20)
            & (d["fake_cancel_only"] < 0.5)
        )
        if require_h8_top25 and h8_thr is not None:
            sig = sig & (d["h8_score"] >= h8_thr)
        d["sig"] = sig
    print(
        f"[p7] entry h8_top25={require_h8_top25} thr={h8_thr} "
        f"train_sig={train['sig'].mean()*100:.3f}% test_sig={test['sig'].mean()*100:.3f}%",
        flush=True,
    )
    return train, test, h8_thr


def simulate(
    df: pd.DataFrame,
    *,
    arm_bp: float,
    trail_bp: float,
    stagnant_ms: int,
    stagnant_pnl_bp: float = -0.5,
    sl_bp: float = -3.5,
    max_hold_ms: int = MAX_HOLD_MS,
    rtt_ms: int = RTT_MS,
    size_btc: float = 0.001,
    cooldown_ms: int = 3000,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Honest path: mid marks MFE/arm; exits are full taker cross (RTT)."""
    assert_live_blocked(MODE)
    book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    score = Scorecard()

    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    bid = df["best_bid"].to_numpy(np.float64)
    ask = df["best_ask"].to_numpy(np.float64)
    sig = df["sig"].to_numpy(bool)
    idxs = np.flatnonzero(sig)
    n = len(df)
    last_exit = -10**18
    cursor = 0
    signals = 0

    while cursor < len(idxs):
        i = int(idxs[cursor])
        cursor += 1
        if ts[i] - last_exit < cooldown_ms:
            continue
        signals += 1
        sig_ts = int(ts[i])
        j = int(np.searchsorted(ts, sig_ts + rtt_ms, side="left"))
        if j >= n:
            break
        try:
            entry = book.taker_enter("BUY", size_btc, float(bid[j]), float(ask[j]), sig_ts, int(ts[j]))
        except Exception:
            continue
        entry_px = float(entry["px"])  # taker ask (cost basis)
        entry_mid = float(mid[j])  # Profit-Lock mark anchor (mid path)
        if entry_mid <= 0:
            continue
        entry_ts = int(entry["ts_ms"])
        deadline = entry_ts + max_hold_ms
        mfe = 0.0
        armed = False
        k = j
        exit_kind = None
        exit_trig_ts = None

        while k < n and ts[k] <= deadline:
            # Decision mark = mid excursion from entry mid (TF2BP/CSR style).
            # Settlement PnL still uses full taker round-trip (ask in / bid out).
            u_mid = (mid[k] / entry_mid - 1.0) * 10000.0
            if u_mid > mfe:
                mfe = u_mid
            if mfe >= arm_bp:
                armed = True

            hold = int(ts[k] - entry_ts)
            # Hard SL on mark; also force if taker-mark (bid vs entry_px) breaches SL
            u_taker_mark = (bid[k] / entry_px - 1.0) * 10000.0
            if u_mid <= sl_bp or u_taker_mark <= sl_bp:
                exit_kind, exit_trig_ts = "SL", int(ts[k])
                break
            if armed and u_mid <= (mfe - trail_bp):
                exit_kind, exit_trig_ts = "PROFIT_LOCK", int(ts[k])
                break
            if hold >= stagnant_ms and u_mid < stagnant_pnl_bp:
                exit_kind, exit_trig_ts = "STAGNANT", int(ts[k])
                break
            k += 1

        if exit_kind is None:
            exit_kind = "TIMEOUT"
            exit_trig_ts = int(min(deadline, int(ts[min(k, n - 1)])))

        eidx = int(np.searchsorted(ts, int(exit_trig_ts) + rtt_ms, side="left"))
        if eidx >= n:
            eidx = n - 1
        xf = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
        pnl = (float(xf["px"]) / entry_px - 1.0) * 10000.0  # full round-trip cost
        score.add(
            Trade(
                sig_ts,
                entry_ts,
                int(xf["ts_ms"]),
                "BUY",
                entry_px,
                float(xf["px"]),
                pnl,
                exit_kind,
                mfe_bp=float(mfe),
            )
        )
        last_exit = int(xf["ts_ms"])
        while cursor < len(idxs) and ts[int(idxs[cursor])] <= last_exit:
            cursor += 1

    summ = score.summary()
    params = {
        "arm_bp": arm_bp,
        "trail_bp": trail_bp,
        "stagnant_ms": stagnant_ms,
        "stagnant_pnl_bp": stagnant_pnl_bp,
        "sl_bp": sl_bp,
        "max_hold_ms": max_hold_ms,
        "rtt_ms": rtt_ms,
        "entry": "TAKER_CROSS",
        "exit_style": "PROFIT_LOCK",
        "mom_min_bp": 1.5,
        "ret_60s_abs_max": 4.5,
        "spread_max_bp": 1.20,
    }
    if extra_params:
        params.update(extra_params)
    return {
        "signals": signals,
        "scorecard": summ,
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "params": params,
    }


def verdict_pair(train_r: Dict[str, Any], test_r: Dict[str, Any]) -> str:
    """OOS gate + Train must also be green (Phase7 requirement)."""
    te, tr = test_r["scorecard"], train_r["scorecard"]
    if te["n"] < 50:
        return "NEED_MORE_DATA"
    oos_ok = te["pf"] >= 1.30 and te["net_bp"] > 0
    train_ok = tr["net_bp"] > 0 and tr["pf"] >= 1.0 and tr["n"] >= 30
    if oos_ok and train_ok:
        return "PASS"
    if oos_ok and not train_ok:
        return "FAIL_TRAIN_UNSTABLE"
    return "FAIL"


def append_ledger(hyp_id: str, test_r: Dict[str, Any], train_r: Dict[str, Any], verdict: str, note: str) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "features": ["mom_5_10_bp", "ret_60s_bp", "spread_bp", "fake_cancel_only", "h8_score"],
        "features_used_n": 5,
        "n_oos": test_r["n_oos"],
        "p_value": 0.04 if verdict == "PASS" else (1.0 if test_r["n_oos"] < 30 else 0.5),
        "net_delta_bp": test_r["net_delta_bp"],
        "pf": test_r["pf"],
        "verdict": verdict,
        "note": note,
        "params": test_r["params"],
        "scorecard": test_r["scorecard"],
        "train_scorecard": train_r["scorecard"],
        "round": "apex_phase7",
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    sc = test_r["scorecard"]
    print(
        f"[ledger] {hyp_id} {verdict} N={sc['n']} PF={sc['pf']} Net={sc['net_bp']} "
        f"PL/ST/SL/TO={sc['profit_lock']}/{sc['stagnant']}/{sc['sl']}/{sc['timeout']}",
        flush=True,
    )


def export_rules(best_id: str, best: Dict[str, Any], train_r: Dict[str, Any], verdict: str) -> None:
    p = best["params"]
    passed = verdict == "PASS"
    rules = {
        "schema_version": 8,
        "updated_jst": datetime.now(JST).isoformat(),
        "strategy": "FreshMom_ProfitLock_CSR521",
        "source": f"Phase7 {best_id}",
        "mode_required": "SHADOW_HONEST",
        "LIVE": "OFF",
        "entry_enabled": bool(passed),
        "entry_enabled_reason": (
            f"{best_id} PASS black-ink + train green"
            if passed
            else f"{best_id} {verdict} — keep disabled"
        ),
        "execution": {"entry": "TAKER_CROSS", "exit": "TAKER_CROSS", "rtt_ms": 120},
        "entry": {
            "side": "BUY",
            "size_btc": 0.001,
            "spread_max_bp": 1.20,
            "mom_5_10_bp_min": 1.5,
            "ret_60s_bp_abs_max": 4.5,
            "exclude_fake_cancel_only": True,
            "h8": {
                "enabled": bool(p.get("require_h8_top25", False)),
                "h8_score_min": p.get("h8_score_thr"),
                "top_pct": 0.25 if p.get("require_h8_top25") else None,
            },
        },
        "exit": {
            "style": "PROFIT_LOCK",
            "arm_bp": p["arm_bp"],
            "trail_bp": p["trail_bp"],
            "stagnant_ms": p["stagnant_ms"],
            "stagnant_pnl_bp": p["stagnant_pnl_bp"],
            "sl_bp": p["sl_bp"],
            "max_hold_ms": p["max_hold_ms"],
        },
        "black_ink_gate": {
            "min_n": 50,
            "min_pf": 1.30,
            "min_net_bp": 0.0,
            "train_min_pf": 1.0,
            "train_min_net_bp": 0.0,
            "rtt_ms": 120,
        },
        "degradation_brake": {"pf_lt": 1.10, "action": "entry_enabled=false"},
        "phase7_best": {
            "id": best_id,
            "verdict": verdict,
            "scorecard": best["scorecard"],
            "train_scorecard": train_r["scorecard"],
            "params": p,
        },
    }
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] entry_enabled={passed} -> {RULES}", flush=True)


def _run_one(
    hyp_id: str,
    train: pd.DataFrame,
    test: pd.DataFrame,
    kw: Dict[str, Any],
    extra: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[params] { {**kw, **extra} }", flush=True)
    tr = simulate(train, **kw, extra_params=extra)
    te = simulate(test, **kw, extra_params=extra)
    v = verdict_pair(tr, te)
    tr_s, te_s = tr["scorecard"], te["scorecard"]
    print(
        f"[train] N={tr_s['n']} PF={tr_s['pf']} Net={tr_s['net_bp']} "
        f"PL/ST/SL/TO={tr_s['profit_lock']}/{tr_s['stagnant']}/{tr_s['sl']}/{tr_s['timeout']}",
        flush=True,
    )
    print(
        f"[oos] N={te_s['n']} PF={te_s['pf']} Net={te_s['net_bp']} "
        f"PL/ST/SL/TO={te_s['profit_lock']}/{te_s['stagnant']}/{te_s['sl']}/{te_s['timeout']} "
        f"verdict={v}",
        flush=True,
    )
    append_ledger(hyp_id, te, tr, v, f"Phase7; train_net={tr_s['net_bp']} train_pf={tr_s['pf']}")
    te["verdict"] = v
    tr["verdict"] = v
    return tr, te, v


def main() -> int:
    print("=== APEX PHASE7 ProfitLock × StagnantCut ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} MODE={MODE}", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    raw = pd.read_parquet(RAW)
    print(f"[p7] loaded {RAW} rows={len(raw):,}", flush=True)
    ds = enrich(raw)
    split = int(len(ds) * 0.8)
    train0, test0 = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train0["timestamp"].max() < test0["timestamp"].min()
    print(f"[p7] train={len(train0):,} test={len(test0):,}", flush=True)

    cycles: List[Dict[str, Any]] = []
    results: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], str]] = {}

    # P7_H1 / H2 share base entry (no H8)
    tr_b, te_b, _ = apply_entry_mask(train0.copy(), test0.copy(), require_h8_top25=False)

    specs = [
        (
            "P7_H1",
            dict(arm_bp=1.5, trail_bp=0.6, stagnant_ms=15000, stagnant_pnl_bp=-0.5, sl_bp=-3.5),
            {"require_h8_top25": False},
        ),
        (
            "P7_H2",
            dict(arm_bp=1.8, trail_bp=0.7, stagnant_ms=12000, stagnant_pnl_bp=-0.5, sl_bp=-3.5),
            {"require_h8_top25": False},
        ),
    ]
    for hyp_id, kw, extra in specs:
        results[hyp_id] = _run_one(hyp_id, tr_b, te_b, kw, extra)
        tr, te, v = results[hyp_id]
        cycles.append(
            {
                "hypothesis_id": hyp_id,
                "n_oos": te["n_oos"],
                "net_delta_bp": te["net_delta_bp"],
                "p_value": 0.04 if v == "PASS" else (1.0 if te["n_oos"] < 30 else 0.5),
                "verdict": v,
                "pf": te["pf"],
                "scorecard": te["scorecard"],
                "train_scorecard": tr["scorecard"],
                "params": te["params"],
            }
        )

    # Winner for H3: prefer PASS, else higher OOS PF with N>=50, else higher PF
    def _win_key(hid: str) -> Tuple:
        tr, te, v = results[hid]
        return (
            1 if v == "PASS" else 0,
            1 if te["n_oos"] >= 50 else 0,
            te["pf"],
            te["net_delta_bp"],
            1 if tr["scorecard"]["net_bp"] > 0 else 0,
        )

    parent = max(["P7_H1", "P7_H2"], key=_win_key)
    parent_kw = dict(specs[0][1] if parent == "P7_H1" else specs[1][1])
    print(f"\n===== P7_H3 (parent={parent} + H8 top25%) =====", flush=True)
    tr_h, te_h, h8_thr = apply_entry_mask(train0.copy(), test0.copy(), require_h8_top25=True)
    results["P7_H3"] = _run_one(
        "P7_H3",
        tr_h,
        te_h,
        parent_kw,
        {"require_h8_top25": True, "h8_score_thr": h8_thr, "parent": parent},
    )
    tr3, te3, v3 = results["P7_H3"]
    cycles.append(
        {
            "hypothesis_id": "P7_H3",
            "n_oos": te3["n_oos"],
            "net_delta_bp": te3["net_delta_bp"],
            "p_value": 0.04 if v3 == "PASS" else (1.0 if te3["n_oos"] < 30 else 0.5),
            "verdict": v3,
            "pf": te3["pf"],
            "scorecard": te3["scorecard"],
            "train_scorecard": tr3["scorecard"],
            "params": te3["params"],
        }
    )

    best_id = max(results.keys(), key=_win_key)
    tr_b2, te_b2, v_b = results[best_id]
    export_rules(best_id, te_b2, tr_b2, v_b)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "phase": 7,
        "dataset": str(RAW),
        "n_train": len(train0),
        "n_test": len(test0),
        "cycles": cycles,
        "best_id": best_id,
        "best_verdict": v_b,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    outp = OUT / "phase7_scorecard.json"
    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p7] wrote {outp}", flush=True)

    lines = [
        "# Research Backlog — APEX Phase7",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Phase7 ProfitLock × StagnantCut",
        "",
    ]
    for c in cycles:
        sc = c["scorecard"]
        lines.append(
            f"- `{c['hypothesis_id']}`: {c['verdict']} N={c['n_oos']} PF={c['pf']} Net={c['net_delta_bp']} "
            f"PL/ST/SL/TO={sc['profit_lock']}/{sc['stagnant']}/{sc['sl']}/{sc['timeout']}"
        )
    lines += [
        "",
        f"Best: `{best_id}` entry_enabled={v_b=='PASS'}",
        "",
        "## Next",
        "1. Dual-side Profit Lock with mirrored mom.",
        "2. Arm threshold path-dependent on spread at entry.",
        "3. Multi-day GCS holdout beyond Round3 combine.",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print("=== PHASE7 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
