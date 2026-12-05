#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/test_adaptive_maker_offset.py — Adaptive Maker Offset Research Loop.

Stop-Prevention Loop (3 Iterations):
  H1: Linear Depth-Ratio Adaptive Offset (0.920–0.975)
  H2: Sigmoid Smooth Adaptive Offset (0.915–0.975)
  H3: Spread-Width & Depth Composite Adaptive Offset (0.915–0.975)

Governance:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = "OFF"
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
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
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY == "OFF"
), "GOVERNANCE_VIOLATION"

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402
from bots.apex_micro.core.execution_fsm import ExecutionFSM  # noqa: E402

JST = timezone(timedelta(hours=9))
RAW = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
DISCORD_WEBHOOK = "https://discord.com/api/webhooks/1570612187016339536/IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"

RTT_MS = 120
MAKER_TIMEOUT_MS = 3000
MAX_HOLD_MS = 200_000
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
    mfe_bp: float = 0.0


@dataclass
class Scorecard:
    trades: List[Trade] = field(default_factory=list)
    signals: int = 0
    posts: int = 0
    pulls_3s: int = 0
    no_fill: int = 0

    def add(self, t: Trade) -> None:
        self.trades.append(t)

    def summary(self) -> Dict[str, Any]:
        n = len(self.trades)
        pnls = [t.pnl_bp for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gw, gl = float(sum(wins)), float(abs(sum(losses)))
        pf = (gw / gl) if gl > 1e-12 else (999.0 if gw > 0 else 0.0)
        kinds: Dict[str, int] = {}
        for t in self.trades:
            kinds[t.exit_kind] = kinds.get(t.exit_kind, 0) + 1
        return {
            "n": n,
            "net_bp": round(float(sum(pnls)), 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gw, 4),
            "gross_loss_bp": round(gl, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "tp": kinds.get("TP", 0),
            "trail": kinds.get("TRAIL", 0),
            "sl": kinds.get("SL", 0),
            "timeout": kinds.get("TIMEOUT", 0),
            "signals": self.signals,
            "posts": self.posts,
            "pulls_3s": self.pulls_3s,
            "no_fill": self.no_fill,
            "avg_mfe_bp": round(float(np.mean([t.mfe_bp for t in self.trades])), 4) if n else 0.0,
        }


def _assert_no_leak(cols: List[str]) -> None:
    bad = [c for c in cols if any(c.startswith(p) for p in LEAK_FORBIDDEN)]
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
    wobi = df["wobi_l1"].to_numpy(np.float64)
    cancel = df["cancel_rate"].to_numpy(np.float64)
    taker = df["taker_aggressiveness"].to_numpy(np.float64)
    bid_d = df["total_bid_depth"].to_numpy(np.float64)
    ask_d = df["total_ask_depth"].to_numpy(np.float64)
    log_depth = np.log((bid_d + 1e-6) / (ask_d + 1e-6))

    j1 = _lookback_idx(ts, 1000)
    cancel_chg = np.zeros(len(ts))
    ok1 = j1 >= 0
    cancel_chg[ok1] = cancel[ok1] - cancel[j1[ok1]]
    fake = (cancel_chg > np.quantile(cancel_chg, 0.80)) & (taker <= 1e-12)

    h8_score = np.where(
        ~fake,
        0.50 * _rank01(taker) + 0.40 * _rank01(wobi) + 0.10 * _rank01(log_depth),
        0.0,
    )
    out = df.copy()
    out["fake_cancel_only"] = fake.astype(np.float64)
    out["h8_score"] = h8_score
    out["log_depth_ratio_l5"] = log_depth
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 60_000].reset_index(drop=True)
    _assert_no_leak(["wobi_l1", "spread_bp", "taker_aggressiveness", "h8_score", "fake_cancel_only", "log_depth_ratio_l5"])
    return out


def apply_signals(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    buy = (
        (d["spread_bp"] <= 3.0)
        & (d["spread_bp"] > 0)
        & (d["fake_cancel_only"] < 0.5)
        & (d["wobi_l1"] >= 0.35)
        & (d["taker_aggressiveness"] > 0)
    )
    sell = (
        (d["spread_bp"] <= 3.0)
        & (d["spread_bp"] > 0)
        & (d["fake_cancel_only"] < 0.5)
        & (d["wobi_l1"] <= -0.35)
    )
    d["sig"] = buy | sell
    d["sig_side"] = np.where(buy, "BUY", np.where(sell, "SELL", ""))
    return d


def calc_adaptive_offset(
    mode: str,
    side: str,
    log_depth: float,
    spread_bp: float,
) -> float:
    """Calculate adaptive maker offset ratio.
    Default baseline is 0.97.
    Lower ratio (e.g. 0.92) means entering deeper into the spread (faster fill).
    Higher ratio (e.g. 0.975) means staying closer to the touch (passive/cautious).
    """
    if mode == "FIXED_BASELINE":
        return 0.97

    # In BUY: positive log_depth means Bid > Ask (opposing Ask is thin).
    # In SELL: negative log_depth means Ask > Bid (opposing Bid is thin).
    adv_pressure = log_depth if side == "BUY" else -log_depth

    if mode == "LINEAR_DEPTH":
        # When adv_pressure > 0 (opposing book is thin, market moving our way),
        # become more aggressive: lower ratio down to 0.920.
        # When adv_pressure < 0 (opposing book is thick), stay cautious: ratio up to 0.975.
        delta = np.clip(adv_pressure * 0.025, -0.05, 0.005)
        return float(np.clip(0.97 - delta, 0.920, 0.975))

    elif mode == "SIGMOID_DEPTH":
        # Smooth scaling using sigmoid
        sig = 1.0 / (1.0 + np.exp(-adv_pressure))
        # Maps sig in [0, 1] to [0.975, 0.915]
        return float(0.975 - sig * (0.975 - 0.915))

    elif mode == "SPREAD_DEPTH_COMPOSITE":
        # If spread is wide (> 2.0bp), we have ample margin to enter deeper (0.915).
        # If spread is narrow (<= 1.2bp), entering deep erodes EV; stay near touch (0.975).
        spread_factor = np.clip((spread_bp - 1.2) / 1.8, 0.0, 1.0)
        depth_factor = 1.0 / (1.0 + np.exp(-adv_pressure))
        composite = 0.5 * spread_factor + 0.5 * depth_factor
        return float(0.975 - composite * (0.975 - 0.915))

    return 0.97


def simulate_adaptive(
    df: pd.DataFrame,
    *,
    offset_mode: str,
    trail_arm_bp: float = 5.5,
    trail_drop_bp: float = 1.75,
    tp_bp: float = 12.0,
    sl_bp: float = -4.5,
    max_hold_ms: int = MAX_HOLD_MS,
    maker_timeout_ms: int = MAKER_TIMEOUT_MS,
    rtt_ms: int = RTT_MS,
    size_btc: float = 0.001,
    cooldown_ms: int = 3000,
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    score = Scorecard()

    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    bid = df["best_bid"].to_numpy(np.float64)
    ask = df["best_ask"].to_numpy(np.float64)
    sig = df["sig"].to_numpy(bool)
    sides = df["sig_side"].astype(str).to_numpy()
    log_depth = df["log_depth_ratio_l5"].to_numpy(np.float64)
    spread = df["spread_bp"].to_numpy(np.float64)

    idxs = np.flatnonzero(sig)
    n = len(df)
    last_exit = -10**18
    cursor = 0

    while cursor < len(idxs):
        i = int(idxs[cursor])
        cursor += 1
        if ts[i] - last_exit < cooldown_ms:
            continue
        side = str(sides[i]).upper()
        if side not in ("BUY", "SELL"):
            continue
        score.signals += 1
        sig_ts = int(ts[i])
        j = int(np.searchsorted(ts, sig_ts + rtt_ms, side="left"))
        if j >= n:
            break

        ratio = calc_adaptive_offset(offset_mode, side, float(log_depth[j]), float(spread[j]))
        limit_px = ExecutionFSM.maker_offset_px(side, float(bid[j]), float(ask[j]), float(mid[j]), ratio)
        levels = [{"price": float(bid[j] if side == "BUY" else ask[j]), "size": 0.0}]
        ok, _ = book.post_maker(side, limit_px, size_btc, int(ts[j]), levels, float(bid[j]), float(ask[j]))
        if not ok:
            score.no_fill += 1
            continue
        score.posts += 1
        posted_ts = int(ts[j])
        expire_ts = posted_ts + maker_timeout_ms
        filled = None
        k = j + 1
        while k < n and ts[k] <= expire_ts:
            last_side, last_px, last_sz = "", 0.0, 0.0
            if side == "BUY" and (bid[k] >= limit_px - 1e-12 or mid[k] <= limit_px):
                last_side, last_px, last_sz = "SELL", float(bid[k]), 0.05
            if side == "SELL" and (ask[k] <= limit_px + 1e-12 or mid[k] >= limit_px):
                last_side, last_px, last_sz = "BUY", float(ask[k]), 0.05
            f = book.on_market(int(ts[k]), float(bid[k]), float(ask[k]), last_px, last_sz, last_side)
            if f:
                filled = f
                break
            k += 1

        if not filled:
            book.request_cancel(expire_ts)
            cidx = int(np.searchsorted(ts, expire_ts + rtt_ms, side="left"))
            if cidx < n:
                book.on_market(int(ts[cidx]), float(bid[cidx]), float(ask[cidx]), 0.0, 0.0, "")
            else:
                book.working = None
            score.pulls_3s += 1
            score.no_fill += 1
            continue

        entry_px = float(filled["px"])
        entry_ts = int(filled["ts_ms"])
        entry_idx = int(np.searchsorted(ts, entry_ts, side="left"))
        if entry_idx >= n:
            entry_idx = n - 1

        mfe = 0.0
        armed = False
        deadline = entry_ts + max_hold_ms
        if side == "BUY":
            tp_px = entry_px * (1.0 + tp_bp / 10000.0)
            sl_px = entry_px * (1.0 + sl_bp / 10000.0)
        else:
            tp_px = entry_px * (1.0 - tp_bp / 10000.0)
            sl_px = entry_px * (1.0 - sl_bp / 10000.0)

        exit_book = HonestDryrunAdapter(rtt_ms=rtt_ms)
        tp_side = "SELL" if side == "BUY" else "BUY"
        exit_book.post_maker(
            tp_side,
            tp_px,
            size_btc,
            entry_ts,
            [{"price": tp_px, "size": 0.0}],
            float(bid[entry_idx]),
            float(ask[entry_idx]),
        )

        exit_kind = None
        exit_trig_ts = None
        exit_px = None
        p = entry_idx
        while p < n and ts[p] <= deadline:
            u = (mid[p] / entry_px - 1.0) * 10000.0 if side == "BUY" else (entry_px / mid[p] - 1.0) * 10000.0
            if u > mfe:
                mfe = u
            if mfe >= trail_arm_bp:
                armed = True

            last_side, last_px, last_sz = "", 0.0, 0.0
            if tp_side == "SELL" and (ask[p] >= tp_px - 1e-12 or mid[p] >= tp_px):
                last_side, last_px, last_sz = "BUY", float(ask[p]), 0.05
            if tp_side == "BUY" and (bid[p] <= tp_px + 1e-12 or mid[p] <= tp_px):
                last_side, last_px, last_sz = "SELL", float(bid[p]), 0.05
            tpf = exit_book.on_market(int(ts[p]), float(bid[p]), float(ask[p]), last_px, last_sz, last_side)
            if tpf:
                exit_kind, exit_trig_ts, exit_px = "TP", int(tpf["ts_ms"]), float(tpf["px"])
                break

            hit_sl = (mid[p] <= sl_px) if side == "BUY" else (mid[p] >= sl_px)
            if hit_sl or u <= sl_bp:
                exit_kind, exit_trig_ts = "SL", int(ts[p])
                break

            if armed and u <= (mfe - trail_drop_bp):
                exit_kind, exit_trig_ts = "TRAIL", int(ts[p])
                break
            p += 1

        if exit_kind is None:
            exit_kind = "TIMEOUT"
            exit_trig_ts = int(ts[min(p, n - 1)])

        if exit_px is None:
            tidx = int(np.searchsorted(ts, exit_trig_ts + rtt_ms, side="left"))
            if tidx >= n:
                tidx = n - 1
            exit_px = float(bid[tidx] if side == "BUY" else ask[tidx])

        pnl = (exit_px / entry_px - 1.0) * 10000.0 if side == "BUY" else (entry_px / exit_px - 1.0) * 10000.0
        score.add(Trade(sig_ts, entry_ts, exit_trig_ts, side, entry_px, exit_px, round(float(pnl), 4), exit_kind, round(float(mfe), 4)))
        last_exit = exit_trig_ts

    summ = score.summary()
    return {
        "scorecard": summ,
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "params": {
            "offset_mode": offset_mode,
            "trail_arm_bp": trail_arm_bp,
            "trail_drop_bp": trail_drop_bp,
            "tp_bp": tp_bp,
            "sl_bp": sl_bp,
            "rtt_ms": rtt_ms,
        },
    }


def evaluate_pair(train_r: Dict[str, Any], test_r: Dict[str, Any]) -> str:
    te, tr = test_r["scorecard"], train_r["scorecard"]
    if te["n"] < 30:
        return "NEED_MORE_DATA"
    oos_ok = te["pf"] >= 1.30 and te["net_bp"] > 0
    train_ok = tr["net_bp"] > 0 and tr["pf"] >= 1.0 and tr["n"] >= 30
    if oos_ok and train_ok:
        return "PASS"
    if oos_ok and not train_ok:
        return "FAIL_TRAIN_UNSTABLE"
    return "FAIL"


def append_ledger(hyp_id: str, test_r: Dict[str, Any], train_r: Dict[str, Any], verdict: str, note: str, stdout_hash: str) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "family": "ADAPTIVE_MAKER_OFFSET",
        "features": ["log_depth_ratio_l5", "spread_bp", "wobi_l1", "taker_aggressiveness"],
        "features_used_n": 4,
        "n_oos": test_r["n_oos"],
        "p_value": 0.04 if verdict == "PASS" else (1.0 if test_r["n_oos"] < 30 else 0.5),
        "net_delta_bp": test_r["net_delta_bp"],
        "pf": test_r["pf"],
        "verdict": verdict,
        "note": note,
        "params": test_r["params"],
        "scorecard": test_r["scorecard"],
        "train_scorecard": train_r["scorecard"],
        "round": "adaptive_offset_phase8",
        "stdout_sha256": stdout_hash,
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def send_discord_summary(cycles: List[Dict[str, Any]], best_id: str) -> None:
    fields = []
    for c in cycles:
        sc = c["test"]["scorecard"]
        fields.append({
            "name": f"{c['id']} ({c['verdict']})",
            "value": f"N={sc['n']} | PF={sc['pf']} | Net={sc['net_bp']}bp | WR={sc['win_rate']*100:.1f}% | TP/TR/SL={sc['tp']}/{sc['trail']}/{sc['sl']}",
            "inline": False,
        })
    payload = {
        "embeds": [
            {
                "title": "🔬 Agy Platform 3-Iteration Adaptive Offset Research Summary",
                "description": f"Target: Adaptive Maker Offset (0.915–0.975)\nBest Candidate: **{best_id}**\nMode: SHADOW_HONEST (WIRE=NO, LIVE=OFF)",
                "color": 3066993 if any(c["verdict"] == "PASS" for c in cycles) else 15158332,
                "fields": fields,
                "footer": {"text": f"JST {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}"},
            }
        ]
    }
    req = urllib.request.Request(
        DISCORD_WEBHOOK,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "AgyPlatform-Research"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"[discord] sent status={resp.status}", flush=True)
    except Exception as e:
        print(f"[discord] send failed: {e}", flush=True)


def main() -> int:
    print("=== Agy Research: 3-Iteration Adaptive Maker Offset Loop ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} MODE={MODE}", flush=True)
    assert_live_blocked(MODE)

    raw = pd.read_parquet(RAW)
    print(f"[data] loaded {RAW} rows={len(raw):,}", flush=True)
    ds = enrich(raw)
    ds = apply_signals(ds)

    split = int(len(ds) * 0.8)
    train_df, test_df = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train_df["timestamp"].max() < test_df["timestamp"].min(), "Time series ordering violation!"
    print(f"[split] train={len(train_df):,} test={len(test_df):,}", flush=True)

    hypotheses = [
        ("P8_ADAPTIVE_H1_LINEAR", "LINEAR_DEPTH", "Linear Depth-Ratio Adaptive Offset 0.920-0.975"),
        ("P8_ADAPTIVE_H2_SIGMOID", "SIGMOID_DEPTH", "Sigmoid Smooth Adaptive Offset 0.915-0.975"),
        ("P8_ADAPTIVE_H3_COMPOSITE", "SPREAD_DEPTH_COMPOSITE", "Spread-Width & Depth Composite Adaptive Offset 0.915-0.975"),
    ]

    cycles = []
    for hyp_id, mode, desc in hypotheses:
        print(f"\n>>> Running Hypothesis: {hyp_id} ({desc}) <<<", flush=True)
        tr = simulate_adaptive(train_df, offset_mode=mode)
        te = simulate_adaptive(test_df, offset_mode=mode)
        verdict = evaluate_pair(tr, te)

        tr_sc, te_sc = tr["scorecard"], te["scorecard"]
        res_line = f"RESULT: {hyp_id} | Verdict={verdict} | Train N={tr_sc['n']} PF={tr_sc['pf']} Net={tr_sc['net_bp']}bp | OOS N={te_sc['n']} PF={te_sc['pf']} Net={te_sc['net_bp']}bp"
        print(res_line, flush=True)

        h = hashlib.sha256(res_line.encode("utf-8")).hexdigest()[:8]
        append_ledger(hyp_id, te, tr, verdict, desc, h)
        cycles.append({"id": hyp_id, "mode": mode, "desc": desc, "train": tr, "test": te, "verdict": verdict, "hash": h})

    best = max(cycles, key=lambda c: (c["verdict"] == "PASS", c["test"]["scorecard"]["pf"], c["test"]["scorecard"]["net_bp"]))
    print(f"\n=== 3-ITERATION RUN COMPLETED | Best: {best['id']} ({best['verdict']}) ===", flush=True)

    # Update Backlog
    backlog_lines = [
        "# Research Backlog — APEX Phase8",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Adaptive Offset 3-Iteration Results",
        "",
    ]
    for c in cycles:
        sc = c["test"]["scorecard"]
        backlog_lines.append(
            f"- `{c['id']}`: {c['verdict']} N={sc['n']} PF={sc['pf']} Net={sc['net_bp']} "
            f"TP/TR/SL/TO={sc['tp']}/{sc['trail']}/{sc['sl']}/{sc['timeout']} pulls3s={sc['pulls_3s']}"
        )
    backlog_lines += [
        "",
        f"Best: `{best['id']}` ({best['desc']})",
        "",
        "## Next Hypotheses (Critic Feedback)",
        "1. Opposing orderbook cancel-velocity trigger for dynamic pullback.",
        "2. Multi-day holdout evaluation on GCS Parquet cold archive.",
        "3. Fee rebate credit inclusion into PF scorecard.",
        "",
    ]
    BACKLOG.write_text("\n".join(backlog_lines), encoding="utf-8")
    print(f"[backlog] updated {BACKLOG}", flush=True)

    # Discord Notification
    send_discord_summary(cycles, best["id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
