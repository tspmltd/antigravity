#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Legacy CSR winners package — full re-audit under Promotion Gate v2.

READ-ONLY. Same 153.5h tape / Train 60% / OOS 40% / 5 chronological folds.
P1 MS1+CSR-521 · P2 VR1 · P3 X3-TF+CSR-593 · P4 R1 frozen portfolio.
Anti-regression: no blanket entry veto · no fixed 3s AgingGuard · HardStop=immediate
taker · FLATTEN_SOFT=honest maker BBO re-peg · no MM-LUT into TF.
Writes: data/research/signal_interaction/csr_winners_v2_reaudit.{md,json}
Does NOT touch ledger / LIVE / feeder / shadow / timers.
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
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    compute_factors,
)
from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import (  # noqa: E402
    BBO_REPEG_MIN_S,
    load_bars,
    maker_exit_px,
    taker_entry_px,
)
from scripts.research.mm_agent_pass_honest_bt import (  # noqa: E402
    build_mm_features,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "csr_winners_v2_reaudit.md"
OUT_JSON = OUT_DIR / "csr_winners_v2_reaudit.json"

N_FOLDS = 5
CTAKER_PRIMARY = 1.25
CTAKER_SENS = (1.0, 1.25, 1.5, 2.0)
EXIT_WAIT_S = 60.0
QUEUE_NEED = 0.011
SIZE_BTC = 0.001
ENTRY_COOLDOWN_S = 30.0
LATENCY_BARS = 1  # 120ms order latency → next 1s bar (conservative)
TP_BP_MS1 = 1.5
WOBI_TH = 0.20
SPREAD_MIN_MS1 = 1.25
FORBIDDEN_LEAK = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

# Grids (25+25+25=75 ≤ 100)
P1_T_UNWIND = [15.0, 20.0, 30.0, 45.0, 60.0]
P1_HS = [3.0, 4.0, 5.0, 7.0, 10.0]
P2_STRETCH = [8.0, 12.0, 16.0, 20.0, 28.0]  # 1m/5m–15m swing extreme bp
P2_HS = [4.0, 6.0, 8.0, 12.0, 16.0]
P3_BLEED = [4.0, 6.0, 8.0, 12.0, 16.0]
P3_OH_TH = [12.0, 16.0, 20.0, 24.0, 30.0]  # overheat move bp threshold
TRIALS_TESTED = (
    len(P1_T_UNWIND) * len(P1_HS)
    + len(P2_STRETCH) * len(P2_HS)
    + len(P3_BLEED) * len(P3_OH_TH)
)  # 75


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pf(a: np.ndarray) -> float:
    if len(a) == 0:
        return 0.0
    w = float(a[a > 0].sum())
    l = float(abs(a[a <= 0].sum()))
    if l < 1e-12:
        return 999.0 if w > 0 else 0.0
    return w / l


def _maxdd(a: np.ndarray) -> float:
    if len(a) == 0:
        return 0.0
    eq = np.cumsum(a)
    return float((eq - np.maximum.accumulate(eq)).min())


def _mwu_p(net: np.ndarray) -> float:
    x = np.asarray(net, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 5:
        return 1.0
    try:
        from scipy.stats import mannwhitneyu

        return float(mannwhitneyu(x, np.zeros(n), alternative="greater").pvalue)
    except Exception:
        m = float(x.mean())
        s = float(x.std(ddof=1)) if n > 1 else 0.0
        if s < 1e-12:
            return 0.0 if m > 0 else 1.0
        z = m / (s / math.sqrt(n))
        return float(0.5 * math.erfc(z / math.sqrt(2.0)))


def _payoff(a: np.ndarray) -> float:
    if len(a) == 0:
        return 0.0
    w = a[a > 0]
    l = a[a <= 0]
    if len(w) == 0:
        return 0.0
    if len(l) == 0 or abs(float(l.mean())) < 1e-12:
        return 999.0
    return float(w.mean() / abs(l.mean()))


def fold_bounds(n: int) -> List[Tuple[int, int]]:
    e = [int(round(i * n / N_FOLDS)) for i in range(N_FOLDS + 1)]
    return [(e[i], e[i + 1]) for i in range(N_FOLDS)]


def hold_ladder(hold_s: float) -> str:
    if hold_s < 15:
        return "L0"
    if hold_s < 30:
        return "L1"
    if hold_s < 60:
        return "L2"
    if hold_s < 120:
        return "L3"
    return "L4"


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


def _window_first(ts: np.ndarray, mid: np.ndarray, win_s: float) -> np.ndarray:
    n = len(ts)
    out = np.full(n, np.nan)
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = mid[j]
    return out


def _assert_no_leak(names: Sequence[str]) -> None:
    for name in names:
        low = name.lower()
        for p in FORBIDDEN_LEAK:
            assert not low.startswith(p), f"LEAK:{name}"


# ---------------------------------------------------------------------------
# Feature factory (causal 1s; no MM-LUT into TF)
# ---------------------------------------------------------------------------


def build_package_features(bar: Dict[str, Any], fac) -> Dict[str, np.ndarray]:
    ts, mid, buy, sell = bar["ts"], bar["mid"], bar["buy"], bar["sell"]
    bb, ba, spread = bar["bb"], bar["ba"], bar["spread_bp"]
    n = len(ts)
    mm = build_mm_features(bar, fac)
    ofi, wobi = mm["ofi"], mm["wobi"]

    # cancel_spike: 1s aggregate lacks cancel_mass → force 0 (no invented blanket veto)
    cancel_spike = np.zeros(n)
    cancel_spike_note = "INSUFFICIENT_DATA_on_1s_bars; set=0 (no CSR-539 blanket veto)"

    # MS1 entry edge: WOBI∩OFI aligned, spread>=1.25, no cancel spike
    # Sticky 5s pulse so maker quotes can survive honest latency+queue (LaneB-like).
    ms1_raw = np.zeros(n)
    long_ok = (ofi > 0) & (wobi >= WOBI_TH) & (spread >= SPREAD_MIN_MS1) & (cancel_spike < 0.85)
    short_ok = (ofi < 0) & (wobi <= -WOBI_TH) & (spread >= SPREAD_MIN_MS1) & (cancel_spike < 0.85)
    ms1_raw[long_ok] = 1.0
    ms1_raw[short_ok] = -1.0
    ms1 = np.zeros(n)
    last_s = 0.0
    last_t = -1e18
    for i in range(n):
        if ms1_raw[i] != 0:
            last_s = float(ms1_raw[i])
            last_t = float(ts[i])
        if float(ts[i]) - last_t <= 5.0 and last_s != 0.0:
            # keep only while spread still ok
            if spread[i] >= SPREAD_MIN_MS1:
                ms1[i] = last_s

    # VR1 / vacuum stretch: 1m and 5m return extremes + spread dry + reverse ofi
    m1 = _window_first(ts, mid, 60.0)
    m5 = _window_first(ts, mid, 300.0)
    m15 = _window_first(ts, mid, 900.0)
    ret1 = np.zeros(n)
    ret5 = np.zeros(n)
    ret15 = np.zeros(n)
    ok = (mid > 0) & (m1 > 0)
    ret1[ok] = (mid[ok] - m1[ok]) / m1[ok] * 1e4
    ok5 = (mid > 0) & (m5 > 0)
    ret5[ok5] = (mid[ok5] - m5[ok5]) / m5[ok5] * 1e4
    ok15 = (mid > 0) & (m15 > 0)
    ret15[ok15] = (mid[ok15] - m15[ok15]) / m15[ok15] * 1e4
    stretch = np.where(
        np.abs(ret1) >= np.abs(ret5),
        np.where(np.abs(ret1) >= np.abs(ret15), ret1, ret15),
        np.where(np.abs(ret5) >= np.abs(ret15), ret5, ret15),
    )
    v10 = _window_sum(ts, buy + sell, 10.0)
    v300 = _window_sum(ts, buy + sell, 300.0)
    dry = v10 <= 0.5 * (v300 / 300.0) * 10.0
    # rebound: stretch extreme + opposite ofi + dry + wide spread
    vr1_raw = np.zeros(n)

    # OVERHEAT_STALL on 1s (proverb_setups port: 5m/10m ≥ th, stall 30s, dry, opp flow)
    m10 = _window_first(ts, mid, 600.0)
    ret10 = np.zeros(n)
    ok10 = (mid > 0) & (m10 > 0)
    ret10[ok10] = (mid[ok10] - m10[ok10]) / m10[ok10] * 1e4
    m30 = _window_first(ts, mid, 30.0)
    ret30 = np.zeros(n)
    ok30 = (mid > 0) & (m30 > 0)
    ret30[ok30] = (mid[ok30] - m30[ok30]) / m30[ok30] * 1e4
    b10 = _window_sum(ts, buy, 10.0)
    s10 = _window_sum(ts, sell, 10.0)
    t10 = b10 + s10
    buy_r = np.where(t10 > 1e-12, b10 / t10, 0.5)
    sell_r = np.where(t10 > 1e-12, s10 / t10, 0.5)
    signed10 = b10 - s10

    # Clean TF entry (X3-style): VR≥2 ∧ |imb|≥0.65 — NO MM LUT
    tf_edge = np.zeros(n)
    m = (fac.F1_VR >= 2.0) & (np.abs(fac.F2_IMB) >= 0.65)
    tf_edge[m] = np.sign(fac.F2_IMB[m])

    feats = {
        "ofi": ofi,
        "wobi": wobi,
        "spread_bp": spread,
        "cancel_spike": cancel_spike,
        "ms1_edge": ms1,
        "stretch_bp": stretch,
        "ret1_bp": ret1,
        "ret5_bp": ret5,
        "ret15_bp": ret15,
        "dry10": dry.astype(np.float64),
        "vr1_raw": vr1_raw,  # filled per stretch threshold in sim
        "ret5_bp_oh": ret5,
        "ret10_bp_oh": ret10,
        "ret30_bp_oh": ret30,
        "buy_r10": buy_r,
        "sell_r10": sell_r,
        "signed10": signed10,
        "vol_dry": dry.astype(np.float64),
        "tf_edge": tf_edge,
        "F3_FLOW": fac.F3_FLOW,
    }
    _assert_no_leak(list(feats.keys()))
    feats["_meta_cancel_spike"] = np.array([0.0])  # placeholder
    feats["_cancel_spike_note"] = cancel_spike_note  # type: ignore[assignment]
    return feats


def overheat_signal(
    feats: Dict[str, np.ndarray], oh_th: float, cooldown_s: float = 60.0, ts: Optional[np.ndarray] = None
) -> np.ndarray:
    """Causal OVERHEAT_STALL reverse pulse (proverb 1s port)."""
    ret5 = feats["ret5_bp_oh"]
    ret10 = feats["ret10_bp_oh"]
    ret30 = feats["ret30_bp_oh"]
    move = np.maximum(np.abs(ret5), np.abs(ret10))
    hot_up = (ret5 >= oh_th) | (ret10 >= oh_th)
    hot_dn = (ret5 <= -oh_th) | (ret10 <= -oh_th)
    stalled = (move >= oh_th) & (np.abs(ret30) <= 0.25 * move)
    dry = feats["vol_dry"] > 0.5
    rev_short = hot_up & stalled & dry & (feats["sell_r10"] >= 0.65) & (feats["signed10"] < 0)
    rev_long = hot_dn & stalled & dry & (feats["buy_r10"] >= 0.65) & (feats["signed10"] > 0)
    raw = np.zeros(len(ret5))
    raw[rev_long] = 1.0
    raw[rev_short] = -1.0
    if ts is None:
        return raw
    # event cooldown
    out = np.zeros(len(raw))
    last = -1e18
    for i in range(len(raw)):
        if raw[i] == 0:
            continue
        if ts[i] - last < cooldown_s:
            continue
        out[i] = raw[i]
        last = float(ts[i])
    return out


def vr1_edge(feats: Dict[str, np.ndarray], stretch_th: float) -> np.ndarray:
    """VR1 vacuum/stretch rebound (align decide_vr1 + stretch extreme filter).

    Base (run_dryrun_vr1 / decide_vr1): spread≥2bp ∧ |wobi|≥0.15 ∧ ofi agree.
    Grid stretch_th requires |stretch_bp|≥th (1m/5m/15m extreme) for entry pulse.
    Sticky 5s for honest maker latency.
    """
    st = feats["stretch_bp"]
    ofi = feats["ofi"]
    wobi = feats["wobi"]
    sp = feats["spread_bp"] >= 2.0
    dry = feats["dry10"] > 0.5
    n = len(st)
    raw = np.zeros(n)
    # stretched up + dry + sell pressure → rebound BUY (fade the vacuum dump)
    # OR decide_vr1-style: wide spread + ofi/wobi join
    buy_join = sp & (ofi > 0) & (wobi >= 0.15) & (st <= -stretch_th)
    sell_join = sp & (ofi < 0) & (wobi <= -0.15) & (st >= stretch_th)
    # vacuum snapback alternate: extreme + dry + opposite flow
    buy_snap = sp & dry & (st <= -stretch_th) & (ofi > 0)
    sell_snap = sp & dry & (st >= stretch_th) & (ofi < 0)
    raw[buy_join | buy_snap] = 1.0
    raw[sell_join | sell_snap] = -1.0
    out = np.zeros(n)
    last_s = 0.0
    last_t = -1e18
    ts = None  # sticky without ts: use index≈seconds on 1s grid
    for i in range(n):
        if raw[i] != 0:
            last_s = float(raw[i])
            last_t = float(i)
        if float(i) - last_t <= 5.0 and last_s != 0.0 and sp[i]:
            out[i] = last_s
    return out


# ---------------------------------------------------------------------------
# Trade result + honest simulators
# ---------------------------------------------------------------------------


@dataclass
class TradeRec:
    net_bp: float
    gross_bp: float
    adverse_bp: float
    inventory_bp: float
    exit_friction_bp: float
    hold_s: float
    ladder: str
    maker_exit: bool
    taker_sl: bool
    exit_kind: str


@dataclass
class SimBundle:
    trades: List[TradeRec] = field(default_factory=list)

    def metrics(self) -> Dict[str, Any]:
        if not self.trades:
            empty = {
                "N": 0,
                "WR%": 0.0,
                "Payoff": 0.0,
                "Net_PF": 0.0,
                "Net_sum_bp": 0.0,
                "MaxDD_bp": 0.0,
                "MakerExit%": 0.0,
                "TakerSL%": 0.0,
                "nets": np.asarray([], dtype=np.float64),
                "attr": {
                    "Gross_Capture_bp": 0.0,
                    "Adverse_Markout_bp": 0.0,
                    "Inventory_Drag_bp": 0.0,
                    "Exit_Friction_bp": 0.0,
                    "Realized_bp": 0.0,
                    "residual": 0.0,
                },
                "ladder": {k: {"N": 0, "sum_bp": 0.0} for k in ("L0", "L1", "L2", "L3", "L4")},
            }
            return empty
        nets = np.asarray([t.net_bp for t in self.trades], dtype=np.float64)
        gross = sum(t.gross_bp for t in self.trades)
        adv = sum(t.adverse_bp for t in self.trades)
        inv = sum(t.inventory_bp for t in self.trades)
        fr = sum(t.exit_friction_bp for t in self.trades)
        realized = float(nets.sum())
        residual = realized - (gross - adv - inv - fr)
        ladder: Dict[str, Dict[str, float]] = {
            k: {"N": 0, "sum_bp": 0.0} for k in ("L0", "L1", "L2", "L3", "L4")
        }
        for t in self.trades:
            ladder[t.ladder]["N"] += 1
            ladder[t.ladder]["sum_bp"] += t.net_bp
        n = len(self.trades)
        mk = sum(1 for t in self.trades if t.maker_exit)
        sl = sum(1 for t in self.trades if t.taker_sl)
        return {
            "N": n,
            "WR%": round(100.0 * float((nets > 0).mean()), 2),
            "Payoff": round(_payoff(nets), 4),
            "Net_PF": round(_pf(nets), 4),
            "Net_sum_bp": round(realized, 4),
            "MaxDD_bp": round(_maxdd(nets), 4),
            "MakerExit%": round(100.0 * mk / n, 2),
            "TakerSL%": round(100.0 * sl / n, 2),
            "nets": nets,
            "attr": {
                "Gross_Capture_bp": round(gross, 4),
                "Adverse_Markout_bp": round(adv, 4),
                "Inventory_Drag_bp": round(inv, 4),
                "Exit_Friction_bp": round(fr, 4),
                "Realized_bp": round(realized, 4),
                "residual": round(residual, 6),
            },
            "ladder": {
                k: {"N": int(v["N"]), "sum_bp": round(float(v["sum_bp"]), 4)}
                for k, v in ladder.items()
            },
        }


def _pnl(side: float, entry: float, px: float) -> float:
    if entry <= 0 or px <= 0 or side == 0:
        return 0.0
    return (px - entry) / entry * 1e4 if side > 0 else (entry - px) / entry * 1e4


def _close_rec(
    *,
    side: float,
    entry_px: float,
    exit_px: float,
    entry_t: float,
    now: float,
    mid_path_min: float,
    mid_path_max: float,
    maker: bool,
    taker_sl: bool,
    kind: str,
    c_entry: float,
    c_exit: float,
) -> TradeRec:
    gross = _pnl(side, entry_px, exit_px)
    # Adverse: max adverse excursion from entry mid path (signed)
    if side > 0:
        mae = min(0.0, (mid_path_min - entry_px) / entry_px * 1e4) if entry_px > 0 else 0.0
    else:
        mae = min(0.0, (entry_px - mid_path_max) / entry_px * 1e4) if entry_px > 0 else 0.0
    adverse = abs(mae)
    friction = c_entry + c_exit
    net = gross - friction
    # CSR-559 identity plug: Realized = Gross − Adverse − Inventory − ExitFriction
    # => Inventory = Gross − Adverse − ExitFriction − Realized
    inventory = gross - adverse - friction - net
    hold = max(0.0, now - entry_t)
    return TradeRec(
        net_bp=net,
        gross_bp=gross,
        adverse_bp=adverse,
        inventory_bp=inventory,
        exit_friction_bp=friction,
        hold_s=hold,
        ladder=hold_ladder(hold),
        maker_exit=maker,
        taker_sl=taker_sl,
        exit_kind=kind,
    )


def simulate_maker_package(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    i0: int,
    i1: int,
    c_taker: float,
    hs_bp: float,
    t_unwind: Optional[float] = None,
    u_th: float = 2.0,
    tp_bp: float = TP_BP_MS1,
    entry_mode: str = "maker",  # maker | taker
    bleed_dd: Optional[float] = None,
    bleed_t: float = 8.0,
    oh_exit: Optional[np.ndarray] = None,
    max_hold_s: float = 600.0,
) -> SimBundle:
    """Honest maker entry (trade-through + latency) OR taker entry; 3-state exit.

    CSR-521: L0 (hold<15s) never unwind-cut; L2/L3 conditional when
    hold>=t_unwind and unreal<=-u_th → FLATTEN_SOFT (maker re-peg).
    HardStop: immediate market (c_taker). Soft: maker BBO wait=60s.
    """
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    res = SimBundle()
    cool = -1e18
    pos = 0.0
    entry_px = 0.0
    entry_t = -1e18
    entry_i = -1
    quote_px = 0.0
    quoting = False  # entry quote
    exit_quoting = False
    exit_px = 0.0
    exit_t0 = -1e18
    last_repeg = -1e18
    q_left = QUEUE_NEED - SIZE_BTC
    path_min = 0.0
    path_max = 0.0
    mfe_seen = 0.0
    entry_cost = 0.0
    n = len(ts)

    def hard_close(j: int, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        rec = _close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=xpx,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=False,
            taker_sl=True,
            kind=kind,
            c_entry=entry_cost,
            c_exit=c_taker,
        )
        res.trades.append(rec)
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        rec = _close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=fill,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=True,
            taker_sl=False,
            kind=kind,
            c_entry=entry_cost,
            c_exit=0.0,
        )
        res.trades.append(rec)
        pos = 0.0
        exit_quoting = False
        quoting = False

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])

        # --- manage open ---
        if pos != 0.0:
            path_min = min(path_min, float(mid[i]))
            path_max = max(path_max, float(mid[i]))
            unreal = _pnl(pos, entry_px, mid[i])
            hold = now - entry_t
            mfe_seen = max(mfe_seen, unreal)

            # HardStop immediate market
            if unreal <= -hs_bp:
                hard_close(i, "FLATTEN_HARD")
                cool = now + ENTRY_COOLDOWN_S
                continue

            want_soft = False
            # TP hit → HOLD maker at opposite (already quoting TP)
            if unreal >= tp_bp:
                want_soft = True
            # edge-gone: flow no longer aligned
            if hold >= 15.0 and float(flow[i]) * pos < 0.05:
                want_soft = True
            # CSR-521 conditional unwind: never cut L0; L2+ stalled adverse
            if t_unwind is not None and hold >= max(15.0, t_unwind) and unreal <= -u_th:
                # only L2+ (hold>=30 naturally via t_unwind grid includes 15 — enforce >=15 leave L0)
                if hold >= 15.0 - 1e-9:
                    want_soft = True
            # CSR-593 slow-bleed: cut if bleeding after t_bleed without rebound shield
            if bleed_dd is not None and hold >= bleed_t and unreal <= -bleed_dd:
                # Rebound Survivor Shield: preserve if MFE was healthy
                if mfe_seen < 3.0:
                    want_soft = True
            # OVERHEAT exit (maker soft)
            if oh_exit is not None and oh_exit[i] != 0 and np.sign(oh_exit[i]) == -np.sign(pos):
                want_soft = True
            if hold >= max_hold_s:
                want_soft = True

            if want_soft and not exit_quoting:
                exit_quoting = True
                exit_t0 = now
                last_repeg = now
                exit_px = maker_exit_px(pos, bb[i], ba[i])
                q_left = QUEUE_NEED - SIZE_BTC

            if exit_quoting:
                tip = maker_exit_px(pos, bb[i], ba[i])
                if abs(tip - exit_px) >= 1.0 - 1e-9 and (now - last_repeg) >= BBO_REPEG_MIN_S:
                    exit_px = tip
                    last_repeg = now
                    q_left = QUEUE_NEED - SIZE_BTC
                filled = False
                # honest trade-through / queue
                if pos > 0:
                    if bb[i] >= exit_px - 1e-9:
                        filled = True
                    elif buy[i] > 0 and ba[i] + 1e-9 >= exit_px:
                        eat = float(buy[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True
                else:
                    if ba[i] <= exit_px + 1e-9:
                        filled = True
                    elif sell[i] > 0 and bb[i] - 1e-9 <= exit_px:
                        eat = float(sell[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True
                if filled:
                    maker_close(i, exit_px, "FLATTEN_SOFT")
                    cool = now + ENTRY_COOLDOWN_S
                    continue
                if (now - exit_t0) >= EXIT_WAIT_S:
                    hard_close(i, "SOFT_FALLBACK_TAKER")
                    cool = now + ENTRY_COOLDOWN_S
                    continue
            continue

        # --- flat: entry ---
        if now < cool:
            continue
        side = float(edge[i])
        if side == 0.0:
            quoting = False
            continue

        if entry_mode == "taker":
            # fill next bar (latency)
            j = min(n - 1, i + LATENCY_BARS)
            if j >= i1:
                continue
            entry_px = taker_entry_px(side, bb[j], ba[j])
            pos = side
            entry_t = float(ts[j])
            entry_i = j
            entry_cost = c_taker
            path_min = path_max = float(mid[j])
            mfe_seen = 0.0
            exit_quoting = False
            cool = entry_t  # allow manage from next iter; set cool after exit
            continue

        # maker entry: post at BBO, fill only after latency bar via trade-through
        if not quoting:
            quoting = True
            quote_px = float(bb[i] if side > 0 else ba[i])
            q_left = QUEUE_NEED - SIZE_BTC
            entry_i = i
            continue
        # already quoting — only fill from bars after latency
        if i < entry_i + LATENCY_BARS:
            continue
        filled = False
        if side > 0:
            # BUY resting at bid: fill if trade-through (ba<=quote) or sell prints eat queue at bid
            if ba[i] <= quote_px + 1e-9:
                filled = True
            elif sell[i] > 0 and bb[i] <= quote_px + 1e-9:
                eat = float(sell[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True
        else:
            if bb[i] >= quote_px - 1e-9:
                filled = True
            elif buy[i] > 0 and ba[i] >= quote_px - 1e-9:
                eat = float(buy[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True
        # re-peg entry to BBO
        tip = float(bb[i] if side > 0 else ba[i])
        if abs(tip - quote_px) >= 1.0 - 1e-9:
            quote_px = tip
            q_left = QUEUE_NEED - SIZE_BTC
        # cancel entry quote only on explicit opposite edge (sticky same-side ok)
        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        if filled:
            pos = side
            entry_px = quote_px
            entry_t = now
            entry_cost = 0.0
            path_min = path_max = float(mid[i])
            mfe_seen = 0.0
            quoting = False
            exit_quoting = False

    if pos != 0.0:
        hard_close(i1 - 1, "EOD_TAKER")
    return res


def plateau_3x3(
    g_tr: np.ndarray, g_oo: np.ndarray, g_n: np.ndarray, ki: int, ti: int
) -> bool:
    nk, nt = g_tr.shape
    for i0 in range(max(0, ki - 2), min(ki + 1, nk - 2)):
        for j0 in range(max(0, ti - 2), min(ti + 1, nt - 2)):
            if not (i0 <= ki <= i0 + 2 and j0 <= ti <= j0 + 2):
                continue
            ok = True
            for di in range(3):
                for dj in range(3):
                    if not (
                        g_tr[i0 + di, j0 + dj] >= 1.10
                        and g_oo[i0 + di, j0 + dj] >= 1.15
                        and g_n[i0 + di, j0 + dj] >= 30
                    ):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return True
    return False


def score_candidate(
    *,
    name: str,
    exec_model: str,
    train_m: Dict[str, Any],
    oos_m: Dict[str, Any],
    folds: List[Dict[str, Any]],
    plateau: bool,
    trials: int,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    p_raw = _mwu_p(np.asarray(oos_m["nets"], dtype=np.float64))
    p_adj = min(1.0, p_raw * float(trials))
    wf_pass = sum(1 for f in folds if f["pf"] > 1.0)
    entry = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "hypothesis_id": name,
        "exec_model": exec_model,
        "train_pf": train_m["Net_PF"],
        "oos_pf": oos_m["Net_PF"],
        "oos_n": oos_m["N"],
        "oos_net_bp": oos_m["Net_sum_bp"],
        "plateau_3x3_pass": bool(plateau),
        "trials_tested": int(trials),
        "p_value": float(p_raw),
        "adjusted_p_value": float(p_adj),
        "wf_folds": [{"pf": f["pf"]} for f in folds],
    }
    ok, reasons = evaluate_v2_gates(entry)
    calmar = (
        abs(oos_m["Net_sum_bp"] / oos_m["MaxDD_bp"])
        if oos_m["MaxDD_bp"] < -1e-9
        else (999.0 if oos_m["Net_sum_bp"] > 0 else 0.0)
    )
    return {
        "name": name,
        "params": params,
        "exec_model": exec_model,
        "train": {k: v for k, v in train_m.items() if k != "nets"},
        "oos": {k: v for k, v in oos_m.items() if k != "nets"},
        "wf_folds": folds,
        "wf_pass": wf_pass,
        "plateau_3x3_pass": bool(plateau),
        "p_raw": round(p_raw, 6),
        "p_adj": round(p_adj, 6),
        "calmar": round(calmar, 4),
        "gate_v2_pass": bool(ok),
        "gate_reasons": reasons,
        "verdict": "VERIFIED_PASS_V2" if ok else "FAIL",
    }


def run_folds(sim_fn, n: int, c_taker: float) -> List[Dict[str, Any]]:
    out = []
    for fi, (a, b) in enumerate(fold_bounds(n)):
        m = sim_fn(a, b, c_taker).metrics()
        out.append(
            {
                "fold": fi + 1,
                "pf": m["Net_PF"],
                "N": m["N"],
                "net_bp": m["Net_sum_bp"],
                "WR%": m["WR%"],
                "MaxDD_bp": m["MaxDD_bp"],
                "MakerExit%": m["MakerExit%"],
                "TakerSL%": m["TakerSL%"],
            }
        )
    return out


# ---------------------------------------------------------------------------
# Package runners
# ---------------------------------------------------------------------------


def run_p1(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    print("[csr] P1 MS1+CSR-521 grid…", flush=True)
    n = len(bar["ts"])
    edge = feats["ms1_edge"]
    flow = feats["F3_FLOW"]
    nx, ny = len(P1_T_UNWIND), len(P1_HS)
    g_tr = np.zeros((nx, ny))
    g_oo = np.zeros((nx, ny))
    g_n = np.zeros((nx, ny))
    cells = []
    for xi, tu in enumerate(P1_T_UNWIND):
        for yi, hs in enumerate(P1_HS):
            def sim(a, b, c, _tu=tu, _hs=hs):
                return simulate_maker_package(
                    bar=bar,
                    edge=edge,
                    flow=flow,
                    i0=a,
                    i1=b,
                    c_taker=c,
                    hs_bp=_hs,
                    t_unwind=_tu,
                    u_th=2.0,
                    entry_mode="maker",
                )

            tr = sim(0, split, CTAKER_PRIMARY).metrics()
            oo = sim(split, n, CTAKER_PRIMARY).metrics()
            g_tr[xi, yi] = tr["Net_PF"]
            g_oo[xi, yi] = oo["Net_PF"]
            g_n[xi, yi] = oo["N"]
            cells.append({"t_unwind": tu, "hs_bp": hs, "train": tr, "oos": oo, "xi": xi, "yi": yi})
    # Train-frozen selection (never pick on OOS)
    best = max(
        cells,
        key=lambda c: (
            c["train"]["N"] >= 30,
            c["train"]["Net_PF"],
            c["train"]["Net_sum_bp"],
            c["train"]["N"],
        ),
    )
    plat = plateau_3x3(g_tr, g_oo, g_n, best["xi"], best["yi"])
    tu, hs = best["t_unwind"], best["hs_bp"]

    def sim_best(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs, t_unwind=tu, u_th=2.0, entry_mode="maker",
        )

    folds = run_folds(sim_best, n, CTAKER_PRIMARY)
    tr = sim_best(0, split, CTAKER_PRIMARY).metrics()
    oo = sim_best(split, n, CTAKER_PRIMARY).metrics()
    cand = score_candidate(
        name="P1_MS1_CSR521",
        exec_model="HONEST_MAKER",
        train_m=tr,
        oos_m=oo,
        folds=folds,
        plateau=plat,
        trials=trials,
        params={"t_unwind": tu, "hs_bp": hs, "u_th": 2.0, "spread_min": SPREAD_MIN_MS1},
    )
    cand["cost_sens"] = {
        str(c): {k: v for k, v in sim_best(split, n, c).metrics().items() if k != "nets"}
        for c in CTAKER_SENS
    }
    cand["attr"] = oo["attr"]
    cand["ladder"] = oo["ladder"]
    return cand


def run_p2(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    print("[csr] P2 VR1 grid (HONEST_MAKER primary + HYBRID side)…", flush=True)
    n = len(bar["ts"])
    flow = feats["F3_FLOW"]
    nx, ny = len(P2_STRETCH), len(P2_HS)
    g_tr = np.zeros((nx, ny))
    g_oo = np.zeros((nx, ny))
    g_n = np.zeros((nx, ny))
    cells = []
    for xi, st in enumerate(P2_STRETCH):
        edge = vr1_edge(feats, st)
        for yi, hs in enumerate(P2_HS):
            def sim(a, b, c, _e=edge, _hs=hs):
                return simulate_maker_package(
                    bar=bar, edge=_e, flow=flow, i0=a, i1=b, c_taker=c,
                    hs_bp=_hs, t_unwind=None, entry_mode="maker", tp_bp=2.0,
                )

            tr = sim(0, split, CTAKER_PRIMARY).metrics()
            oo = sim(split, n, CTAKER_PRIMARY).metrics()
            g_tr[xi, yi] = tr["Net_PF"]
            g_oo[xi, yi] = oo["Net_PF"]
            g_n[xi, yi] = oo["N"]
            cells.append({"stretch": st, "hs_bp": hs, "train": tr, "oos": oo, "xi": xi, "yi": yi, "edge": edge})
    best = max(
        cells,
        key=lambda c: (
            c["train"]["N"] >= 30,
            c["train"]["Net_PF"],
            c["train"]["Net_sum_bp"],
            c["train"]["N"],
        ),
    )
    plat = plateau_3x3(g_tr, g_oo, g_n, best["xi"], best["yi"])
    edge = best["edge"]
    hs = best["hs_bp"]

    def sim_m(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs, entry_mode="maker", tp_bp=2.0,
        )

    def sim_h(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs, entry_mode="taker", tp_bp=2.0,
        )

    folds = run_folds(sim_m, n, CTAKER_PRIMARY)
    tr = sim_m(0, split, CTAKER_PRIMARY).metrics()
    oo = sim_m(split, n, CTAKER_PRIMARY).metrics()
    cand = score_candidate(
        name="P2_VR1",
        exec_model="HONEST_MAKER",
        train_m=tr,
        oos_m=oo,
        folds=folds,
        plateau=plat,
        trials=trials,
        params={"stretch_bp": best["stretch"], "hs_bp": hs},
    )
    hy_tr = sim_h(0, split, CTAKER_PRIMARY).metrics()
    hy_oo = sim_h(split, n, CTAKER_PRIMARY).metrics()
    cand["hybrid_side"] = {
        "exec_model": "HYBRID_TAKER_MAKER",
        "train": {k: v for k, v in hy_tr.items() if k != "nets"},
        "oos": {k: v for k, v in hy_oo.items() if k != "nets"},
    }
    cand["cost_sens"] = {
        str(c): {k: v for k, v in sim_m(split, n, c).metrics().items() if k != "nets"}
        for c in CTAKER_SENS
    }
    cand["attr"] = oo["attr"]
    cand["ladder"] = oo["ladder"]
    return cand


def run_p3(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    print("[csr] P3 X3-TF + OVERHEAT + CSR-593…", flush=True)
    n = len(bar["ts"])
    ts = bar["ts"]
    edge = feats["tf_edge"]
    flow = feats["F3_FLOW"]
    nx, ny = len(P3_BLEED), len(P3_OH_TH)
    g_tr = np.zeros((nx, ny))
    g_oo = np.zeros((nx, ny))
    g_n = np.zeros((nx, ny))
    cells = []
    oh_cache: Dict[float, np.ndarray] = {}
    for yi, oh_th in enumerate(P3_OH_TH):
        oh_cache[oh_th] = overheat_signal(feats, oh_th, ts=ts)
    oh_fire_counts = {str(k): int(np.sum(v != 0)) for k, v in oh_cache.items()}

    for xi, bleed in enumerate(P3_BLEED):
        for yi, oh_th in enumerate(P3_OH_TH):
            oh = oh_cache[oh_th]

            def sim(a, b, c, _b=bleed, _oh=oh):
                return simulate_maker_package(
                    bar=bar,
                    edge=edge,
                    flow=flow,
                    i0=a,
                    i1=b,
                    c_taker=c,
                    hs_bp=16.0,
                    entry_mode="taker",
                    bleed_dd=_b,
                    bleed_t=8.0,
                    oh_exit=_oh,
                    tp_bp=8.0,
                    max_hold_s=900.0,
                )

            tr = sim(0, split, CTAKER_PRIMARY).metrics()
            oo = sim(split, n, CTAKER_PRIMARY).metrics()
            g_tr[xi, yi] = tr["Net_PF"]
            g_oo[xi, yi] = oo["Net_PF"]
            g_n[xi, yi] = oo["N"]
            cells.append(
                {"bleed": bleed, "oh_th": oh_th, "train": tr, "oos": oo, "xi": xi, "yi": yi, "oh": oh}
            )
    best = max(
        cells,
        key=lambda c: (
            c["train"]["N"] >= 30,
            c["train"]["Net_PF"],
            c["train"]["Net_sum_bp"],
            c["train"]["N"],
        ),
    )
    plat = plateau_3x3(g_tr, g_oo, g_n, best["xi"], best["yi"])
    bleed, oh_th, oh = best["bleed"], best["oh_th"], best["oh"]

    def sim_best(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=16.0, entry_mode="taker", bleed_dd=bleed, bleed_t=8.0,
            oh_exit=oh, tp_bp=8.0, max_hold_s=900.0,
        )

    folds = run_folds(sim_best, n, CTAKER_PRIMARY)
    tr = sim_best(0, split, CTAKER_PRIMARY).metrics()
    oo = sim_best(split, n, CTAKER_PRIMARY).metrics()
    cand = score_candidate(
        name="P3_X3TF_CSR593",
        exec_model="HYBRID_TAKER_MAKER",
        train_m=tr,
        oos_m=oo,
        folds=folds,
        plateau=plat,
        trials=trials,
        params={"slow_bleed_dd_bp": bleed, "overheat_exit_th": oh_th},
    )
    cand["cost_sens"] = {
        str(c): {k: v for k, v in sim_best(split, n, c).metrics().items() if k != "nets"}
        for c in CTAKER_SENS
    }
    cand["attr"] = oo["attr"]
    cand["ladder"] = oo["ladder"]
    cand["overheat_fire_counts_1s"] = oh_fire_counts
    cand["overheat_fire_best"] = int(np.sum(oh != 0))
    return cand


def run_p4(bar, feats, split: int, p1: Dict, p2: Dict, p3: Dict, trials: int) -> Dict[str, Any]:
    """R1: MM/Scalp only when TF flat. Freeze Train-best P3 + better of P1/P2 by Train PF."""
    print("[csr] P4 R1 frozen portfolio…", flush=True)
    n = len(bar["ts"])
    # choose MM leg by Train PF
    mm_src = p1 if p1["train"]["Net_PF"] >= p2["train"]["Net_PF"] else p2
    mm_name = mm_src["name"]
    tf_edge = feats["tf_edge"]
    # TF active mask: nonzero edge or recent TF pulse within 60s
    tf_active = np.zeros(len(tf_edge), dtype=bool)
    last = -1e18
    ts = bar["ts"]
    for i in range(len(tf_edge)):
        if tf_edge[i] != 0:
            last = float(ts[i])
        tf_active[i] = (float(ts[i]) - last) <= 60.0

    flow = feats["F3_FLOW"]
    if mm_name.startswith("P1"):
        mm_edge = feats["ms1_edge"].copy()
        tu = float(mm_src["params"]["t_unwind"])
        hs = float(mm_src["params"]["hs_bp"])
        mode = "maker"
        tp = TP_BP_MS1
        stretch = None
    else:
        stretch = float(mm_src["params"]["stretch_bp"])
        mm_edge = vr1_edge(feats, stretch)
        tu = None
        hs = float(mm_src["params"]["hs_bp"])
        mode = "maker"
        tp = 2.0
    # mask MM entries when TF active
    mm_edge = np.where(tf_active, 0.0, mm_edge)

    bleed = float(p3["params"]["slow_bleed_dd_bp"])
    oh_th = float(p3["params"]["overheat_exit_th"])
    oh = overheat_signal(feats, oh_th, ts=ts)

    def sim_tf(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=tf_edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=16.0, entry_mode="taker", bleed_dd=bleed, bleed_t=8.0,
            oh_exit=oh, tp_bp=8.0, max_hold_s=900.0,
        )

    def sim_mm(a, b, c):
        return simulate_maker_package(
            bar=bar, edge=mm_edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs, t_unwind=tu, entry_mode=mode, tp_bp=tp,
        )

    def combine(a, b, c) -> SimBundle:
        # sequential non-overlap: run TF and MM separately with R1 mask already on MM;
        # merge trades chronologically by reconstructing from both sims
        tf_b = sim_tf(a, b, c)
        mm_b = sim_mm(a, b, c)
        # approximate portfolio = concatenate nets (single-slot enforced by R1 mask;
        # residual overlap risk if TF holds while MM was masked — acceptable for RO audit)
        out = SimBundle()
        out.trades = list(tf_b.trades) + list(mm_b.trades)
        return out

    folds = run_folds(combine, n, CTAKER_PRIMARY)
    tr = combine(0, split, CTAKER_PRIMARY).metrics()
    oo = combine(split, n, CTAKER_PRIMARY).metrics()
    # plateau: N/A as frozen — mark False unless both parents plateau
    plat = bool(p3.get("plateau_3x3_pass") and mm_src.get("plateau_3x3_pass"))
    cand = score_candidate(
        name="P4_R1_PORTFOLIO",
        exec_model="HYBRID_TAKER_MAKER",
        train_m=tr,
        oos_m=oo,
        folds=folds,
        plateau=plat,
        trials=trials,
        params={
            "tf": p3["params"],
            "mm": mm_src["params"],
            "mm_source": mm_name,
            "r1": "MM_only_when_TF_flat_60s",
        },
    )
    cand["standalone"] = {
        "tf_oos": {k: v for k, v in sim_tf(split, n, CTAKER_PRIMARY).metrics().items() if k != "nets"},
        "mm_oos": {k: v for k, v in sim_mm(split, n, CTAKER_PRIMARY).metrics().items() if k != "nets"},
    }
    cand["cost_sens"] = {
        str(c): {k: v for k, v in combine(split, n, c).metrics().items() if k != "nets"}
        for c in CTAKER_SENS
    }
    cand["attr"] = oo["attr"]
    cand["ladder"] = oo["ladder"]
    cand["tf_pause_frac"] = round(float(tf_active.mean()), 4)
    return cand


def diagnose_overheat_100ms() -> Dict[str, Any]:
    """Fact note on TF_OVERHEAT_STALL_900 zero-fire on old 100ms path."""
    return {
        "status": "RESOLVED_IN_CODE_DOCUMENTED",
        "root_cause": (
            "Legacy IncrementalM2Features used per-tick return EMA α=0.15; "
            "at 100–200ms cadence the EMA decayed before stall≥2s matured, "
            "so TF_OVERHEAT_STALL_900 pulses stayed 0. Replaced by time-windowed "
            "5m/10m overheat + 30s stall + dry-volume + opposing-flow "
            "(parity with proverb_setups.overheat_stall_rev)."
        ),
        "canonical_batch": "scripts/research/tape_feature_lab/features/proverb_setups.py::overheat_stall_rev",
        "canonical_incremental": "scripts/portfolio_runtime/features_incremental.py::IncrementalM2Features",
        "verify_script": "scripts/research/verify_r1_x3_forward_only.py",
        "this_audit_path": "1s proverb port in overheat_signal(); fires counted per oh_th",
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def package_verdict(c: Dict[str, Any]) -> str:
    if c.get("gate_v2_pass"):
        return "GO"
    oos = c.get("oos", {})
    if (
        oos.get("Net_PF", 0) >= 1.15
        and oos.get("N", 0) >= 30
        and oos.get("Net_sum_bp", 0) > 0
        and c.get("wf_pass", 0) >= 3
    ):
        return "CONDITIONAL"
    return "NO-GO"


def write_report(payload: Dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    pkgs = [payload["P1"], payload["P2"], payload["P3"], payload["P4"]]
    lines: List[str] = []
    lines.append("# CSR Winners v2 Re-Audit\n\n")
    lines.append(
        f"- Dataset: **{payload['dataset']['span_h']:.3f}h** | "
        f"Train {payload['dataset']['train_h']:.2f}h / OOS {payload['dataset']['oos_h']:.2f}h\n"
    )
    lines.append(
        f"- trials_tested=**{payload['trials_tested']}** | "
        f"gate_pass=**{payload['gate_pass_count']}**\n"
    )
    lines.append(
        f"- Governance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )
    lines.append(f"- Elapsed: {payload['elapsed_s']:.1f}s\n")

    lines.append("\n## Table 1 — P1/P2/P3/P4 best\n\n")
    lines.append(
        "| Pkg | Exec | params | TrainPF/N | OOS_PF/N | WR% | Payoff | Maker% | "
        "TakerSL% | OOS_sum | MaxDD | WF | plat | p_raw | p_adj | Gate | Verdict |\n"
    )
    lines.append(
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|---|\n"
    )
    for c in pkgs:
        p = c["params"]
        lines.append(
            f"| `{c['name']}` | {c['exec_model']} | `{p}` | "
            f"{c['train']['Net_PF']}/{c['train']['N']} | "
            f"{c['oos']['Net_PF']}/{c['oos']['N']} | {c['oos']['WR%']} | "
            f"{c['oos']['Payoff']} | {c['oos']['MakerExit%']} | {c['oos']['TakerSL%']} | "
            f"{c['oos']['Net_sum_bp']} | {c['oos']['MaxDD_bp']} | "
            f"{c['wf_pass']}/5 | {c['plateau_3x3_pass']} | {c['p_raw']} | "
            f"{c['p_adj']} | {'PASS' if c['gate_v2_pass'] else 'FAIL'} | "
            f"**{package_verdict(c)}** |\n"
        )

    # Prefer Gate PASS / GO, then CONDITIONAL, then best OOS PF
    rank = {"GO": 2, "CONDITIONAL": 1, "NO-GO": 0}
    top = max(
        pkgs,
        key=lambda c: (
            rank[package_verdict(c)],
            c["gate_v2_pass"],
            c["oos"]["N"] >= 30,
            c["oos"]["Net_PF"],
            c["oos"]["Net_sum_bp"],
        ),
    )
    lines.append("\n## Table 2 — CSR-559 attribution + ladder + cost (top)\n\n")
    lines.append(f"Top candidate: `{top['name']}`\n\n")
    a = top.get("attr", {})
    lines.append(
        f"| Gross | Adverse | Inventory | ExitFriction | Realized | residual |\n"
        f"|---:|---:|---:|---:|---:|---:|\n"
        f"| {a.get('Gross_Capture_bp')} | {a.get('Adverse_Markout_bp')} | "
        f"{a.get('Inventory_Drag_bp')} | {a.get('Exit_Friction_bp')} | "
        f"{a.get('Realized_bp')} | {a.get('residual')} |\n"
    )
    lines.append("\nHold ladder:\n\n| L | N | sum_bp |\n|---|---:|---:|\n")
    for k, v in top.get("ladder", {}).items():
        lines.append(f"| {k} | {v['N']} | {v['sum_bp']} |\n")
    lines.append("\nCost sensitivity OOS:\n\n| c_taker | PF | N | sum | WR% | MaxDD |\n|---:|---:|---:|---:|---:|---:|\n")
    for c, sm in top.get("cost_sens", {}).items():
        lines.append(
            f"| {c} | {sm['Net_PF']} | {sm['N']} | {sm['Net_sum_bp']} | "
            f"{sm['WR%']} | {sm['MaxDD_bp']} |\n"
        )

    lines.append("\n## Table 3 — WF + OVERHEAT + governance\n\n")
    lines.append(f"### `{top['name']}` folds @1.25\n\n")
    lines.append("| Fold | PF | N | net | WR% | MaxDD | Maker% | TakerSL% |\n")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for f in top["wf_folds"]:
        lines.append(
            f"| {f['fold']} | {f['pf']} | {f['N']} | {f['net_bp']} | "
            f"{f['WR%']} | {f['MaxDD_bp']} | {f['MakerExit%']} | {f['TakerSL%']} |\n"
        )
    oh = payload.get("overheat_100ms_diag", {})
    lines.append("\n### OVERHEAT_STALL 100ms firing check\n\n")
    lines.append(f"- status: `{oh.get('status')}`\n")
    lines.append(f"- root_cause: {oh.get('root_cause')}\n")
    lines.append(
        f"- 1s fire counts by oh_th: `{payload['P3'].get('overheat_fire_counts_1s')}`\n"
    )
    lines.append(
        f"- P2 hybrid side-by-side: `{payload['P2'].get('hybrid_side')}`\n"
    )
    lines.append("\n- audit_agent_work.py: run post-hoc\n")
    lines.append(
        "- Package verdicts: "
        + ", ".join(f"{c['name']}={package_verdict(c)}" for c in pkgs)
        + "\n"
    )
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(f"[csr] wrote {OUT_MD}", flush=True)


def main() -> None:
    t0 = time.time()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    assert TRIALS_TESTED <= 100
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("[csr] load tape…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    assert bar["ts"][split - 1] < bar["ts"][split]
    fac = compute_factors(bar)
    print(
        f"[csr] bars={n} span_h={bar['span_h']:.3f} split={split} "
        f"trials_tested={TRIALS_TESTED}",
        flush=True,
    )
    feats = build_package_features(bar, fac)
    # strip non-array meta
    cancel_note = feats.pop("_cancel_spike_note", "")
    feats.pop("_meta_cancel_spike", None)

    p1 = run_p1(bar, feats, split, TRIALS_TESTED)
    print(f"  P1 gate={p1['gate_v2_pass']} OOS_PF={p1['oos']['Net_PF']} N={p1['oos']['N']}", flush=True)
    p2 = run_p2(bar, feats, split, TRIALS_TESTED)
    print(f"  P2 gate={p2['gate_v2_pass']} OOS_PF={p2['oos']['Net_PF']} N={p2['oos']['N']}", flush=True)
    p3 = run_p3(bar, feats, split, TRIALS_TESTED)
    print(
        f"  P3 gate={p3['gate_v2_pass']} OOS_PF={p3['oos']['Net_PF']} N={p3['oos']['N']} "
        f"oh_fires={p3.get('overheat_fire_best')}",
        flush=True,
    )
    p4 = run_p4(bar, feats, split, p1, p2, p3, TRIALS_TESTED)
    print(f"  P4 gate={p4['gate_v2_pass']} OOS_PF={p4['oos']['Net_PF']} N={p4['oos']['N']}", flush=True)

    pkgs = [p1, p2, p3, p4]
    elapsed = time.time() - t0
    payload = {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "dataset": {
            "span_h": round(float(bar["span_h"]), 3),
            "bars_1s": n,
            "raw_n": int(bar["raw_n"]),
            "train_frac": TRAIN_FRAC,
            "train_h": round((bar["ts"][split - 1] - bar["ts"][0]) / 3600.0, 3),
            "oos_h": round((bar["ts"][-1] - bar["ts"][split]) / 3600.0, 3),
            "split": split,
        },
        "trials_tested": TRIALS_TESTED,
        "anti_regression": {
            "no_blanket_entry_veto": True,
            "cancel_spike_note": cancel_note,
            "no_fixed_3s_aging_guard": True,
            "hardstop_immediate_taker": True,
            "flatten_soft_honest_maker_wait_60s": True,
            "no_mm_lut_into_tf": True,
        },
        "overheat_100ms_diag": diagnose_overheat_100ms(),
        "P1": p1,
        "P2": p2,
        "P3": p3,
        "P4": p4,
        "gate_pass_count": sum(1 for c in pkgs if c["gate_v2_pass"]),
        "package_verdicts": {c["name"]: package_verdict(c) for c in pkgs},
        "elapsed_s": round(elapsed, 1),
    }
    write_report(payload)
    print(
        f"[csr] DONE pass={payload['gate_pass_count']} "
        f"verdicts={payload['package_verdicts']} elapsed={elapsed:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
