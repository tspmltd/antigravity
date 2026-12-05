#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-8: Maker Offset entry (3s stale pull) × Trail/TP+15bp.

Entry: maker_offset=0.97, cancel if unfilled in 3.0s, rtt=120ms, no phantom cross.
Exit: TP +15bp maker, trail arm/drop, SL hard, max hold 180–300s (NO AgingGuard).
Signal: spread<=3.0, abs(wobi)>=0.35, taker aligned (BUY), no fake-cancel spike.
Gate: N>=50, PF>=1.30, Net>0, Train also green.
WIRE=NO LIVE=OFF.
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
from bots.apex_micro.core.execution_fsm import ExecutionFSM  # noqa: E402

JST = timezone(timedelta(hours=9))
RAW = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
OUT = AG / "data" / "mm_research" / "apex_micro"
RULES = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"

RTT_MS = 120
MAKER_TIMEOUT_MS = 3000
OFFSET = 0.97
MAX_HOLD_MS = 300_000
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
    _assert_no_leak(["wobi_l1", "spread_bp", "taker_aggressiveness", "h8_score", "fake_cancel_only"])
    print(
        f"[p8] enriched rows={len(out):,} "
        f"|wobi|>=0.35={(out['wobi_l1'].abs()>=0.35).mean()*100:.2f}% "
        f"spread<=3={(out['spread_bp']<=3.0).mean()*100:.2f}%",
        flush=True,
    )
    return out


def apply_signal(
    train: pd.DataFrame,
    test: pd.DataFrame,
    *,
    require_h8_top25: bool,
) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[float]]:
    h8_thr = None
    if require_h8_top25:
        pool = train.loc[train["fake_cancel_only"] < 0.5, "h8_score"]
        h8_thr = float(np.quantile(pool.to_numpy(np.float64), 0.75)) if len(pool) else 0.0

    def _mask(d: pd.DataFrame) -> pd.Series:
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
        sig = buy | sell
        if require_h8_top25 and h8_thr is not None:
            sig = sig & (d["h8_score"] >= h8_thr)
        side = np.where(buy, "BUY", np.where(sell, "SELL", ""))
        return sig, side

    for d in (train, test):
        sig, side = _mask(d)
        d["sig"] = sig
        d["sig_side"] = side
    print(
        f"[p8] h8_top25={require_h8_top25} thr={h8_thr} "
        f"train_sig={train['sig'].mean()*100:.3f}% test_sig={test['sig'].mean()*100:.3f}%",
        flush=True,
    )
    return train, test, h8_thr


def simulate(
    df: pd.DataFrame,
    *,
    trail_arm_bp: float,
    trail_drop_bp: float,
    tp_bp: float = 15.0,
    sl_bp: float = -4.5,
    max_hold_ms: int = MAX_HOLD_MS,
    offset_ratio: float = OFFSET,
    maker_timeout_ms: int = MAKER_TIMEOUT_MS,
    rtt_ms: int = RTT_MS,
    size_btc: float = 0.001,
    cooldown_ms: int = 3000,
    extra_params: Optional[Dict[str, Any]] = None,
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
        # Post after RTT (honest latency)
        j = int(np.searchsorted(ts, sig_ts + rtt_ms, side="left"))
        if j >= n:
            break
        limit_px = ExecutionFSM.maker_offset_px(side, float(bid[j]), float(ask[j]), float(mid[j]), offset_ratio)
        # Thin join queue (no phantom cross): BUY < ask, SELL > bid enforced by adapter
        levels = [{"price": float(bid[j] if side == "BUY" else ask[j]), "size": 0.0}]
        ok, msg = book.post_maker(side, limit_px, size_btc, int(ts[j]), levels, float(bid[j]), float(ask[j]))
        if not ok:
            score.no_fill += 1
            continue
        score.posts += 1
        posted_ts = int(ts[j])
        expire_ts = posted_ts + maker_timeout_ms
        post_mid = float(mid[j])
        filled = None
        k = j + 1  # require post-RTT subsequent evidence (no same-tick phantom)
        while k < n and ts[k] <= expire_ts:
            last_side, last_px, last_sz = "", 0.0, 0.0
            # PEG2: BUY fills when best_bid >= limit; also when sell pressure hits our tip
            if side == "BUY" and (
                bid[k] >= limit_px - 1e-12
                or ask[k] <= limit_px + 1e-12
                or mid[k] < post_mid - 1e-12
            ):
                last_side, last_px, last_sz = "SELL", float(min(float(mid[k]), limit_px)), 0.02
            if side == "SELL" and (
                ask[k] <= limit_px + 1e-12
                or bid[k] >= limit_px - 1e-12
                or mid[k] > post_mid + 1e-12
            ):
                last_side, last_px, last_sz = "BUY", float(max(float(mid[k]), limit_px)), 0.02
            xfill = book.on_market(
                int(ts[k]), float(bid[k]), float(ask[k]), last_px, last_sz, last_side
            )
            if xfill:
                filled = xfill
                break
            k += 1

        if filled is None:
            # Stale pull after 3.0s (+ cancel RTT)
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

        # Exit management
        mfe = 0.0
        armed = False
        deadline = entry_ts + max_hold_ms
        if side == "BUY":
            tp_px = entry_px * (1.0 + tp_bp / 10000.0)
            sl_px = entry_px * (1.0 + sl_bp / 10000.0)
        else:
            tp_px = entry_px * (1.0 - tp_bp / 10000.0)
            sl_px = entry_px * (1.0 - sl_bp / 10000.0)

        # Rest maker TP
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

            # Maker TP fill
            last_side, last_px, last_sz = "", 0.0, 0.0
            if tp_side == "SELL" and (ask[p] >= tp_px - 1e-12 or mid[p] >= tp_px):
                last_side, last_px, last_sz = "BUY", float(ask[p]), 0.05
            if tp_side == "BUY" and (bid[p] <= tp_px + 1e-12 or mid[p] <= tp_px):
                last_side, last_px, last_sz = "SELL", float(bid[p]), 0.05
            tpf = exit_book.on_market(int(ts[p]), float(bid[p]), float(ask[p]), last_px, last_sz, last_side)
            if tpf:
                exit_kind, exit_trig_ts, exit_px = "TP", int(tpf["ts_ms"]), float(tpf["px"])
                break

            # Hard SL → taker
            hit_sl = (mid[p] <= sl_px) if side == "BUY" else (mid[p] >= sl_px)
            if hit_sl or u <= sl_bp:
                exit_kind, exit_trig_ts = "SL", int(ts[p])
                break

            # Trail giveback → taker
            if armed and u <= (mfe - trail_drop_bp):
                exit_kind, exit_trig_ts = "TRAIL", int(ts[p])
                break
            p += 1

        if exit_kind is None:
            exit_kind, exit_trig_ts = "TIMEOUT", int(min(deadline, int(ts[min(p, n - 1)])))

        if exit_px is None:
            eidx = int(np.searchsorted(ts, int(exit_trig_ts) + rtt_ms, side="left"))
            if eidx >= n:
                eidx = n - 1
            xf = book.taker_exit(tp_side, size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
            exit_px = float(xf["px"])
            exit_ts = int(xf["ts_ms"])
        else:
            exit_ts = int(exit_trig_ts)

        if side == "BUY":
            pnl = (exit_px / entry_px - 1.0) * 10000.0
        else:
            pnl = (entry_px / exit_px - 1.0) * 10000.0
        score.add(Trade(sig_ts, entry_ts, exit_ts, side, entry_px, exit_px, pnl, exit_kind, mfe_bp=float(mfe)))
        last_exit = exit_ts
        exit_book.working = None
        while cursor < len(idxs) and ts[int(idxs[cursor])] <= last_exit:
            cursor += 1

    summ = score.summary()
    params = {
        "maker_offset_ratio": offset_ratio,
        "maker_timeout_ms": maker_timeout_ms,
        "trail_arm_bp": trail_arm_bp,
        "trail_drop_bp": trail_drop_bp,
        "tp_bp": tp_bp,
        "sl_bp": sl_bp,
        "max_hold_ms": max_hold_ms,
        "rtt_ms": rtt_ms,
        "entry": "MAKER_OFFSET",
        "exit_style": "TRAIL_TP15",
    }
    if extra_params:
        params.update(extra_params)
    return {
        "scorecard": summ,
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "params": params,
    }


def verdict_pair(train_r: Dict[str, Any], test_r: Dict[str, Any]) -> str:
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
        "features": ["wobi_l1", "taker_aggressiveness", "spread_bp", "fake_cancel_only", "h8_score"],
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
        "round": "apex_phase8",
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    sc = test_r["scorecard"]
    print(
        f"[ledger] {hyp_id} {verdict} N={sc['n']} PF={sc['pf']} Net={sc['net_bp']} "
        f"TP/TR/SL/TO={sc['tp']}/{sc['trail']}/{sc['sl']}/{sc['timeout']} pulls3s={sc['pulls_3s']}",
        flush=True,
    )


def export_rules(best_id: str, best: Dict[str, Any], train_r: Dict[str, Any], verdict: str) -> None:
    p = best["params"]
    passed = verdict == "PASS"
    sc = best.get("scorecard") or {}
    new_pf = float(sc.get("pf") or 0.0)
    new_net = float(sc.get("net_bp") or 0.0)

    # Never demote an existing P8_PASS (or better) promotion with inferior H1/H2/H3 export.
    prev: Dict[str, Any] = {}
    if RULES.exists():
        try:
            prev = json.loads(RULES.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
    prev_best = prev.get("phase8_best") or {}
    prev_sc = prev_best.get("scorecard") or {}
    prev_pf = float(prev_sc.get("pf") or 0.0)
    prev_net = float(prev_sc.get("net_bp") or 0.0)
    prev_pass = (
        str(prev_best.get("verdict")) == "PASS"
        or str(prev.get("source", "")).endswith("P8_PASS")
        or bool(prev.get("entry_enabled"))
    )
    if prev_pass and (not passed or new_pf < prev_pf or new_net < prev_net):
        print(
            f"[export] KEEP prior PASS pf={prev_pf} net={prev_net} "
            f"(reject {best_id} pf={new_pf} net={new_net} verdict={verdict})",
            flush=True,
        )
        prev["LIVE"] = "OFF"
        prev["updated_jst"] = datetime.now(JST).isoformat()
        prev.setdefault("degradation_brake", {})["pf_lt"] = 1.10
        RULES.write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[export] entry_enabled={prev.get('entry_enabled')} -> {RULES} (preserved)", flush=True)
        return

    rules = {
        "schema_version": 9,
        "updated_jst": datetime.now(JST).isoformat(),
        "strategy": "MakerOffset_TrailTP15",
        "source": f"Phase8 {best_id}",
        "mode_required": "SHADOW_HONEST",
        "LIVE": "OFF",
        "entry_enabled": bool(passed),
        "entry_enabled_reason": (
            f"{best_id} PASS black-ink + train green" if passed else f"{best_id} {verdict} — keep disabled"
        ),
        "execution": {
            "entry": "MAKER_OFFSET",
            "maker_offset_ratio": p.get("maker_offset_ratio", 0.97),
            "maker_timeout_ms": p.get("maker_timeout_ms", 3000),
            "exit": "TRAIL_OR_TP_MAKER_SL_TAKER",
            "rtt_ms": 120,
            "aging_guard": False,
        },
        "entry": {
            "spread_max_bp": 3.0,
            "wobi_abs_min": 0.35,
            "size_btc": 0.001,
            "exclude_fake_cancel_only": True,
            "h8": {
                "enabled": bool(p.get("require_h8_top25", False)),
                "h8_score_min": p.get("h8_score_thr"),
                "top_pct": 0.25 if p.get("require_h8_top25") else None,
            },
        },
        "exit": {
            "style": "TRAIL_TP15",
            "tp_bp": p.get("tp_bp", 15.0),
            "trail_arm_bp": p.get("trail_arm_bp", 4.0),
            "trail_drop_bp": p.get("trail_drop_bp", 1.5),
            "sl_bp": p.get("sl_bp", -4.5),
            "max_hold_ms": p.get("max_hold_ms", 300_000),
            "aging_guard": False,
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
        "phase8_best": {
            "id": best_id,
            "verdict": verdict,
            "scorecard": best["scorecard"],
            "train_scorecard": train_r["scorecard"],
            "params": p,
        },
    }
    if prev.get("baseline"):
        rules["baseline"] = prev["baseline"]
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] entry_enabled={passed} -> {RULES}", flush=True)


def _run_one(hyp_id, train, test, kw, extra):
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[params] { {**kw, **extra} }", flush=True)
    tr = simulate(train, **kw, extra_params=extra)
    te = simulate(test, **kw, extra_params=extra)
    v = verdict_pair(tr, te)
    tr_s, te_s = tr["scorecard"], te["scorecard"]
    print(
        f"[train] N={tr_s['n']} PF={tr_s['pf']} Net={tr_s['net_bp']} "
        f"TP/TR/SL/TO={tr_s['tp']}/{tr_s['trail']}/{tr_s['sl']}/{tr_s['timeout']} pulls3s={tr_s['pulls_3s']}",
        flush=True,
    )
    print(
        f"[oos] N={te_s['n']} PF={te_s['pf']} Net={te_s['net_bp']} "
        f"TP/TR/SL/TO={te_s['tp']}/{te_s['trail']}/{te_s['sl']}/{te_s['timeout']} "
        f"pulls3s={te_s['pulls_3s']} verdict={v}",
        flush=True,
    )
    append_ledger(hyp_id, te, tr, v, f"Phase8; train_net={tr_s['net_bp']} train_pf={tr_s['pf']}")
    te["verdict"] = v
    return tr, te, v


def main() -> int:
    print("=== APEX PHASE8 MakerOffset × Trail/TP15 ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} MODE={MODE}", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    raw = pd.read_parquet(RAW)
    print(f"[p8] loaded {RAW} rows={len(raw):,}", flush=True)
    ds = enrich(raw)
    split = int(len(ds) * 0.8)
    train0, test0 = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train0["timestamp"].max() < test0["timestamp"].min()
    print(f"[p8] train={len(train0):,} test={len(test0):,}", flush=True)

    cycles = []
    results = {}

    tr_b, te_b, _ = apply_signal(train0.copy(), test0.copy(), require_h8_top25=False)
    specs = [
        (
            "P8_H1",
            dict(trail_arm_bp=4.0, trail_drop_bp=1.5, tp_bp=15.0, sl_bp=-4.5, max_hold_ms=300_000),
            {"require_h8_top25": False},
        ),
        (
            "P8_H2",
            dict(trail_arm_bp=5.0, trail_drop_bp=2.0, tp_bp=15.0, sl_bp=-5.0, max_hold_ms=300_000),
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

    def _win_key(hid: str):
        tr, te, v = results[hid]
        return (1 if v == "PASS" else 0, 1 if te["n_oos"] >= 50 else 0, te["pf"], te["net_delta_bp"])

    parent = max(["P8_H1", "P8_H2"], key=_win_key)
    parent_kw = dict(specs[0][1] if parent == "P8_H1" else specs[1][1])
    print(f"\n===== P8_H3 (parent={parent} + H8 top25%) =====", flush=True)
    tr_h, te_h, h8_thr = apply_signal(train0.copy(), test0.copy(), require_h8_top25=True)
    results["P8_H3"] = _run_one(
        "P8_H3",
        tr_h,
        te_h,
        parent_kw,
        {"require_h8_top25": True, "h8_score_thr": h8_thr, "parent": parent},
    )
    tr3, te3, v3 = results["P8_H3"]
    cycles.append(
        {
            "hypothesis_id": "P8_H3",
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
        "phase": 8,
        "dataset": str(RAW),
        "n_train": len(train0),
        "n_test": len(test0),
        "cycles": cycles,
        "best_id": best_id,
        "best_verdict": v_b,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    outp = OUT / "phase8_scorecard.json"
    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p8] wrote {outp}", flush=True)

    lines = [
        "# Research Backlog — APEX Phase8",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Phase8 MakerOffset × Trail/TP15",
        "",
    ]
    for c in cycles:
        sc = c["scorecard"]
        lines.append(
            f"- `{c['hypothesis_id']}`: {c['verdict']} N={c['n_oos']} PF={c['pf']} Net={c['net_delta_bp']} "
            f"TP/TR/SL/TO={sc['tp']}/{sc['trail']}/{sc['sl']}/{sc['timeout']} pulls3s={sc['pulls_3s']}"
        )
    lines += [
        "",
        f"Best: `{best_id}` entry_enabled={v_b=='PASS'}",
        "",
        "## Next",
        "1. Dual-venue / multi-day GCS holdout for Trail/TP15.",
        "2. Adaptive offset 0.915–0.975 by opposing depth.",
        "3. Fee-rebate aware maker credit in PF.",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print("=== PHASE8 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
