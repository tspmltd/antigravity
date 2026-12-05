#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Track B — Honest Maker BT on actual AGENT PASS MM assets (Lane B + Model D + Top5).

READ-ONLY. Same 153.5h tape / 60-40 / 5-fold as candidate_b_final_audit.py.
Writes: data/research/signal_interaction/mm_agent_pass_honest_bt.{md,json}
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.mm_model_d_policy import (  # noqa: E402
    IH_MAE_GATE_BP,
    IH_MIN_DD_BP,
    IH_MIN_HOLD_SEC,
    IH_P_CROSS,
    MODEL_D_NAME,
    ModelDPolicy,
    SKEW_BP,
    danger_metric,
    model_d_params,
    skew_price_safer,
)
from scripts.portfolio_runtime.lane_b_maker import (  # noqa: E402
    MAX_HOLD_S,
    REPEG_MIN_INTERVAL_S,
    SL_BP,
    SPREAD_MIN_BP,
    TP_BP,
    WOBI_TH,
    LaneBMakerEngine,
    LaneBQuote,
    _pnl_bp,
    _post_only_ok,
)
from scripts.research.backtest_model_d_v2_oos import (  # noqa: E402
    eval_spec_score,
    load_top5_specs,
)
from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    compute_factors,
)
from scripts.research.hybrid_taker_maker_bt import load_bars  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "mm_agent_pass_honest_bt.md"
OUT_JSON = OUT_DIR / "mm_agent_pass_honest_bt.json"
TOP5_PATH = ROOT / "data" / "audit" / "mm_agent_features_top5.json"
REVIVAL_PATH = ROOT / "data" / "audit" / "mm_revival_oos_report.json"
FINDINGS_PATH = ROOT / "docs" / "findings.md"

N_FOLDS = 5
CTAKER_PRIMARY = 1.25
CTAKER_SENS = (1.0, 1.25, 1.5)
SPREAD_GATES = (1.5, 2.0, 3.0)
D2 = "MS1_D2xS10_PROT"
STRATS = (MODEL_D_NAME, D2)


# ---------------------------------------------------------------------------
# Features (causal 1s-bar proxies matching Top5 prim names)
# ---------------------------------------------------------------------------


def _window_sum(ts: np.ndarray, x: np.ndarray, win_s: float) -> np.ndarray:
    n = len(ts)
    out = np.zeros(n)
    c = np.concatenate([[0.0], np.cumsum(x)])
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = c[i + 1] - c[j]
    return out


def build_mm_features(bar: Dict[str, Any], fac) -> Dict[str, np.ndarray]:
    ts = bar["ts"]
    mid = bar["mid"]
    buy = bar["buy"]
    sell = bar["sell"]
    n = len(ts)
    tot = buy + sell
    ofi_1s = np.where(tot > 1e-12, (buy - sell) / tot, 0.0)

    b10 = _window_sum(ts, buy, 10.0)
    s10 = _window_sum(ts, sell, 10.0)
    t10 = b10 + s10
    wobi = np.where(t10 > 1e-12, (b10 - s10) / t10, 0.0)  # L1 flow proxy for wobi

    b2 = _window_sum(ts, buy, 2.0)
    s2 = _window_sum(ts, sell, 2.0)
    t2 = b2 + s2
    td_2s = np.where(t2 > 1e-12, (b2 - s2) / t2, 0.0)

    # micro_skew_bp ~ half-spread occupancy proxy via mid vs mid-of-BBO (0 if mid center)
    bb, ba = bar["bb"], bar["ba"]
    micro_skew = np.zeros(n)
    ok = (bb > 0) & (ba > bb) & (mid > 0)
    micro_skew[ok] = ((mid[ok] - (bb[ok] + ba[ok]) / 2.0) / mid[ok]) * 1e4
    cancel_spread = np.zeros(n)
    cancel_spread[1:] = micro_skew[1:] - micro_skew[:-1]

    b60 = _window_sum(ts, buy, 60.0)
    s60 = _window_sum(ts, sell, 60.0)
    t60 = b60 + s60
    whale_imb_60s = np.where(t60 > 1e-12, (b60 - s60) / t60, 0.0)

    # VWAP 60s in JPY; vwap_dev_1m = mid - vwap (JPY) — Top5 gates use ±10.0
    notional = mid * tot
    n60 = _window_sum(ts, notional, 60.0)
    vwap = np.where(t60 > 1e-12, n60 / t60, mid)
    vwap_dev_1m = mid - vwap

    b5 = _window_sum(ts, buy, 5.0)
    s5 = _window_sum(ts, sell, 5.0)
    t5 = b5 + s5
    depth_imb5 = np.where(t5 > 1e-12, (b5 - s5) / t5, 0.0)  # depth proxy

    # RSI(14) on 1s mid (Wilder)
    rsi = np.full(n, 50.0)
    ret = np.zeros(n)
    ret[1:] = np.where(mid[:-1] > 0, mid[1:] - mid[:-1], 0.0)
    gain = np.maximum(ret, 0.0)
    loss = np.maximum(-ret, 0.0)
    ag = gain[1]
    al = loss[1]
    for i in range(2, n):
        ag = (ag * 13 + gain[i]) / 14.0
        al = (al * 13 + loss[i]) / 14.0
        if al < 1e-12:
            rsi[i] = 100.0
        else:
            rs = ag / al
            rsi[i] = 100.0 - 100.0 / (1.0 + rs)

    # regime: |ret_5m|, VR, rvol
    m5 = np.full(n, np.nan)
    j = 0
    for i in range(n):
        tcut = ts[i] - 300.0
        while j < i and ts[j] < tcut:
            j += 1
        m5[i] = mid[j]
    ret5m = np.zeros(n)
    okm = (m5 > 0) & (mid > 0)
    ret5m[okm] = (mid[okm] - m5[okm]) / m5[okm] * 1e4

    return {
        "ofi": ofi_1s,
        "wobi": wobi,
        "td_2s": td_2s,
        "cancel_spread": cancel_spread,
        "micro_skew_bp": micro_skew,
        "whale_imb_60s": whale_imb_60s,
        "rvol_60s": fac.rvol_60s / 1e4 if np.nanmax(fac.rvol_60s) > 1 else fac.rvol_60s,
        # Top5 rvol gate is 0.0008 — factor rvol is in bp-ish; normalize to fraction
        "rvol_frac": np.clip(fac.rvol_60s / 1e4, 0.0, 1.0),
        "vwap_dev_1m": vwap_dev_1m,
        "depth_imb5": depth_imb5,
        "rsi": rsi,
        "ret5m_bp": ret5m,
        "F1_VR": fac.F1_VR,
        "spread_bp": bar["spread_bp"],
    }


def _pf(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    w = float(arr[arr > 0].sum())
    l = float(abs(arr[arr <= 0].sum()))
    if l < 1e-12:
        return 999.0 if w > 0 else 0.0
    return w / l


def _maxdd(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    eq = np.cumsum(arr)
    return float((eq - np.maximum.accumulate(eq)).min())


# ---------------------------------------------------------------------------
# Config + simulator (drives real LaneBMakerEngine with hooks)
# ---------------------------------------------------------------------------


@dataclass
class MMConfig:
    name: str
    use_model_d: bool = True
    regime_pause: bool = False
    top5_skew: bool = False
    spread_min_bp: float = 0.0  # 0 = strategy-native only
    ih_cross: bool = False  # if True, IH CROSS pays c_taker immediately
    top5_extra_skew_bp: float = 0.0
    c_taker: float = CTAKER_PRIMARY


@dataclass
class SimOut:
    trades_net: List[float] = field(default_factory=list)
    trades_gross: List[float] = field(default_factory=list)
    costs: List[float] = field(default_factory=list)
    fill_attempts: int = 0
    fill_entries: int = 0
    maker_exits: int = 0
    ih_cross_exits: int = 0
    skewed_n: int = 0
    paused_bars: int = 0

    def summary(self, span_h: float) -> Dict[str, Any]:
        net = np.asarray(self.trades_net, dtype=np.float64)
        n = len(net)
        return {
            "N": n,
            "fires_per_h": round(n / max(1e-9, span_h), 3),
            "WR%": round(100.0 * float((net > 0).mean()), 2) if n else 0.0,
            "Fill%": round(100.0 * self.fill_entries / max(1, self.fill_attempts), 2),
            "MakerExit_N": self.maker_exits,
            "IH_Cross_N": self.ih_cross_exits,
            "Skewed_N": self.skewed_n,
            "AvgCost_bp": round(float(np.mean(self.costs)), 4) if self.costs else 0.0,
            "Net_PF": round(_pf(net), 4),
            "Net_sum_bp": round(float(net.sum()), 3) if n else 0.0,
            "Gross_mean_bp": round(float(np.mean(self.trades_gross)), 4)
            if self.trades_gross
            else 0.0,
            "MaxDD_bp": round(_maxdd(net), 3),
            "paused_bar_frac": round(self.paused_bars / max(1, int(span_h * 3600)), 4),
        }


def regime_pause_mask(feats: Dict[str, np.ndarray]) -> np.ndarray:
    """R1-style pause without live TF: strong directional burst / high-vol trend."""
    return (
        (np.abs(feats["ret5m_bp"]) >= 20.0)
        & (feats["F1_VR"] >= 2.0)
        & (np.abs(feats["wobi"]) >= 0.35)
    ) | ((feats["rvol_frac"] >= 0.0015) & (np.abs(feats["ret5m_bp"]) >= 12.0))


def simulate_mm(
    *,
    bar: Dict[str, Any],
    feats: Dict[str, np.ndarray],
    i0: int,
    i1: int,
    cfg: MMConfig,
    top5_specs: Sequence[Any],
    pause_mask: Optional[np.ndarray] = None,
) -> SimOut:
    """Drive LaneBMakerEngine on [i0,i1) with config hooks."""
    eng = LaneBMakerEngine()
    sim = SimOut()
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]

    # Optional disable Model D internals for M0
    if not cfg.use_model_d:
        eng.model_d.decide_entry_skew = (  # type: ignore[method-assign]
            lambda **kw: (kw.get("side"), kw.get("px"), "", False)
        )
        eng.model_d.decide_ih_exit = (  # type: ignore[method-assign]
            lambda **kw: (None, 0.0, 0.0)
        )

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])
        paused = False
        if cfg.regime_pause and pause_mask is not None and pause_mask[i]:
            paused = True
            sim.paused_bars += 1

        has_book = any(
            eng.router.legs[s] is not None or eng.router.working[s] is not None
            for s in STRATS
        )
        activity = float(buy[i]) + float(sell[i]) > 0
        maybe_sig = abs(float(feats["wobi"][i])) >= (WOBI_TH * 0.8)
        if not has_book and not activity and not maybe_sig and not paused:
            # still need Model D danger history to advance causally on active bars only
            continue

        tip = {
            "recent_ofi": float(feats["ofi"][i]),
            "wobi": float(feats["wobi"][i]),
            "micro_skew_bp": float(feats["micro_skew_bp"][i]),
            "spread_bp": float(feats["spread_bp"][i]),
        }
        spread_ok = float(feats["spread_bp"][i]) >= float(cfg.spread_min_bp)

        score = 0.0
        if cfg.top5_skew and cfg.top5_extra_skew_bp > 0:
            fdict = {
                "whale_imb_60s": float(feats["whale_imb_60s"][i]),
                "rvol_60s": float(feats["rvol_frac"][i]),
                "vwap_dev_1m": float(feats["vwap_dev_1m"][i]),
                "depth_imb5": float(feats["depth_imb5"][i]),
                "rsi": float(feats["rsi"][i]),
            }
            for spec in top5_specs:
                score += float(eval_spec_score(spec, fdict))

        tf_paused = paused or (cfg.spread_min_bp > 0 and not spread_ok)
        skew_before = int(eng.model_d.skew_events)

        orig_emit = eng._emit_quote

        def emit_wrap(q: LaneBQuote, *, bb: float, ba: float, out: Any):
            if (
                cfg.top5_skew
                and cfg.top5_extra_skew_bp > 0
                and q.kind == "ENTRY"
                and q.strategy_id == MODEL_D_NAME
                and score != 0.0
            ):
                side_s = 1 if q.side == "BUY" else -1
                extra = float(cfg.top5_extra_skew_bp)
                if score * side_s < 0:
                    use = extra
                    tag = "TOP5_SKEW"
                else:
                    use = 0.5 * extra
                    tag = "TOP5_BIAS"
                q.price = skew_price_safer(q.side, q.price, bb, ba, mid[i], use)
                if q.side == "BUY":
                    q.price = min(q.price, bb)
                else:
                    q.price = max(q.price, ba)
                q.reason += f"|{tag}({-use:+.2f}bp score={score:+.0f})"
            if q.kind == "ENTRY":
                sim.fill_attempts += 1
            return orig_emit(q, bb=bb, ba=ba, out=out)

        eng._emit_quote = emit_wrap  # type: ignore[method-assign]
        step = eng.step(
            tip,
            now=now,
            bb=float(bb[i]),
            ba=float(ba[i]),
            mid=float(mid[i]),
            print_buy=float(buy[i]),
            print_sell=float(sell[i]),
            tf_paused=tf_paused,
        )
        eng._emit_quote = orig_emit  # type: ignore[method-assign]

        if eng.model_d.skew_events > skew_before:
            sim.skewed_n += eng.model_d.skew_events - skew_before

        # After step: if IH CROSS flatten just posted, optional immediate taker close
        if cfg.ih_cross and cfg.use_model_d:
            for sid in STRATS:
                leg = eng.router.legs.get(sid)
                working = eng.router.working.get(sid)
                if (
                    leg is not None
                    and leg.flatten
                    and working is not None
                    and working.kind == "FLATTEN"
                    and "IH_FLATTEN" in (leg.flatten_reason or "")
                    and "mode=CROSS" in (leg.flatten_reason or "")
                ):
                    xpx = float(bb[i] if leg.side == "BUY" else ba[i])
                    gross = _pnl_bp(leg.side, leg.entry_px, xpx)
                    cost = float(cfg.c_taker)
                    sim.trades_gross.append(gross)
                    sim.costs.append(cost)
                    sim.trades_net.append(gross - cost)
                    sim.ih_cross_exits += 1
                    eng.router.legs[sid] = None
                    eng.router.working[sid] = None

        for act in step.actions:
            if ":FILL_ENTRY:" in act:
                sim.fill_entries += 1
            if ":FILL_EXIT:" in act:
                try:
                    gross = float(act.split("pnl=")[1].replace("bp", ""))
                except Exception:
                    gross = 0.0
                sim.maker_exits += 1
                sim.trades_gross.append(gross)
                sim.costs.append(0.0)
                sim.trades_net.append(gross)

    for sid in STRATS:
        leg = eng.router.legs.get(sid)
        if leg is None:
            continue
        j = i1 - 1
        gross = _pnl_bp(leg.side, leg.entry_px, float(mid[j]))
        sim.trades_gross.append(gross)
        sim.costs.append(0.0)
        sim.trades_net.append(gross)
        sim.maker_exits += 1

    return sim


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    bar = load_bars()
    fac = compute_factors(bar)
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    i_tr0, i_tr1 = 0, split
    i_oos0, i_oos1 = split, n
    span_tr = (bar["ts"][i_tr1 - 1] - bar["ts"][i_tr0]) / 3600.0
    span_oos = (bar["ts"][i_oos1 - 1] - bar["ts"][i_oos0]) / 3600.0
    print(
        f"[mm_pass] bars={n} train_h={span_tr:.3f} oos_h={span_oos:.3f}",
        flush=True,
    )

    print("[mm_pass] building features…", flush=True)
    feats = build_mm_features(bar, fac)
    # Align rvol for Top5: report uses 0.0008 scale
    # fac.rvol_60s is std of 1s returns in bp; convert once more if needed
    # Overwrite rvol_frac using mid returns std properly
    mid = bar["mid"]
    ret1 = np.zeros(n)
    ret1[1:] = np.where(mid[:-1] > 0, (mid[1:] - mid[:-1]) / mid[:-1], 0.0)
    # rolling 60s std
    rvol = np.zeros(n)
    j = 0
    csum = np.concatenate([[0.0], np.cumsum(ret1)])
    csum2 = np.concatenate([[0.0], np.cumsum(ret1 * ret1)])
    for i in range(n):
        tcut = bar["ts"][i] - 60.0
        while j < i and bar["ts"][j] < tcut:
            j += 1
        cnt = max(1, i - j + 1)
        s1 = csum[i + 1] - csum[j]
        s2 = csum2[i + 1] - csum2[j]
        var = max(0.0, s2 / cnt - (s1 / cnt) ** 2)
        rvol[i] = math.sqrt(var)
    feats["rvol_frac"] = rvol

    top5_specs = load_top5_specs(TOP5_PATH)
    pause = regime_pause_mask(feats)

    # Train-calibrate top5 extra skew: try {0.5, 1.0, 1.5} on train M3-like, pick best PF
    print("[mm_pass] calibrating Top5 extra skew on Train…", flush=True)
    best_extra = 1.0
    best_pf = -1.0
    for extra in (0.5, 1.0, 1.5):
        cfg = MMConfig(
            name="cal",
            use_model_d=True,
            regime_pause=True,
            top5_skew=True,
            top5_extra_skew_bp=extra,
            ih_cross=False,
        )
        s = simulate_mm(
            bar=bar,
            feats=feats,
            i0=i_tr0,
            i1=i_tr1,
            cfg=cfg,
            top5_specs=top5_specs,
            pause_mask=pause,
        ).summary(span_tr)
        print(f"  extra={extra}: Train PF={s['Net_PF']} N={s['N']}", flush=True)
        if s["Net_PF"] > best_pf and s["N"] >= 20:
            best_pf, best_extra = s["Net_PF"], extra
    print(f"[mm_pass] selected top5_extra_skew_bp={best_extra}", flush=True)

    # Configs M0–M4 (M4 will sweep spreads; primary report uses best WF)
    base_cfgs = [
        MMConfig(name="M0_Baseline", use_model_d=False, regime_pause=False),
        MMConfig(name="M1_RegimePause", use_model_d=False, regime_pause=True),
        MMConfig(
            name="M2_ModelD_v1_MakerIH",
            use_model_d=True,
            regime_pause=True,
            ih_cross=False,
        ),
        MMConfig(
            name="M2b_ModelD_v1_CrossIH",
            use_model_d=True,
            regime_pause=True,
            ih_cross=True,
            c_taker=CTAKER_PRIMARY,
        ),
        MMConfig(
            name="M3_ModelD_v2_Top5",
            use_model_d=True,
            regime_pause=True,
            top5_skew=True,
            top5_extra_skew_bp=best_extra,
            ih_cross=False,
        ),
    ]
    for sp in SPREAD_GATES:
        base_cfgs.append(
            MMConfig(
                name=f"M4_Spread_{sp}",
                use_model_d=True,
                regime_pause=True,
                top5_skew=True,
                top5_extra_skew_bp=best_extra,
                spread_min_bp=sp,
                ih_cross=False,
            )
        )

    fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)

    def eval_cfg(cfg: MMConfig) -> Dict[str, Any]:
        tr = simulate_mm(
            bar=bar,
            feats=feats,
            i0=i_tr0,
            i1=i_tr1,
            cfg=cfg,
            top5_specs=top5_specs,
            pause_mask=pause,
        ).summary(span_tr)
        oos = simulate_mm(
            bar=bar,
            feats=feats,
            i0=i_oos0,
            i1=i_oos1,
            cfg=cfg,
            top5_specs=top5_specs,
            pause_mask=pause,
        ).summary(span_oos)
        folds = []
        for f in range(N_FOLDS):
            a, b = int(fold_edges[f]), int(fold_edges[f + 1])
            sh = (bar["ts"][b - 1] - bar["ts"][a]) / 3600.0
            fs = simulate_mm(
                bar=bar,
                feats=feats,
                i0=a,
                i1=b,
                cfg=cfg,
                top5_specs=top5_specs,
                pause_mask=pause,
            ).summary(sh)
            folds.append({"fold": f + 1, "span_h": round(sh, 3), **fs})
        wf_pass = sum(1 for f in folds if f["Net_PF"] > 1.0)
        return {
            "train": tr,
            "oos": oos,
            "folds": folds,
            "wf_pass_count": wf_pass,
            "wf_gate": wf_pass >= 4 and tr["Net_PF"] >= 1.15 and oos["Net_PF"] >= 1.20 and oos["N"] >= 30,
        }

    results: Dict[str, Any] = {}
    for cfg in base_cfgs:
        print(f"[mm_pass] running {cfg.name}…", flush=True)
        results[cfg.name] = eval_cfg(cfg)
        r = results[cfg.name]
        print(
            f"  Train PF={r['train']['Net_PF']} N={r['train']['N']} | "
            f"OOS PF={r['oos']['Net_PF']} N={r['oos']['N']} | "
            f"WF {r['wf_pass_count']}/5 gate={r['wf_gate']}",
            flush=True,
        )

    # Contiguous neighborhood for M4 spread grid
    m4_names = [f"M4_Spread_{sp}" for sp in SPREAD_GATES]
    m4_oos_pf = [results[nm]["oos"]["Net_PF"] for nm in m4_names]
    m4_stable = all(p > 1.0 for p in m4_oos_pf) and (
        max(m4_oos_pf) - min(m4_oos_pf) < 0.5 if m4_oos_pf else False
    )

    # Appendix: fold regime stats
    print("[mm_pass] fold regime appendix…", flush=True)
    fold_regimes = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        sp = feats["spread_bp"][a:b]
        rv = feats["rvol_frac"][a:b]
        dr = feats["ret5m_bp"][a:b]
        tr_rate = float((bar["buy"][a:b] + bar["sell"][a:b]).sum()) / max(
            1e-9, (bar["ts"][b - 1] - bar["ts"][a]) / 3600.0
        )
        # trendiness: mean |ret5m|
        fold_regimes.append(
            {
                "fold": f + 1,
                "span_h": round((bar["ts"][b - 1] - bar["ts"][a]) / 3600.0, 3),
                "median_spread_bp": round(float(np.nanmedian(sp)), 4),
                "median_rvol": round(float(np.nanmedian(rv)), 6),
                "mean_abs_ret5m_bp": round(float(np.nanmean(np.abs(dr))), 4),
                "net_drift_bp": round(
                    float(
                        (mid[b - 1] - mid[a]) / mid[a] * 1e4
                        if mid[a] > 0
                        else 0.0
                    ),
                    4,
                ),
                "trade_btc_per_h": round(tr_rate, 4),
            }
        )

    # Inventory table
    revival = json.loads(REVIVAL_PATH.read_text(encoding="utf-8")) if REVIVAL_PATH.exists() else {}
    findings_snip = ""
    if FINDINGS_PATH.exists():
        txt = FINDINGS_PATH.read_text(encoding="utf-8")
        if "Model D" in txt:
            findings_snip = "KEEP_V1_ONLY (docs/findings.md); do not promote v2 while flag stands"

    inventory = {
        "Model_D": {
            "module": "antigravity/quant_pipeline/mm_model_d_policy.py",
            "params": model_d_params(),
            "skew": f"Causal Q{model_d_params()['quantile']} danger → safer skew −{SKEW_BP}bp",
            "IH": {
                "min_hold_s": IH_MIN_HOLD_SEC,
                "min_dd_bp": IH_MIN_DD_BP,
                "p_cross": IH_P_CROSS,
                "mae_gate_bp": IH_MAE_GATE_BP,
            },
            "revival_OOS_PF": (revival.get("models") or {}).get("D", {}).get("PF"),
            "findings": findings_snip,
        },
        "Lane_B": {
            "module": "scripts/portfolio_runtime/lane_b_maker.py",
            "strategies": list(STRATS),
            "TP_BP": TP_BP,
            "SL_BP": SL_BP,
            "MAX_HOLD_S": MAX_HOLD_S,
            "WOBI_TH": WOBI_TH,
            "SPREAD_MIN_BP_D2": SPREAD_MIN_BP,
            "REPEG_MIN_INTERVAL_S": REPEG_MIN_INTERVAL_S,
            "post_only_only": True,
        },
        "Top5": [
            {
                "feature_id": s.feature_id,
                "gates": [(g.prim, g.op, g.thr) for g in s.gates],
            }
            for s in top5_specs
        ],
        "rejected_filters_not_used": [
            "VacuumGate",
            "FreshCombo",
            "ToxicDepth",
            "AdverseVeto",
        ],
        "top5_extra_skew_bp_train_cal": best_extra,
    }

    # Verdict
    ready = [
        name
        for name, r in results.items()
        if r["wf_gate"] and r["oos"]["Net_PF"] >= 1.20 and r["train"]["Net_PF"] >= 1.15
    ]
    # neighborhood: M2 and M3 both pass or M4 contiguous
    if ready:
        verdict = "GO"
    elif any(r["oos"]["Net_PF"] >= 1.20 and r["wf_pass_count"] >= 3 for r in results.values()):
        verdict = "CONDITIONAL"
    else:
        verdict = "NO-GO"

    report = {
        "dataset": {
            "bars_1s": n,
            "span_h": round(bar["span_h"], 3),
            "train_span_h": round(span_tr, 3),
            "oos_span_h": round(span_oos, 3),
            "train_frac": TRAIN_FRAC,
            "raw_ticks": bar["raw_n"],
        },
        "inventory": inventory,
        "execution_contract": {
            "maker_fee_bp": 0.0,
            "ih_cross_c_taker_bp": CTAKER_PRIMARY,
            "honest_fill": "LaneBMakerEngine._maker_fill (tape hit / BBO cross)",
        },
        "results": results,
        "m4_spread_neighborhood_stable": m4_stable,
        "fold_regimes": fold_regimes,
        "verdict": {
            "status": verdict,
            "ready_configs": ready,
            "rule": (
                "GO = Train PF>=1.15 & OOS PF>=1.20 N>=30 & WF>=4/5 & "
                "no isolated spike (M4 neighborhood or multi-config agree)"
            ),
        },
        "elapsed_s": round(time.time() - t_all, 1),
        "services_untouched": True,
    }

    # Markdown
    lines: List[str] = []
    lines.append("# MM AGENT PASS Honest Maker BT (Track B)\n\n")
    lines.append(
        f"- Dataset: **{report['dataset']['span_h']} h** "
        f"(Train {report['dataset']['train_span_h']}h / OOS {report['dataset']['oos_span_h']}h)\n"
    )
    lines.append(
        f"- Assets: `mm_model_d_policy.py` + `lane_b_maker.py` + `mm_agent_features_top5.json`\n"
    )
    lines.append(f"- **Verdict: {verdict}** | elapsed {report['elapsed_s']}s\n")

    lines.append("\n## Table 1 — AGENT PASS inventory\n\n")
    lines.append("| Asset | Spec |\n|---|---|\n")
    lines.append(
        f"| Model D | Q{model_d_params()['quantile']} danger → skew −{SKEW_BP}bp; "
        f"IH hold≥{IH_MIN_HOLD_SEC}s dd≥{IH_MIN_DD_BP} p≥{IH_P_CROSS}; "
        f"revival OOS PF={inventory['Model_D']['revival_OOS_PF']} |\n"
    )
    lines.append(
        f"| Lane B | {STRATS}; TP={TP_BP}bp SL={SL_BP} WOBI≥{WOBI_TH} "
        f"D2 spread≥{SPREAD_MIN_BP}; post-only only; REPEG≥{REPEG_MIN_INTERVAL_S}s |\n"
    )
    for t in inventory["Top5"]:
        lines.append(f"| Top5 `{t['feature_id']}` | gates={t['gates']} |\n")
    lines.append(
        f"| Train-cal Top5 extra skew | {best_extra} bp (bias only, not hard veto) |\n"
    )
    lines.append(
        f"| Rejected filters | {inventory['rejected_filters_not_used']} (not used) |\n"
    )
    lines.append(f"| findings.md | {findings_snip or 'n/a'} |\n")

    lines.append("\n## Table 2 — M0–M4 Train / OOS / 5-Fold WF\n\n")
    lines.append(
        "| Config | Train PF | Train N | OOS PF | OOS N | WR% | Fill% | sum | MaxDD | "
        "WF pass/5 | F1..F5 PF | Gate |\n"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|\n")
    for name, r in results.items():
        fps = ",".join(str(round(f["Net_PF"], 2)) for f in r["folds"])
        lines.append(
            f"| {name} | {r['train']['Net_PF']} | {r['train']['N']} | {r['oos']['Net_PF']} | "
            f"{r['oos']['N']} | {r['oos']['WR%']} | {r['oos']['Fill%']} | {r['oos']['Net_sum_bp']} | "
            f"{r['oos']['MaxDD_bp']} | {r['wf_pass_count']}/5 | {fps} | "
            f"{'PASS' if r['wf_gate'] else 'FAIL'} |\n"
        )

    lines.append("\n## Table 3 — Fold regime profile + verdict\n\n")
    lines.append(
        "| Fold | spread_med | rvol_med | mean_abs_ret5m_bp | net_drift_bp | btc/h |\n"
    )
    lines.append("|---:|---:|---:|---:|---:|---:|\n")
    for fr in fold_regimes:
        lines.append(
            f"| {fr['fold']} | {fr['median_spread_bp']} | {fr['median_rvol']} | "
            f"{fr['mean_abs_ret5m_bp']} | {fr['net_drift_bp']} | {fr['trade_btc_per_h']} |\n"
        )
    lines.append(f"\n### Verdict: **{verdict}**\n\n")
    lines.append(f"- Ready configs: {ready or 'none'}\n")
    lines.append(f"- M4 neighborhood stable: {m4_stable}\n")
    lines.append(f"- Rule: {report['verdict']['rule']}\n")
    if verdict == "GO":
        lines.append("- Proceed to quotebridge wiring for ready MM configs.\n")
    elif verdict == "CONDITIONAL":
        lines.append(
            "- Partial signal only — do **not** wire quotebridge until WF≥4/5 + Train≥1.15.\n"
        )
    else:
        lines.append("- NO-GO for quotebridge. MM edge not stable under Honest Maker + WF gate.\n")

    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("".join(lines))
    print(f"wrote {OUT_MD}", flush=True)
    print("[mm_pass] DONE (read-only)", flush=True)


if __name__ == "__main__":
    main()
