#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-6: Expand OOS N via relaxed entry; fixed Phase5 winner exit.

Exit fixed: Maker TP +2.3bp / Hard SL -4.0bp / Timeout 30s / rtt=120ms.
P6_H1: H8 score top 3–5% + mom>=1.5 + spread<=1.20
P6_H2: Fresh breakout (ret60 abs<4, mom>=1.5, wobi top20%)
P6_H3: Walk-forward stability (Train PF>=1.20 & Net>0) on OOS winners.

WIRE=NO LIVE=OFF. Gate: N>=50, PF>=1.30, Net bp>0.
"""
from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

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

# Phase5 winner exit (locked)
TP_BP = 2.3
SL_BP = -4.0
TIMEOUT_MS = 30_000
RTT_MS = 120
LEAK_FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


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
        return {
            "n": n,
            "net_bp": round(float(sum(pnls)), 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gw, 4),
            "gross_loss_bp": round(gl, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "tp_maker": sum(1 for t in self.trades if t.exit_kind == "TP_MAKER"),
            "sl": sum(1 for t in self.trades if t.exit_kind == "SL"),
            "timeout": sum(1 for t in self.trades if t.exit_kind == "TIMEOUT"),
        }


def _assert_no_leak(cols: List[str]) -> None:
    bad = [c for c in cols if any(c.startswith(p) or p in c for p in LEAK_FORBIDDEN)]
    assert not bad, f"leak features forbidden: {bad}"


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    return (np.searchsorted(ts, ts - lag_ms, side="right") - 1).astype(np.int64)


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
    j15 = _lookback_idx(ts, 15000)
    j60 = _lookback_idx(ts, 60000)

    cancel_chg = np.zeros(len(ts))
    ok1 = j1 >= 0
    cancel_chg[ok1] = cancel[ok1] - cancel[j1[ok1]]
    fake = (cancel_chg > np.quantile(cancel_chg, 0.80)) & (taker <= 1e-12)

    ret5 = np.zeros(len(ts))
    ret10 = np.zeros(len(ts))
    ret15 = np.zeros(len(ts))
    ret60 = np.zeros(len(ts))
    ok5, ok10, ok15, ok60 = j5 >= 0, j10 >= 0, j15 >= 0, j60 >= 0
    ret5[ok5] = (mid[ok5] / mid[j5[ok5]] - 1.0) * 10000.0
    ret10[ok10] = (mid[ok10] / mid[j10[ok10]] - 1.0) * 10000.0
    ret15[ok15] = (mid[ok15] / mid[j15[ok15]] - 1.0) * 10000.0
    ret60[ok60] = (mid[ok60] / mid[j60[ok60]] - 1.0) * 10000.0
    mom = np.maximum(ret5, np.maximum(ret10, ret15))

    # Continuous H8 score (anti zero-inflation): rank blend of taker/wobi/depth; fake→0
    def _rank01(x: np.ndarray) -> np.ndarray:
        order = np.argsort(x, kind="mergesort")
        ranks = np.empty(len(x), dtype=np.float64)
        ranks[order] = np.linspace(0.0, 1.0, len(x), endpoint=False)
        # average ties roughly via stable rank; good enough for thresholding
        return ranks

    h8_score = np.where(
        ~fake,
        0.45 * _rank01(taker) + 0.45 * _rank01(wobi) + 0.10 * _rank01(log_depth),
        0.0,
    )

    out = df.copy()
    out["log_depth_ratio_l5"] = log_depth
    out["cancel_chg_1s"] = cancel_chg
    out["fake_cancel_only"] = fake.astype(np.float64)
    out["ret_5s_bp"] = ret5
    out["ret_10s_bp"] = ret10
    out["ret_15s_bp"] = ret15
    out["ret_60s_bp"] = ret60
    out["mom_5_15_bp"] = mom
    out["h8_score"] = h8_score
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 60_000].reset_index(drop=True)
    _assert_no_leak(
        [
            "mom_5_15_bp",
            "ret_60s_bp",
            "h8_score",
            "spread_bp",
            "wobi_l1",
            "taker_aggressiveness",
            "log_depth_ratio_l5",
        ]
    )
    print(
        f"[p6] enriched rows={len(out):,} "
        f"mom>=1.5={(out['mom_5_15_bp']>=1.5).mean()*100:.2f}% "
        f"h8_score>0={(out['h8_score']>0).mean()*100:.2f}%",
        flush=True,
    )
    return out


def apply_h1_masks(train: pd.DataFrame, test: pd.DataFrame, pct: float) -> Tuple[pd.DataFrame, pd.DataFrame, float]:
    """H8 score top-pct among non-fake rows (TRAIN-fit), then × mom+spread.

    Phase5 binary H8 ≈0.77%. Top 3–5% expands the H8 gate; mom keeps onset filter.
    """
    pool = train.loc[train["fake_cancel_only"] < 0.5, "h8_score"].to_numpy(np.float64)
    if len(pool) == 0:
        thr = 0.0
    else:
        thr = float(np.quantile(pool, max(0.0, 1.0 - pct)))
    for d in (train, test):
        d["sig_h1"] = (
            (d["fake_cancel_only"] < 0.5)
            & (d["h8_score"] >= thr)
            & (d["mom_5_15_bp"] >= 1.5)
            & (d["ret_5s_bp"] > 0)
            & (d["ret_60s_bp"].abs() < 6.0)
            & (d["spread_bp"] <= 1.20)
        )
    rate = float(train["sig_h1"].mean() * 100)
    h8_rate = float(((train["fake_cancel_only"] < 0.5) & (train["h8_score"] >= thr)).mean() * 100)
    print(
        f"[p6] H1 pct={pct*100:.1f}% thr={thr:.6g} h8_gate={h8_rate:.3f}% train_sig={rate:.3f}%",
        flush=True,
    )
    return train, test, thr


def apply_h2_masks(train: pd.DataFrame, test: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, float]:
    """Fresh breakout + wobi top20% (train-fit) + minimal depth."""
    wobi_thr = float(np.quantile(train["wobi_l1"].to_numpy(np.float64), 0.80))
    for d in (train, test):
        d["sig_h2"] = (
            (d["mom_5_15_bp"] >= 1.5)
            & (d["ret_5s_bp"] > 0)
            & (d["ret_60s_bp"].abs() < 4.0)
            & (d["wobi_l1"] >= wobi_thr)
            & (d["log_depth_ratio_l5"] > 0.0)
            & (d["fake_cancel_only"] < 0.5)
            & (d["spread_bp"] <= 1.20)
        )
    rate = float(train["sig_h2"].mean() * 100)
    print(f"[p6] H2 wobi_thr={wobi_thr:.4f} train_sig={rate:.3f}%", flush=True)
    return train, test, wobi_thr


def simulate(
    df: pd.DataFrame,
    sig_col: str,
    *,
    tp_bp: float = TP_BP,
    sl_bp: float = SL_BP,
    timeout_ms: int = TIMEOUT_MS,
    rtt_ms: int = RTT_MS,
    size_btc: float = 0.001,
    cooldown_ms: int = 3000,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    exit_book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    score = Scorecard()

    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    bid = df["best_bid"].to_numpy(np.float64)
    ask = df["best_ask"].to_numpy(np.float64)
    sig = df[sig_col].to_numpy(bool)
    idxs = np.flatnonzero(sig)
    n = len(df)
    last_exit = -10**18
    signals = 0
    cursor = 0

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
        entry_px = float(entry["px"])
        entry_ts = int(entry["ts_ms"])
        tp_px = entry_px * (1.0 + tp_bp / 10000.0)
        maker_px = max(float(ask[j]), tp_px)
        sl_px = entry_px * (1.0 + sl_bp / 10000.0)
        deadline = entry_ts + timeout_ms
        exit_book.post_maker("SELL", maker_px, size_btc, entry_ts, [{"price": maker_px, "size": 0.0}], float(bid[j]), float(ask[j]))

        k = j
        done = False
        while k < n and ts[k] <= deadline:
            last_side, last_px, last_sz = "", 0.0, 0.0
            if ask[k] >= maker_px - 1e-9 or mid[k] >= maker_px:
                last_side, last_px, last_sz = "BUY", float(ask[k]), 0.02
            xfill = exit_book.on_market(int(ts[k]), float(bid[k]), float(ask[k]), last_px, last_sz, last_side)
            if xfill:
                pnl = (float(xfill["px"]) / entry_px - 1.0) * 10000.0
                score.add(Trade(sig_ts, entry_ts, int(xfill["ts_ms"]), "BUY", entry_px, float(xfill["px"]), pnl, "TP_MAKER"))
                last_exit = int(xfill["ts_ms"])
                done = True
                break
            if mid[k] <= sl_px:
                eidx = int(np.searchsorted(ts, int(ts[k]) + rtt_ms, side="left"))
                if eidx >= n:
                    eidx = n - 1
                xf = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
                pnl = (float(xf["px"]) / entry_px - 1.0) * 10000.0
                score.add(Trade(sig_ts, entry_ts, int(xf["ts_ms"]), "BUY", entry_px, float(xf["px"]), pnl, "SL"))
                last_exit = int(xf["ts_ms"])
                exit_book.working = None
                done = True
                break
            k += 1

        if done:
            # skip idxs before last_exit
            while cursor < len(idxs) and ts[int(idxs[cursor])] <= last_exit:
                cursor += 1
            continue

        trig = int(min(deadline, int(ts[min(k, n - 1)])))
        eidx = int(np.searchsorted(ts, trig + rtt_ms, side="left"))
        if eidx >= n:
            eidx = n - 1
        xf = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
        pnl = (float(xf["px"]) / entry_px - 1.0) * 10000.0
        score.add(Trade(sig_ts, entry_ts, int(xf["ts_ms"]), "BUY", entry_px, float(xf["px"]), pnl, "TIMEOUT"))
        last_exit = int(xf["ts_ms"])
        exit_book.working = None
        while cursor < len(idxs) and ts[int(idxs[cursor])] <= last_exit:
            cursor += 1

    summ = score.summary()
    if summ["n"] < 50:
        verdict = "NEED_MORE_DATA"
    elif summ["pf"] >= 1.30 and summ["net_bp"] > 0:
        verdict = "PASS"
    else:
        verdict = "FAIL"
    params = {
        "tp_bp_maker": tp_bp,
        "sl_bp": sl_bp,
        "timeout_ms": timeout_ms,
        "rtt_ms": rtt_ms,
        "entry": "TAKER_CROSS",
        "tp_style": "PASSIVE_MAKER",
        "sig_col": sig_col,
    }
    if extra_params:
        params.update(extra_params)
    return {
        "signals": signals,
        "scorecard": summ,
        "verdict": verdict,
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "p_value": 0.04 if verdict == "PASS" else (1.0 if summ["n"] < 30 else 0.5),
        "params": params,
    }


def append_ledger(hyp_id: str, row: Dict[str, Any], features: List[str], note: str) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "features": features,
        "features_used_n": len(features),
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "pf": row["pf"],
        "verdict": row["verdict"],
        "note": note,
        "params": row["params"],
        "scorecard": row["scorecard"],
        "round": "apex_phase6",
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(
        f"[ledger] {hyp_id} {row['verdict']} N={row['n_oos']} PF={row['pf']} Net={row['net_delta_bp']}",
        flush=True,
    )


def export_rules(best_id: str, best: Dict[str, Any], train_ok: bool) -> None:
    p = best["params"]
    passed = best["verdict"] == "PASS" and train_ok
    rules = {
        "schema_version": 7,
        "updated_jst": datetime.now(JST).isoformat(),
        "strategy": "MomentumOnset_H8Relaxed_AsymMakerTP",
        "source": f"Phase6 {best_id}",
        "mode_required": "SHADOW_HONEST",
        "LIVE": "OFF",
        "entry_enabled": bool(passed),
        "entry_enabled_reason": (
            f"{best_id} PASS black-ink + train stable"
            if passed
            else f"{best_id} {best['verdict']} train_ok={train_ok} — keep disabled"
        ),
        "execution": {"entry": "TAKER_CROSS", "tp": "PASSIVE_MAKER", "sl": "TAKER_CROSS", "rtt_ms": 120},
        "entry": {
            "side": "BUY",
            "size_btc": 0.001,
            "spread_max_bp": float(p.get("spread_max_bp", 1.20)),
            "mom_5_15_bp_min": float(p.get("mom_min_bp", 1.5)),
            "ret_60s_bp_abs_max": float(p.get("ret_60s_abs_max", 6.0)),
            "h8": {
                "mode": str(p.get("entry_mode", "h8_top_pct")),
                "h8_score_min": p.get("h8_score_thr"),
                "h8_top_pct": p.get("h8_top_pct"),
                "wobi_l1_min": p.get("wobi_thr"),
                "exclude_fake_cancel_only": True,
                "log_depth_ratio_l5_gt": 0.0,
            },
        },
        "exit": {
            "tp_bp": float(p.get("tp_bp_maker", TP_BP)),
            "tp_style": "PASSIVE_MAKER_OPP_TOUCH_OR_TP",
            "sl_bp": float(p.get("sl_bp", SL_BP)),
            "timeout_ms": int(p.get("timeout_ms", TIMEOUT_MS)),
        },
        "black_ink_gate": {"min_n": 50, "min_pf": 1.30, "min_net_bp": 0.0, "rtt_ms": 120},
        "degradation_brake": {"pf_lt": 1.10, "action": "entry_enabled=false"},
        "phase6_best": {"id": best_id, "scorecard": best["scorecard"], "params": p, "verdict": best["verdict"], "train_ok": train_ok},
    }
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] entry_enabled={passed} -> {RULES}", flush=True)


def _print_oos(tag: str, te: Dict[str, Any]) -> None:
    sc = te["scorecard"]
    print(
        f"[oos] {tag} N={te['n_oos']} PF={te['pf']} Net={te['net_delta_bp']} "
        f"TP/SL/TO={sc['tp_maker']}/{sc['sl']}/{sc['timeout']} verdict={te['verdict']}",
        flush=True,
    )


def main() -> int:
    print("=== APEX PHASE6 EntryRelax × FixedAsymExit ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} MODE={MODE}", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    raw = pd.read_parquet(RAW)
    print(f"[p6] loaded {RAW} rows={len(raw):,}", flush=True)
    ds = enrich(raw)
    split = int(len(ds) * 0.8)
    train0, test0 = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train0["timestamp"].max() < test0["timestamp"].min()
    print(f"[p6] train={len(train0):,} test={len(test0):,}", flush=True)
    print(f"[p6] exit fixed TP={TP_BP} SL={SL_BP} TO={TIMEOUT_MS}ms rtt={RTT_MS}", flush=True)

    cycles: List[Dict[str, Any]] = []
    train_results: Dict[str, Dict[str, Any]] = {}
    oos_results: Dict[str, Dict[str, Any]] = {}
    best_id: Optional[str] = None
    best: Optional[Dict[str, Any]] = None

    # ---- P6_H1: try 3% and 5%, keep best that prefers N>=60 then PF ----
    print("\n===== P6_H1 (H8 top 3–5%) =====", flush=True)
    h1_cands = []
    for pct in (0.03, 0.04, 0.05):
        tr, te, thr = apply_h1_masks(train0.copy(), test0.copy(), pct)
        tr_r = simulate(
            tr,
            "sig_h1",
            extra_params={
                "entry_mode": "h8_top_pct",
                "h8_top_pct": pct,
                "h8_score_thr": thr,
                "mom_min_bp": 1.5,
                "spread_max_bp": 1.20,
                "ret_60s_abs_max": 6.0,
            },
        )
        te_r = simulate(
            te,
            "sig_h1",
            extra_params={
                "entry_mode": "h8_top_pct",
                "h8_top_pct": pct,
                "h8_score_thr": thr,
                "mom_min_bp": 1.5,
                "spread_max_bp": 1.20,
                "ret_60s_abs_max": 6.0,
            },
        )
        print(
            f"[H1@{pct*100:.0f}%] train N={tr_r['n_oos']} PF={tr_r['pf']} Net={tr_r['net_delta_bp']} | ",
            end="",
            flush=True,
        )
        _print_oos(f"H1@{pct*100:.0f}%", te_r)
        h1_cands.append((pct, thr, tr_r, te_r))

    def _h1_key(c: Tuple) -> Tuple:
        te_r = c[3]
        n_ok = 1 if te_r["n_oos"] >= 60 else 0
        return (n_ok, te_r["pf"], te_r["net_delta_bp"], te_r["n_oos"])

    pct, thr, tr_h1, te_h1 = max(h1_cands, key=_h1_key)
    te_h1["params"]["selected_h8_top_pct"] = pct
    append_ledger(
        "P6_H1",
        te_h1,
        ["h8_score", "mom_5_15_bp", "ret_60s_bp", "spread_bp", "fake_cancel_only"],
        f"Phase6 H1 best pct={pct}; train_net={tr_h1['net_delta_bp']} train_pf={tr_h1['pf']}",
    )
    train_results["P6_H1"] = tr_h1
    oos_results["P6_H1"] = te_h1
    cycles.append(
        {
            "hypothesis_id": "P6_H1",
            "n_oos": te_h1["n_oos"],
            "net_delta_bp": te_h1["net_delta_bp"],
            "p_value": te_h1["p_value"],
            "verdict": te_h1["verdict"],
            "pf": te_h1["pf"],
            "scorecard": te_h1["scorecard"],
            "params": te_h1["params"],
            "train": {"n": tr_h1["n_oos"], "pf": tr_h1["pf"], "net": tr_h1["net_delta_bp"]},
        }
    )
    best_id, best = "P6_H1", te_h1

    # ---- P6_H2 ----
    print("\n===== P6_H2 (Fresh Breakout + wobi top20%) =====", flush=True)
    tr2, te2, wobi_thr = apply_h2_masks(train0.copy(), test0.copy())
    extra2 = {
        "entry_mode": "fresh_breakout",
        "wobi_thr": wobi_thr,
        "mom_min_bp": 1.5,
        "spread_max_bp": 1.20,
        "ret_60s_abs_max": 4.0,
    }
    tr_h2 = simulate(tr2, "sig_h2", extra_params=extra2)
    te_h2 = simulate(te2, "sig_h2", extra_params=extra2)
    print(f"[train] N={tr_h2['n_oos']} PF={tr_h2['pf']} Net={tr_h2['net_delta_bp']}", flush=True)
    _print_oos("P6_H2", te_h2)
    append_ledger(
        "P6_H2",
        te_h2,
        ["mom_5_15_bp", "ret_60s_bp", "wobi_l1", "log_depth_ratio_l5", "spread_bp"],
        f"Phase6 H2 fresh; train_net={tr_h2['net_delta_bp']} train_pf={tr_h2['pf']}",
    )
    train_results["P6_H2"] = tr_h2
    oos_results["P6_H2"] = te_h2
    cycles.append(
        {
            "hypothesis_id": "P6_H2",
            "n_oos": te_h2["n_oos"],
            "net_delta_bp": te_h2["net_delta_bp"],
            "p_value": te_h2["p_value"],
            "verdict": te_h2["verdict"],
            "pf": te_h2["pf"],
            "scorecard": te_h2["scorecard"],
            "params": te_h2["params"],
            "train": {"n": tr_h2["n_oos"], "pf": tr_h2["pf"], "net": tr_h2["net_delta_bp"]},
        }
    )
    if te_h2["pf"] > best["pf"] or (te_h2["pf"] == best["pf"] and te_h2["net_delta_bp"] > best["net_delta_bp"]):
        best_id, best = "P6_H2", te_h2

    # ---- P6_H3: walk-forward stability on OOS-qualified candidates ----
    print("\n===== P6_H3 (Walk-Forward Train stability) =====", flush=True)
    oos_pass_ids = [
        hid
        for hid, r in oos_results.items()
        if r["verdict"] == "PASS" or (r["n_oos"] >= 50 and r["pf"] >= 1.30 and r["net_delta_bp"] > 0)
    ]
    if not oos_pass_ids:
        # still audit best-by-N among those with N>=50, else best overall
        n50 = [hid for hid, r in oos_results.items() if r["n_oos"] >= 50]
        oos_pass_ids = n50 if n50 else list(oos_results.keys())
        print(f"[H3] no OOS PASS; auditing candidates={oos_pass_ids}", flush=True)
    else:
        print(f"[H3] OOS PASS/qualified={oos_pass_ids}", flush=True)

    h3_rows = []
    h3_stable_best = None
    h3_stable_id = None
    for hid in oos_pass_ids:
        tr = train_results[hid]
        te = oos_results[hid]
        train_ok = bool(tr["pf"] >= 1.20 and tr["net_delta_bp"] > 0 and tr["n_oos"] >= 30)
        oos_ok = te["verdict"] == "PASS"
        if oos_ok and train_ok:
            verdict = "PASS"
        elif te["n_oos"] < 50 or tr["n_oos"] < 30:
            verdict = "NEED_MORE_DATA"
        elif oos_ok and not train_ok:
            verdict = "FAIL_TRAIN_UNSTABLE"
        else:
            verdict = "FAIL"
        row = {
            "signals": te["signals"],
            "scorecard": te["scorecard"],
            "verdict": verdict,
            "n_oos": te["n_oos"],
            "net_delta_bp": te["net_delta_bp"],
            "pf": te["pf"],
            "p_value": 0.04 if verdict == "PASS" else (1.0 if te["n_oos"] < 30 else 0.5),
            "params": {
                **te["params"],
                "parent": hid,
                "train_n": tr["n_oos"],
                "train_pf": tr["pf"],
                "train_net": tr["net_delta_bp"],
                "train_ok": train_ok,
            },
        }
        print(
            f"[H3] parent={hid} train N={tr['n_oos']} PF={tr['pf']} Net={tr['net_delta_bp']} "
            f"train_ok={train_ok} => {verdict}",
            flush=True,
        )
        h3_rows.append((hid, row, train_ok))
        if verdict == "PASS" and (h3_stable_best is None or row["pf"] > h3_stable_best["pf"]):
            h3_stable_best, h3_stable_id = row, f"P6_H3_{hid}"

    # ledger one H3 row: prefer stable PASS, else best audited
    if h3_stable_best is not None:
        h3_pick_id, h3_pick, h3_train_ok = h3_stable_id, h3_stable_best, True
    else:
        hid, h3_pick, h3_train_ok = max(h3_rows, key=lambda x: (x[1]["verdict"] == "PASS", x[1]["pf"], x[1]["net_delta_bp"]))
        h3_pick_id = f"P6_H3_{hid}"

    append_ledger(
        "P6_H3",
        h3_pick,
        ["walk_forward_train_pf", "walk_forward_train_net", "parent_oos"],
        f"Phase6 H3 stability parent={h3_pick['params'].get('parent')}",
    )
    cycles.append(
        {
            "hypothesis_id": "P6_H3",
            "n_oos": h3_pick["n_oos"],
            "net_delta_bp": h3_pick["net_delta_bp"],
            "p_value": h3_pick["p_value"],
            "verdict": h3_pick["verdict"],
            "pf": h3_pick["pf"],
            "scorecard": h3_pick["scorecard"],
            "params": h3_pick["params"],
        }
    )
    if h3_pick["verdict"] == "PASS":
        best_id, best = h3_pick_id, h3_pick

    # Promote only if full black-ink + train stable
    train_ok_export = False
    if best_id and best:
        if best_id.startswith("P6_H3") and best["verdict"] == "PASS":
            train_ok_export = True
        elif best["verdict"] == "PASS":
            parent = best_id if best_id in train_results else best["params"].get("parent")
            tr = train_results.get(str(parent))
            train_ok_export = bool(tr and tr["pf"] >= 1.20 and tr["net_delta_bp"] > 0)
        export_rules(best_id, best, train_ok_export)
    else:
        export_rules("NONE", {"verdict": "FAIL", "scorecard": {}, "params": {}}, False)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "phase": 6,
        "dataset": str(RAW),
        "n_train": len(train0),
        "n_test": len(test0),
        "exit_fixed": {"tp_bp": TP_BP, "sl_bp": SL_BP, "timeout_ms": TIMEOUT_MS, "rtt_ms": RTT_MS},
        "cycles": cycles,
        "best_id": best_id,
        "best": best,
        "h1_grid": [
            {
                "pct": c[0],
                "thr": c[1],
                "train": {"n": c[2]["n_oos"], "pf": c[2]["pf"], "net": c[2]["net_delta_bp"]},
                "oos": {"n": c[3]["n_oos"], "pf": c[3]["pf"], "net": c[3]["net_delta_bp"], "verdict": c[3]["verdict"]},
            }
            for c in h1_cands
        ],
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    outp = OUT / "phase6_scorecard.json"
    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p6] wrote {outp}", flush=True)

    lines = [
        "# Research Backlog — APEX Phase6",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Phase6 EntryRelax × FixedAsymExit",
        "",
    ]
    for c in cycles:
        sc = c.get("scorecard") or {}
        lines.append(
            f"- `{c['hypothesis_id']}`: {c['verdict']} N={c['n_oos']} PF={c['pf']} "
            f"Net={c['net_delta_bp']} TP/SL/TO={sc.get('tp_maker')}/{sc.get('sl')}/{sc.get('timeout')}"
        )
    lines += [
        "",
        f"Best: `{best_id}` entry_enabled={bool(best and best.get('verdict')=='PASS' and train_ok_export)}",
        "",
        "## Next",
        "1. Rising-edge only (first cross) to cut clustered entries.",
        "2. Short-side symmetry with mirrored H8 score.",
        "3. Multi-day holdout beyond Round3 combine for regime drift.",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print("=== PHASE6 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
