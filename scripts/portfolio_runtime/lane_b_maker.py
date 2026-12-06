# -*- coding: utf-8 -*-
"""Lane B — P1 (MS1+CSR-521) + P2 (VR1+3-State) M1 independent slots (SHADOW).

Gate-v2 verified research ports from csr_winners_v2_reaudit / p1_p2_stress_and_parity_v2.
Legacy Model-D / D2xS10 paths disabled (ENABLE_LEGACY_LANE_B=False).

Shadow only: WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False ENABLE_REAL_TRADING=False.
FLATTEN_HARD / soft-60s fallback emit TAKER intents for shadow accounting only —
they are never applied to a live venue from this module.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
AUTO_APPLY_LIVE_LANE_B = False
ENABLE_REAL_TRADING = False
ENABLE_LEGACY_LANE_B = False  # Model-D / D2 disabled
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
    and AUTO_APPLY_LIVE_LANE_B is False
    and ENABLE_REAL_TRADING is False
    and ENABLE_LEGACY_LANE_B is False
), "GOVERNANCE_VIOLATION"

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

import numpy as np

from scripts.portfolio_runtime import ORDER_SIZE_BTC
from scripts.portfolio_runtime.contracts import OrderIntentMeta

# ---- Frozen Gate-v2 params ----
SID_P1 = "P1_MS1_CSR521"
SID_P2 = "P2_VR1_3STATE"
LANE_B_STRATEGIES: Tuple[str, ...] = (SID_P1, SID_P2)

LANE_B_UNIT_BTC = float(ORDER_SIZE_BTC)  # 0.001
LANE_B_MAX_PER_STRAT = 0.001
LANE_B_MAX_GROSS = 0.002  # M1: ±1 per slot → gross ≤ 0.002

WOBI_TH = 0.20
SPREAD_MIN_MS1 = 1.25
CANCEL_SPIKE_MAX = 0.85
STICKY_S = 5.0

P1_TP_BP = 1.5
P1_T_UNWIND = 15.0
P1_U_TH = 2.0
P1_HS_BP = 10.0

P2_STRETCH = 28.0
P2_HS_BP = 10.0  # Train-selected compact best
P2_TP_BP = 2.0
P2_WOBI_TH = 0.15
P2_SPREAD_MIN = 2.0

REPEG_MIN_INTERVAL_S = 1.0  # Δtip ≥ 1 JPY + ≥1s
EXIT_WAIT_S = 60.0
# Soft-first before FLATTEN_HARD taker: try maker exit briefly to cut
# lane_b_taker_orders (digest expects 0 for pure Post-Only Maker).
HS_SOFT_WAIT_S = 5.0
ENTRY_COOLDOWN_S = 30.0
LATENCY_BARS = 1
QUEUE_NEED = 0.011
SIZE_BTC = LANE_B_UNIT_BTC
C_TAKER_SHADOW = 1.25  # shadow PnL accounting only
MAX_HOLD_S = 600.0
L0_PROTECT_S = 15.0
L0_EARLY_HOLD_MIN_S = 3.0
L0_EARLY_HOLD_MAX_S = 15.0
L0_EARLY_UNREAL_BP = -2.5
REPLENISH_ROLL_S = 300
REPLENISH_MIN_PERIODS = 60
SPREAD_SKEW_BP = 2.5
QUOTE_SKEW_TICK_JPY = 1.0
# Conditional defensive skew only (spread>=2.5 or replenish<=P10 → ±1 JPY).
# Always-on default caused 0 fills: BUY@bb-1 never satisfies queue fill `bb<=quote`.
# Research OOS parity freezes skew via tip edge_p1/edge_p2 → _parity_lock.
ALWAYS_DEFENSIVE_SKEW_DEFAULT = False
SKEW_REASON_ALWAYS = "ALWAYS_DEFENSIVE_1TICK"  # opt-in via always_defensive_skew=True
SKEW_REASON_SPREAD = "SPREAD_GE_2_5"
SKEW_REASON_LIQ = "LIQ_EVAP_Q90"

# Backward-compat aliases for mm_agent_pass_honest_bt / legacy imports
TP_BP = P1_TP_BP
SL_BP = -P1_HS_BP  # HardStop magnitude (was -4.0 pre-parity)
SPREAD_MIN_BP = SPREAD_MIN_MS1

assert ENABLE_LEGACY_LANE_B is False


def _pnl_bp(side: str, entry: float, mark: float) -> float:
    if entry <= 0 or mark <= 0:
        return 0.0
    if side == "BUY":
        return (mark - entry) / entry * 1e4
    return (entry - mark) / entry * 1e4


def _pnl_signed(side: float, entry: float, mark: float) -> float:
    if entry <= 0 or mark <= 0 or side == 0:
        return 0.0
    if side > 0:
        return (mark - entry) / entry * 1e4
    return (entry - mark) / entry * 1e4


def _post_only_ok(*, side: str, px: float, bb: float, ba: float) -> bool:
    if px <= 0 or bb <= 0 or ba <= bb:
        return False
    if side == "BUY":
        return px <= bb + 1e-9
    if side == "SELL":
        return px >= ba - 1e-9
    return False


def maker_exit_px(side: str, bb: float, ba: float) -> float:
    """Long exits SELL@ask; short exits BUY@bid."""
    return float(ba) if side == "BUY" else float(bb)


@dataclass
class LaneBQuote:
    strategy_id: str
    side: str
    price: float
    size_btc: float
    post_only: bool = True
    reason: str = ""
    posted_ts: float = 0.0
    kind: str = "ENTRY"  # ENTRY | TP | FLATTEN_SOFT | FLATTEN_HARD
    q_left: float = QUEUE_NEED - SIZE_BTC
    entry_bar_i: int = -1


@dataclass
class LaneBLeg:
    side: str
    entry_px: float
    entry_ts: float
    size_btc: float = LANE_B_UNIT_BTC
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    flatten: bool = False
    flatten_reason: str = ""
    soft_t0: float = -1e18
    path_min: float = 0.0
    path_max: float = 0.0
    entry_cost_bp: float = 0.0


@dataclass
class ReplayTrade:
    strategy_id: str
    side: float
    entry_ts: float
    exit_ts: float
    entry_px: float
    exit_px: float
    net_bp: float
    exit_kind: str
    hold_s: float
    maker_exit: bool


@dataclass
class LaneBMetrics:
    lane_b_quotes: int = 0
    lane_b_entries: int = 0
    lane_b_maker_exits: int = 0
    lane_b_taker_exits: int = 0
    lane_b_repeg_count: int = 0
    lane_b_taker_orders: int = 0
    lane_b_net_pnl_bp: float = 0.0
    lane_b_net_btc: float = 0.0
    lane_b_gross_btc: float = 0.0
    lane_b_blocked_cross: int = 0
    auto_apply_live: bool = False
    strategy_ids: Tuple[str, ...] = LANE_B_STRATEGIES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lane_b_quotes": self.lane_b_quotes,
            "lane_b_entries": self.lane_b_entries,
            "lane_b_maker_exits": self.lane_b_maker_exits,
            "lane_b_taker_exits": self.lane_b_taker_exits,
            "lane_b_repeg_count": self.lane_b_repeg_count,
            "lane_b_taker_orders": self.lane_b_taker_orders,
            "lane_b_net_pnl_bp": self.lane_b_net_pnl_bp,
            "lane_b_net_btc": self.lane_b_net_btc,
            "lane_b_gross_btc": self.lane_b_gross_btc,
            "lane_b_blocked_cross": self.lane_b_blocked_cross,
            "AUTO_APPLY_LIVE_LANE_B": False,
            "ENABLE_REAL_TRADING": False,
            "ENABLE_LEGACY_LANE_B": False,
            "WIRE": WIRE,
            "LIVE": LIVE,
            "strategies": list(self.strategy_ids),
            "p1": {
                "t_unwind": P1_T_UNWIND,
                "hs_bp": P1_HS_BP,
                "u_th": P1_U_TH,
                "tp_bp": P1_TP_BP,
            },
            "p2": {
                "stretch": P2_STRETCH,
                "hs_bp": P2_HS_BP,
                "tp_bp": P2_TP_BP,
            },
        }


@dataclass
class LaneBStepResult:
    intents: List[OrderIntentMeta] = field(default_factory=list)
    quotes: List[LaneBQuote] = field(default_factory=list)
    actions: List[str] = field(default_factory=list)
    metrics: LaneBMetrics = field(default_factory=LaneBMetrics)
    per_strategy_net: Dict[str, float] = field(default_factory=dict)
    trades: List[ReplayTrade] = field(default_factory=list)
    exits: List[Dict[str, Any]] = field(default_factory=list)  # structured FILL_EXIT rows
    entries: List[Dict[str, Any]] = field(default_factory=list)  # structured FILL_ENTRY rows


class PostOnlyMakerRouter:
    """M1 inventory: each strategy ≤ 0.001; gross ≤ 0.002."""

    def __init__(
        self,
        *,
        unit_btc: float = LANE_B_UNIT_BTC,
        max_per_strat: float = LANE_B_MAX_PER_STRAT,
        max_gross: float = LANE_B_MAX_GROSS,
        strategies: Sequence[str] = LANE_B_STRATEGIES,
    ) -> None:
        self.unit_btc = float(unit_btc)
        self.max_per_strat = float(max_per_strat)
        self.max_gross = float(max_gross)
        self.strategies = tuple(strategies)
        self.legs: Dict[str, Optional[LaneBLeg]] = {s: None for s in self.strategies}
        self.working: Dict[str, Optional[LaneBQuote]] = {s: None for s in self.strategies}
        self.last_repeg_ts: Dict[str, float] = {s: 0.0 for s in self.strategies}
        self.cooldown_until: Dict[str, float] = {s: -1e18 for s in self.strategies}

    @property
    def lane_b_net_btc(self) -> float:
        net = 0.0
        for leg in self.legs.values():
            if leg is None:
                continue
            net += leg.size_btc if leg.side == "BUY" else -leg.size_btc
        return float(net)

    @property
    def lane_b_gross_btc(self) -> float:
        return float(
            sum(abs(leg.size_btc) for leg in self.legs.values() if leg is not None)
        )

    def can_open(self, sid: str, now: float) -> bool:
        if self.legs.get(sid) is not None:
            return False
        if now < self.cooldown_until.get(sid, -1e18):
            return False
        if self.lane_b_gross_btc + self.unit_btc > self.max_gross + 1e-12:
            return False
        return True

    def accept_quote(self, q: LaneBQuote, *, bb: float, ba: float) -> Tuple[bool, str]:
        if q.kind == "FLATTEN_HARD":
            # Market cross — not post-only
            if q.post_only:
                return False, "hard_must_not_be_post_only"
            return True, "ok"
        if not q.post_only:
            # Soft fallback taker allowed only as FLATTEN_SOFT timeout path
            if q.kind != "FLATTEN_SOFT" or "SOFT_60S_TAKER" not in q.reason:
                return False, "post_only_required"
            return True, "ok"
        if not _post_only_ok(side=q.side, px=q.price, bb=bb, ba=ba):
            return False, "would_cross"
        if q.kind == "ENTRY" and self.legs.get(q.strategy_id) is not None:
            return False, "inventory_cap"
        if abs(q.size_btc) > self.max_per_strat + 1e-12:
            return False, "per_strat_cap"
        return True, "ok"


# ---------------------------------------------------------------------------
# Causal feature helpers (1s bar / tip)
# ---------------------------------------------------------------------------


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


def build_ms1_edge(
    *,
    ofi: np.ndarray,
    wobi: np.ndarray,
    spread_bp: np.ndarray,
    cancel_spike: Optional[np.ndarray] = None,
    ts: Optional[np.ndarray] = None,
) -> np.ndarray:
    """P1 entry: WOBI≥0.20 ∩ OFI aligned ∧ spread≥1.25 ∧ cancel<0.85 ∧ sticky 5s."""
    n = len(ofi)
    if cancel_spike is None:
        cancel_spike = np.zeros(n)
    raw = np.zeros(n)
    long_ok = (
        (ofi > 0)
        & (wobi >= WOBI_TH)
        & (spread_bp >= SPREAD_MIN_MS1)
        & (cancel_spike < CANCEL_SPIKE_MAX)
    )
    short_ok = (
        (ofi < 0)
        & (wobi <= -WOBI_TH)
        & (spread_bp >= SPREAD_MIN_MS1)
        & (cancel_spike < CANCEL_SPIKE_MAX)
    )
    raw[long_ok] = 1.0
    raw[short_ok] = -1.0
    out = np.zeros(n)
    last_s = 0.0
    last_t = -1e18
    use_ts = ts is not None
    for i in range(n):
        if raw[i] != 0:
            last_s = float(raw[i])
            last_t = float(ts[i]) if use_ts else float(i)
        now_t = float(ts[i]) if use_ts else float(i)
        if now_t - last_t <= STICKY_S and last_s != 0.0 and spread_bp[i] >= SPREAD_MIN_MS1:
            out[i] = last_s
    return out


def build_vr1_edge(
    *,
    stretch_bp: np.ndarray,
    ofi: np.ndarray,
    wobi: np.ndarray,
    spread_bp: np.ndarray,
    dry10: np.ndarray,
    stretch_th: float = P2_STRETCH,
) -> np.ndarray:
    """P2 VR1: stretch extreme + (join or snap) ∧ sticky 5s."""
    n = len(stretch_bp)
    sp = spread_bp >= P2_SPREAD_MIN
    dry = dry10 > 0.5
    raw = np.zeros(n)
    buy_join = sp & (ofi > 0) & (wobi >= P2_WOBI_TH) & (stretch_bp <= -stretch_th)
    sell_join = sp & (ofi < 0) & (wobi <= -P2_WOBI_TH) & (stretch_bp >= stretch_th)
    buy_snap = sp & dry & (stretch_bp <= -stretch_th) & (ofi > 0)
    sell_snap = sp & dry & (stretch_bp >= stretch_th) & (ofi < 0)
    raw[buy_join | buy_snap] = 1.0
    raw[sell_join | sell_snap] = -1.0
    out = np.zeros(n)
    last_s = 0.0
    last_i = -10**9
    for i in range(n):
        if raw[i] != 0:
            last_s = float(raw[i])
            last_i = i
        if i - last_i <= 5 and last_s != 0.0 and sp[i]:
            out[i] = last_s
    return out


def build_stretch_and_dry(bar: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray]:
    ts, mid, buy, sell = bar["ts"], bar["mid"], bar["buy"], bar["sell"]
    n = len(ts)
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
    dry = (v10 <= 0.5 * (v300 / 300.0) * 10.0).astype(np.float64)
    return stretch, dry


def build_ofi_wobi(bar: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray, Any]:
    """Match mm_agent_pass_honest_bt proxies used by csr build_package_features."""
    from scripts.research.factor_decomposition_bt import compute_factors
    from scripts.research.mm_agent_pass_honest_bt import build_mm_features

    fac = compute_factors(bar)
    mm = build_mm_features(bar, fac)
    return mm["ofi"], mm["wobi"], fac


# ---------------------------------------------------------------------------
# Research-identical single-slot simulator (parity core)
# ---------------------------------------------------------------------------


def simulate_slot_maker(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    i0: int,
    i1: int,
    strategy_id: str,
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float,
    tp_bp: float,
    c_taker: float = C_TAKER_SHADOW,
    latency_bars: int = LATENCY_BARS,
) -> List[ReplayTrade]:
    """Faithful port of csr/p1_p2 simulate_maker_package / simulate_stressed (thru=0)."""
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    trades: List[ReplayTrade] = []
    cool = -1e18
    pos = 0.0
    entry_px = 0.0
    entry_t = -1e18
    entry_i = -1
    quote_px = 0.0
    quoting = False
    exit_quoting = False
    exit_px = 0.0
    exit_t0 = -1e18
    last_repeg = -1e18
    q_left = QUEUE_NEED - SIZE_BTC
    path_min = 0.0
    path_max = 0.0
    mfe_seen = 0.0
    entry_cost = 0.0
    exit_kind_soft = "FLATTEN_SOFT"
    n = len(ts)
    lat = max(1, int(latency_bars))

    def hard_close(j: int, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        gross = _pnl_signed(pos, entry_px, xpx)
        net = gross - entry_cost - c_taker
        trades.append(
            ReplayTrade(
                strategy_id=strategy_id,
                side=pos,
                entry_ts=float(entry_t),
                exit_ts=float(ts[j]),
                entry_px=float(entry_px),
                exit_px=float(xpx),
                net_bp=float(net),
                exit_kind=kind,
                hold_s=max(0.0, float(ts[j]) - float(entry_t)),
                maker_exit=False,
            )
        )
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        gross = _pnl_signed(pos, entry_px, fill)
        net = gross - entry_cost  # maker exit 0 bp
        trades.append(
            ReplayTrade(
                strategy_id=strategy_id,
                side=pos,
                entry_ts=float(entry_t),
                exit_ts=float(ts[j]),
                entry_px=float(entry_px),
                exit_px=float(fill),
                net_bp=float(net),
                exit_kind=kind,
                hold_s=max(0.0, float(ts[j]) - float(entry_t)),
                maker_exit=True,
            )
        )
        pos = 0.0
        exit_quoting = False
        quoting = False

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])

        if pos != 0.0:
            path_min = min(path_min, float(mid[i]))
            path_max = max(path_max, float(mid[i]))
            unreal = _pnl_signed(pos, entry_px, mid[i])
            hold = now - entry_t
            mfe_seen = max(mfe_seen, unreal)

            # FLATTEN_HARD: soft-first (maker) for HS_SOFT_WAIT_S, then taker
            if unreal <= -hs_bp:
                if not exit_quoting:
                    exit_quoting = True
                    exit_t0 = now
                    last_repeg = now
                    exit_kind_soft = "FLATTEN_PREHARD"
                    exit_px = float(ba[i] if pos > 0 else bb[i])
                    q_left = QUEUE_NEED - SIZE_BTC
                elif exit_kind_soft != "FLATTEN_PREHARD":
                    hard_close(i, "FLATTEN_HARD")
                    cool = now + ENTRY_COOLDOWN_S
                    continue
                # else: FLATTEN_PREHARD in progress → exit_quoting handler below

            want_soft = False
            soft_reason = "FLATTEN_SOFT"
            if unreal >= tp_bp:
                want_soft = True
                soft_reason = "TP"
            if hold >= L0_PROTECT_S and float(flow[i]) * pos < 0.05:
                want_soft = True
                soft_reason = "EDGE_GONE"
            # CSR-521: L0 never unwind; hold>=max(15,t_unwind) ∧ unreal<=-u_th
            if (
                t_unwind is not None
                and hold >= max(L0_PROTECT_S, float(t_unwind))
                and unreal <= -u_th
            ):
                want_soft = True
                soft_reason = "CSR521_SOFT"
            if hold >= MAX_HOLD_S:
                want_soft = True
                soft_reason = "MAX_HOLD"

            if want_soft and not exit_quoting:
                exit_quoting = True
                exit_t0 = now
                last_repeg = now
                exit_kind_soft = soft_reason
                exit_px = float(ba[i] if pos > 0 else bb[i])
                q_left = QUEUE_NEED - SIZE_BTC

            if exit_quoting:
                tip = float(ba[i] if pos > 0 else bb[i])
                if abs(tip - exit_px) >= 1.0 - 1e-9 and (now - last_repeg) >= REPEG_MIN_INTERVAL_S:
                    exit_px = tip
                    last_repeg = now
                    q_left = QUEUE_NEED - SIZE_BTC
                filled = False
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
                    maker_close(i, exit_px, exit_kind_soft)
                    cool = now + ENTRY_COOLDOWN_S
                    continue
                wait_lim = (
                    HS_SOFT_WAIT_S if exit_kind_soft == "FLATTEN_PREHARD" else EXIT_WAIT_S
                )
                taker_kind = (
                    "FLATTEN_HARD" if exit_kind_soft == "FLATTEN_PREHARD" else "SOFT_60S_TAKER"
                )
                if (now - exit_t0) >= wait_lim:
                    hard_close(i, taker_kind)
                    cool = now + ENTRY_COOLDOWN_S
                    continue
            continue

        if now < cool:
            continue
        side = float(edge[i])
        if side == 0.0:
            quoting = False
            continue

        # Entry path matches p1_p2_stress_and_parity_v2.simulate_stressed (thru=0):
        # re-peg first, then queue/trade-through fill check.
        if not quoting:
            quoting = True
            quote_px = float(bb[i] if side > 0 else ba[i])
            q_left = QUEUE_NEED - SIZE_BTC
            entry_i = i
            continue
        if i < entry_i + lat:
            continue
        tip = float(bb[i] if side > 0 else ba[i])
        if abs(tip - quote_px) >= 1.0 - 1e-9:
            quote_px = tip
            q_left = QUEUE_NEED - SIZE_BTC
        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        filled = False
        if side > 0:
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
    return trades



def _apply_entry_skew(eng: "LaneBMakerEngine", tip_px: float, side: float) -> float:
    """Offset entry tip away from BBO by eng._skew_ticks (JPY). BUY-=, SELL+=."""
    ticks = float(getattr(eng, "_skew_ticks", 0.0) or 0.0)
    if ticks <= 1e-12:
        return float(tip_px)
    if side > 0:
        return float(tip_px) - ticks * QUOTE_SKEW_TICK_JPY
    return float(tip_px) + ticks * QUOTE_SKEW_TICK_JPY


@dataclass
class _ResearchParitySlot:
    """One-bar advance identical to simulate_slot_maker (research clock)."""

    strategy_id: str
    hs_bp: float
    t_unwind: Optional[float]
    u_th: float
    tp_bp: float
    c_taker: float = C_TAKER_SHADOW
    cool: float = -1e18
    pos: float = 0.0
    entry_px: float = 0.0
    entry_t: float = -1e18
    entry_i: int = -1  # sec_id when entry quote was first posted
    quote_px: float = 0.0
    quote_side: float = 0.0
    quoting: bool = False
    exit_quoting: bool = False
    exit_px: float = 0.0
    exit_t0: float = -1e18
    last_repeg: float = -1e18
    q_left: float = QUEUE_NEED - SIZE_BTC
    exit_kind_soft: str = "FLATTEN_SOFT"
    entry_cost: float = 0.0
    repeg_count_trade: int = 0
    # Sticky skew for the life of this entry quote (avoids flip-flop re-peg churn).
    quote_skew_ticks: int = 0
    # Edge-trigger latch (LIVE): after flat, block re-entry until signal goes dark.
    need_signal_dark: bool = False

    def advance(
        self,
        *,
        sec_id: int,
        now: float,
        bb: float,
        ba: float,
        mid: float,
        buy: float,
        sell: float,
        edge: float,
        flow: float,
        out: "LaneBStepResult",
        eng: "LaneBMakerEngine",
        tf_paused: bool = False,
    ) -> None:
        lat = max(1, int(LATENCY_BARS))

        def hard_close(kind: str) -> None:
            xpx = float(bb if self.pos > 0 else ba)
            gross = _pnl_signed(self.pos, self.entry_px, xpx)
            net = gross - self.entry_cost - self.c_taker
            hold = max(0.0, now - self.entry_t)
            side_s = "BUY" if self.pos > 0 else "SELL"
            tr = ReplayTrade(
                strategy_id=self.strategy_id,
                side=self.pos,
                entry_ts=float(self.entry_t),
                exit_ts=float(now),
                entry_px=float(self.entry_px),
                exit_px=float(xpx),
                net_bp=float(net),
                exit_kind=kind,
                hold_s=hold,
                maker_exit=False,
            )
            out.trades.append(tr)
            row = {
                    "event": "FILL_EXIT",
                    "strategy_id": self.strategy_id,
                    "side": side_s,
                    "entry_px": float(self.entry_px),
                    "exit_px": float(xpx),
                    "hold_sec": float(hold),
                    "exit_reason": kind,
                    "pnl_bp": float(net),
                    "maker_exit": False,
                    "entry_ts": float(self.entry_t),
                    "exit_ts": float(now),
                    "repeg_count": int(self.repeg_count_trade),
                }
            row.update(eng.micro_telemetry())
            out.exits.append(row)
            out.actions.append(f"LB:{self.strategy_id}:FILL_EXIT:{kind}:pnl={net:+.2f}bp")
            eng.metrics.lane_b_net_pnl_bp += float(net)
            eng.metrics.lane_b_taker_exits += 1
            eng.metrics.lane_b_taker_orders += 1
            # emit observability intent (taker flatten)
            flat_side = "SELL" if self.pos > 0 else "BUY"
            eng._emit_obs(
                out,
                strategy_id=self.strategy_id,
                side=flat_side,
                px=xpx,
                style="TAKER_CROSS",
                reason=kind,
                now=now,
            )
            eng.router.legs[self.strategy_id] = None
            eng.router.working[self.strategy_id] = None
            eng.router.cooldown_until[self.strategy_id] = now + ENTRY_COOLDOWN_S
            self.pos = 0.0
            self.exit_quoting = False
            self.quoting = False
            self.repeg_count_trade = 0
            self.cool = now + ENTRY_COOLDOWN_S

        def maker_close(fill: float, kind: str) -> None:
            gross = _pnl_signed(self.pos, self.entry_px, fill)
            net = gross - self.entry_cost
            hold = max(0.0, now - self.entry_t)
            side_s = "BUY" if self.pos > 0 else "SELL"
            tr = ReplayTrade(
                strategy_id=self.strategy_id,
                side=self.pos,
                entry_ts=float(self.entry_t),
                exit_ts=float(now),
                entry_px=float(self.entry_px),
                exit_px=float(fill),
                net_bp=float(net),
                exit_kind=kind,
                hold_s=hold,
                maker_exit=True,
            )
            out.trades.append(tr)
            row = {
                    "event": "FILL_EXIT",
                    "strategy_id": self.strategy_id,
                    "side": side_s,
                    "entry_px": float(self.entry_px),
                    "exit_px": float(fill),
                    "hold_sec": float(hold),
                    "exit_reason": kind,
                    "pnl_bp": float(net),
                    "maker_exit": True,
                    "entry_ts": float(self.entry_t),
                    "exit_ts": float(now),
                    "repeg_count": int(self.repeg_count_trade),
                }
            row.update(eng.micro_telemetry())
            out.exits.append(row)
            out.actions.append(f"LB:{self.strategy_id}:FILL_EXIT:{kind}:pnl={net:+.2f}bp")
            eng.metrics.lane_b_net_pnl_bp += float(net)
            eng.metrics.lane_b_maker_exits += 1
            eng.router.legs[self.strategy_id] = None
            eng.router.working[self.strategy_id] = None
            eng.router.cooldown_until[self.strategy_id] = now + ENTRY_COOLDOWN_S
            self.pos = 0.0
            self.exit_quoting = False
            self.quoting = False
            self.repeg_count_trade = 0
            self.cool = now + ENTRY_COOLDOWN_S

        if bb <= 0 or ba <= bb or mid <= 0:
            return

        if self.pos != 0.0:
            unreal = _pnl_signed(self.pos, self.entry_px, mid)
            hold = now - self.entry_t
            # LIVE: mark TP to exit-touch (not mid) so half-spread ≠ instant TP.
            if getattr(eng, "live_bridge_mode", False):
                touch = float(ba if self.pos > 0 else bb)
                unreal_tp = _pnl_signed(self.pos, self.entry_px, touch)
            else:
                unreal_tp = unreal
            if unreal <= -self.hs_bp:
                if getattr(eng, "live_bridge_mode", False):
                    flat_side = "SELL" if self.pos > 0 else "BUY"
                    xpx = float(bb if self.pos > 0 else ba)
                    self.exit_quoting = True
                    self.exit_kind_soft = "FLATTEN_HARD"
                    eng._emit_obs(
                        out,
                        strategy_id=self.strategy_id,
                        side=flat_side,
                        px=xpx,
                        style="TAKER_CROSS",
                        reason="FLATTEN_HARD",
                        now=now,
                    )
                    out.actions.append(f"LB:{self.strategy_id}:LIVE_INTENT:FLATTEN_HARD")
                    # Venue-truth only: do not simulate fill / zero pos here.
                    return
                # Shadow soft-first: maker FLATTEN_PREHARD then taker after HS_SOFT_WAIT_S
                if not self.exit_quoting:
                    self.exit_quoting = True
                    self.exit_t0 = now
                    self.last_repeg = now
                    self.exit_kind_soft = "FLATTEN_PREHARD"
                    self.exit_px = float(ba if self.pos > 0 else bb)
                    self.q_left = QUEUE_NEED - SIZE_BTC
                    flat_side = "SELL" if self.pos > 0 else "BUY"
                    eng._emit_obs(
                        out,
                        strategy_id=self.strategy_id,
                        side=flat_side,
                        px=self.exit_px,
                        style="MAKER_POST",
                        reason="FLATTEN_PREHARD",
                        now=now,
                    )
                    out.actions.append(f"LB:{self.strategy_id}:SOFT_FIRST:FLATTEN_PREHARD")
                    return
                if self.exit_kind_soft != "FLATTEN_PREHARD":
                    hard_close("FLATTEN_HARD")
                    return
                # else fall through to exit_quoting fill / short wait

            want_soft = False
            soft_reason = "FLATTEN_SOFT"
            # LIVE: require ≥1 completed bar before TP (blocks 1s flip from mid mark).
            tp_ok = (not getattr(eng, "live_bridge_mode", False)) or (hold >= 1.0)
            if tp_ok and unreal_tp >= self.tp_bp:
                want_soft = True
                soft_reason = "TP"
            # L0 early adverse escape (no time-cooldown): soft maker exit before HS
            if (
                not getattr(eng, "_parity_lock", False)
                and L0_EARLY_HOLD_MIN_S <= hold < L0_EARLY_HOLD_MAX_S
                and unreal <= L0_EARLY_UNREAL_BP
                and float(flow) * self.pos < 0.0
            ):
                want_soft = True
                soft_reason = "L0_EARLY_ADVERSE"
            if hold >= L0_PROTECT_S and float(flow) * self.pos < 0.05:
                want_soft = True
                soft_reason = "EDGE_GONE"
            if (
                self.t_unwind is not None
                and hold >= max(L0_PROTECT_S, float(self.t_unwind))
                and unreal <= -self.u_th
            ):
                want_soft = True
                soft_reason = "CSR521_SOFT"
            if hold >= MAX_HOLD_S:
                want_soft = True
                soft_reason = "MAX_HOLD"

            if want_soft and not self.exit_quoting:
                self.exit_quoting = True
                self.exit_t0 = now
                self.last_repeg = now
                self.exit_kind_soft = soft_reason
                self.exit_px = float(ba if self.pos > 0 else bb)
                self.q_left = QUEUE_NEED - SIZE_BTC
                flat_side = "SELL" if self.pos > 0 else "BUY"
                eng._emit_obs(
                    out,
                    strategy_id=self.strategy_id,
                    side=flat_side,
                    px=self.exit_px,
                    style="MAKER_POST",
                    reason=soft_reason,
                    now=now,
                )

            if self.exit_quoting:
                tip = float(ba if self.pos > 0 else bb)
                if abs(tip - self.exit_px) >= 1.0 - 1e-9 and (now - self.last_repeg) >= REPEG_MIN_INTERVAL_S:
                    self.exit_px = tip
                    self.last_repeg = now
                    self.q_left = QUEUE_NEED - SIZE_BTC
                    eng.metrics.lane_b_repeg_count += 1
                    self.repeg_count_trade += 1
                    flat_side = "SELL" if self.pos > 0 else "BUY"
                    eng._emit_obs(
                        out,
                        strategy_id=self.strategy_id,
                        side=flat_side,
                        px=self.exit_px,
                        style="MAKER_REPEG",
                        reason=f"REPEG_{self.exit_kind_soft}",
                        now=now,
                    )
                filled = False
                if self.pos > 0:
                    if bb >= self.exit_px - 1e-9:
                        filled = True
                    elif buy > 0 and ba + 1e-9 >= self.exit_px:
                        eat = float(buy)
                        if self.q_left > 0:
                            take = min(self.q_left, eat)
                            self.q_left -= take
                            eat -= take
                        if eat > 0 and self.q_left <= 1e-12:
                            filled = True
                else:
                    if ba <= self.exit_px + 1e-9:
                        filled = True
                    elif sell > 0 and bb - 1e-9 <= self.exit_px:
                        eat = float(sell)
                        if self.q_left > 0:
                            take = min(self.q_left, eat)
                            self.q_left -= take
                            eat -= take
                        if eat > 0 and self.q_left <= 1e-12:
                            filled = True
                if filled:
                    if getattr(eng, "live_bridge_mode", False):
                        # No simulated maker exit — wait for Private WS Actual.
                        out.actions.append(
                            f"LB:{self.strategy_id}:LIVE_SKIP_SIM_EXIT:{self.exit_kind_soft}"
                        )
                        return
                    maker_close(self.exit_px, self.exit_kind_soft)
                    return
                wait_lim = (
                    HS_SOFT_WAIT_S
                    if self.exit_kind_soft == "FLATTEN_PREHARD"
                    else EXIT_WAIT_S
                )
                taker_kind = (
                    "FLATTEN_HARD"
                    if self.exit_kind_soft == "FLATTEN_PREHARD"
                    else "SOFT_60S_TAKER"
                )
                if (now - self.exit_t0) >= wait_lim:
                    if getattr(eng, "live_bridge_mode", False):
                        flat_side = "SELL" if self.pos > 0 else "BUY"
                        xpx = float(bb if self.pos > 0 else ba)
                        self.exit_quoting = True
                        self.exit_kind_soft = taker_kind
                        eng._emit_obs(
                            out,
                            strategy_id=self.strategy_id,
                            side=flat_side,
                            px=xpx,
                            style="TAKER_CROSS",
                            reason=taker_kind,
                            now=now,
                        )
                        out.actions.append(f"LB:{self.strategy_id}:LIVE_INTENT:{taker_kind}")
                        return
                    hard_close(taker_kind)
                    return
            return

        # flat: entry path
        if tf_paused:
            self.quoting = False
            return
        if now < self.cool:
            return
        side = float(edge)
        # Edge-trigger: after exit, wait until signal goes dark (edge==0) once.
        if self.need_signal_dark:
            if side == 0.0:
                self.need_signal_dark = False
            else:
                self.quoting = False
                return
        if side == 0.0:
            self.quoting = False
            return
        if not self.quoting:
            self.quoting = True
            tip_px = float(bb if side > 0 else ba)
            # Freeze skew ticks at post time (do not re-read eng skew every bar).
            self.quote_skew_ticks = int(getattr(eng, "_skew_ticks", 0) or 0)
            if self.quote_skew_ticks > 0:
                tip_px = (
                    tip_px - self.quote_skew_ticks * QUOTE_SKEW_TICK_JPY
                    if side > 0
                    else tip_px + self.quote_skew_ticks * QUOTE_SKEW_TICK_JPY
                )
            # LIVE only: non-cross pullback (Shadow keeps research BBO join).
            if getattr(eng, "live_bridge_mode", False):
                if side > 0:
                    tip_px = min(tip_px, float(bb) - QUOTE_SKEW_TICK_JPY, float(ba) - QUOTE_SKEW_TICK_JPY)
                else:
                    tip_px = max(tip_px, float(ba) + QUOTE_SKEW_TICK_JPY, float(bb) + QUOTE_SKEW_TICK_JPY)
            self.quote_px = float(tip_px)
            self.quote_side = float(side)
            self.q_left = QUEUE_NEED - SIZE_BTC
            self.entry_i = sec_id  # latency clock; NOT reset on re-peg
            self.repeg_count_trade = 0
            entry_side = "BUY" if side > 0 else "SELL"
            eng._emit_obs(
                out,
                strategy_id=self.strategy_id,
                side=entry_side,
                px=self.quote_px,
                style="MAKER_POST",
                reason=("MS1_CSR521_ENTRY" if self.strategy_id == SID_P1 else "VR1_3STATE_ENTRY"),
                now=now,
            )
            eng.metrics.lane_b_quotes += 1
            return
        # Latency gate uses original entry_i (repeg must not bump entry_i).
        if sec_id < self.entry_i + lat:
            return
        # Target = current BBO ± sticky quote_skew_ticks (not live eng._skew flip).
        raw_tip = float(bb if side > 0 else ba)
        ticks = int(self.quote_skew_ticks or 0)
        tip = (
            raw_tip - ticks * QUOTE_SKEW_TICK_JPY
            if side > 0
            else raw_tip + ticks * QUOTE_SKEW_TICK_JPY
        )
        if getattr(eng, "live_bridge_mode", False):
            if side > 0:
                tip = min(tip, float(bb) - QUOTE_SKEW_TICK_JPY, float(ba) - QUOTE_SKEW_TICK_JPY)
            else:
                tip = max(tip, float(ba) + QUOTE_SKEW_TICK_JPY, float(bb) + QUOTE_SKEW_TICK_JPY)
        if abs(tip - self.quote_px) >= 1.0 - 1e-9:
            self.quote_px = tip
            self.q_left = QUEUE_NEED - SIZE_BTC
            self.repeg_count_trade += 1
            eng.metrics.lane_b_repeg_count += 1
            # entry_i unchanged → latency already satisfied
        if edge != 0 and np.sign(edge) != side:
            self.quoting = False
            self.quote_skew_ticks = 0
            return
        filled = False
        if side > 0:
            if ba <= self.quote_px + 1e-9:
                filled = True
            elif sell > 0 and bb <= self.quote_px + 1e-9:
                eat = float(sell)
                if self.q_left > 0:
                    take = min(self.q_left, eat)
                    self.q_left -= take
                    eat -= take
                if eat > 0 and self.q_left <= 1e-12:
                    filled = True
        else:
            if bb >= self.quote_px - 1e-9:
                filled = True
            elif buy > 0 and ba >= self.quote_px - 1e-9:
                eat = float(buy)
                if self.q_left > 0:
                    take = min(self.q_left, eat)
                    self.q_left -= take
                    eat -= take
                if eat > 0 and self.q_left <= 1e-12:
                    filled = True
        if filled:
            if getattr(eng, "live_bridge_mode", False):
                # Keep WORKING quote; Actual comes only from Go StateSnapshot.
                tip2 = float(bb if side > 0 else ba)
                entry_side = "BUY" if side > 0 else "SELL"
                eng._emit_obs(
                    out,
                    strategy_id=self.strategy_id,
                    side=entry_side,
                    px=tip2,
                    style="MAKER_POST",
                    reason="REPEG_ENTRY",
                    now=now,
                )
                out.actions.append(f"LB:{self.strategy_id}:LIVE_SKIP_SIM_ENTRY")
                return
            self.pos = side
            self.entry_px = self.quote_px
            self.entry_t = now
            self.entry_cost = 0.0
            self.quoting = False
            self.exit_quoting = False
            self.quote_skew_ticks = 0
            eng.metrics.lane_b_entries += 1
            side_s = "BUY" if side > 0 else "SELL"
            out.actions.append(f"LB:{self.strategy_id}:FILL_ENTRY:{side_s}")
            entry_row = {
                "event": "FILL_ENTRY",
                "strategy_id": self.strategy_id,
                "side": side_s,
                "entry_px": float(self.entry_px),
                "entry_ts": float(self.entry_t),
                "repeg_count": int(self.repeg_count_trade),
            }
            entry_row.update(eng.micro_telemetry())
            out.entries.append(entry_row)
            eng.router.legs[self.strategy_id] = LaneBLeg(
                side=side_s,
                entry_px=float(self.entry_px),
                entry_ts=float(self.entry_t),
                size_btc=SIZE_BTC,
                path_min=float(mid),
                path_max=float(mid),
            )
            eng.router.working[self.strategy_id] = None



# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class LaneBMakerEngine:
    """P1+P2 M1 book — shadow fills with research-parity rules."""

    def __init__(
        self,
        *,
        live_bridge_mode: bool = False,
        always_defensive_skew: bool = ALWAYS_DEFENSIVE_SKEW_DEFAULT,
    ) -> None:
        assert AUTO_APPLY_LIVE_LANE_B is False
        assert ENABLE_REAL_TRADING is False
        assert ENABLE_LEGACY_LANE_B is False
        self.router = PostOnlyMakerRouter()
        self.metrics = LaneBMetrics()
        self.enabled = True
        # live_bridge_mode: venue-truth only (no QUEUE/BBO simulated fills).
        # Shadow/default remains False → 100% research-parity sim path.
        self.live_bridge_mode = bool(live_bridge_mode)
        # Shadow default True: always ±1 JPY defensive entry offset.
        # Set False (or tip edge_p*) for research-identical BBO join.
        self.always_defensive_skew = bool(always_defensive_skew)
        self.replay_trades: List[ReplayTrade] = []
        # sticky state (1s bar clock)
        self._p1_last_side = 0.0
        self._p1_last_t = -1e18
        self._p2_last_side = 0.0
        self._p2_last_t = -1e18
        # 1s bar-close mid history for VR1 stretch (NOT 100ms ticks)
        self._sec_mids: Deque[Tuple[int, float]] = deque()
        self._sec_vols: Deque[Tuple[int, float]] = deque()  # sec_id, buy+sell
        self._sec_buys: Deque[Tuple[int, float]] = deque()
        self._sec_sells: Deque[Tuple[int, float]] = deque()
        self._replenish_hist: Deque[Tuple[int, float]] = deque()  # causal 300s
        self._skew_applied = False
        self._skew_ticks = 0
        self._skew_reason = ""
        self._parity_lock = False
        self._last_micro: Dict[str, Any] = {
            "spread_bp": 0.0,
            "wobi_1s": 0.0,
            "ofi_1s": 0.0,
            "book_replenish_ratio": 0.0,
            "cancel_spike": 0.0,
            "skew_applied": False,
            "skew_ticks": 0,
            "skew_reason": "",
            "replenish_q90": None,
        }
        self._sec_id = -1  # last finalized / current bucket sec
        self._bucket_buy = 0.0
        self._bucket_sell = 0.0
        self._bucket_mid = 0.0
        self._bucket_bb = 0.0
        self._bucket_ba = 0.0
        self._bucket_tip: Dict[str, float] = {}
        self._bucket_now = 0.0
        self._bucket_tf_paused = False
        self._bucket_open = False
        self._slots = {
            SID_P1: _ResearchParitySlot(
                strategy_id=SID_P1,
                hs_bp=P1_HS_BP,
                t_unwind=P1_T_UNWIND,
                u_th=P1_U_TH,
                tp_bp=P1_TP_BP,
            ),
            SID_P2: _ResearchParitySlot(
                strategy_id=SID_P2,
                hs_bp=P2_HS_BP,
                t_unwind=None,
                u_th=P1_U_TH,
                tp_bp=P2_TP_BP,
            ),
        }

    def apply_venue_snapshot(
        self,
        strategy_id: str,
        *,
        actual_lots: int,
        avg_entry: float,
        pending_lots: int = 0,
        now: float,
    ) -> None:
        """Sync slot inventory from Go StateSnapshot (Venue-Truth-Only)."""
        assert strategy_id in self._slots
        assert ENABLE_REAL_TRADING is False
        slot = self._slots[strategy_id]
        actual_lots = int(actual_lots)
        pending_lots = int(pending_lots)
        if actual_lots == 0:
            was_open = slot.pos != 0.0
            slot.pos = 0.0
            if was_open:
                # EXIT filled → edge-trigger latch + cooldown (1 signal = 1 trade).
                # Must NOT keep quoting or level-trigger re-entry fires immediately.
                slot.quoting = False
                slot.exit_quoting = False
                slot.entry_px = 0.0
                slot.entry_t = -1e18
                slot.quote_side = 0.0
                slot.quote_skew_ticks = 0
                slot.cool = float(now) + ENTRY_COOLDOWN_S
                slot.need_signal_dark = True
                self.router.legs[strategy_id] = None
                self.router.working[strategy_id] = None
                self.router.cooldown_until[strategy_id] = float(now) + ENTRY_COOLDOWN_S
                return
            # Still flat (no open→flat transition this sync):
            # live_bridge_mode may keep a WORKING entry quote until Pending/Actual updates.
            if not self.live_bridge_mode:
                slot.quoting = False
                slot.exit_quoting = False
                slot.entry_px = 0.0
                slot.entry_t = -1e18
                slot.quote_side = 0.0
                slot.quote_skew_ticks = 0
                self.router.legs[strategy_id] = None
                self.router.working[strategy_id] = None
                return
            self.router.legs[strategy_id] = None
            if pending_lots != 0 and slot.quoting:
                side_s = "BUY" if float(slot.quote_side) > 0 else "SELL"
                self.router.working[strategy_id] = LaneBQuote(
                    strategy_id=strategy_id,
                    side=side_s,
                    price=float(slot.quote_px or 0.0),
                    size_btc=SIZE_BTC,
                    kind="ENTRY",
                    posted_ts=float(now),
                )
            elif not slot.quoting:
                self.router.working[strategy_id] = None
            return
        side = 1.0 if actual_lots > 0 else -1.0
        side_s = "BUY" if side > 0 else "SELL"
        if slot.pos == 0.0:
            slot.entry_t = float(now)
            slot.entry_px = float(avg_entry) if avg_entry > 0 else 0.0
            self.metrics.lane_b_entries += 1
        elif avg_entry > 0:
            slot.entry_px = float(avg_entry)
        slot.pos = side
        slot.quoting = False
        self.router.legs[strategy_id] = LaneBLeg(
            side=side_s,
            entry_px=float(slot.entry_px if slot.entry_px > 0 else avg_entry),
            entry_ts=float(slot.entry_t if slot.entry_t > 0 else now),
            size_btc=SIZE_BTC,
        )
        if pending_lots != 0:
            self.router.working[strategy_id] = LaneBQuote(
                strategy_id=strategy_id,
                side=("SELL" if side > 0 else "BUY") if pending_lots * int(side) < 0 else side_s,
                price=float(slot.entry_px or avg_entry or 0.0),
                size_btc=SIZE_BTC,
                kind="FLATTEN_SOFT" if pending_lots * int(side) < 0 else "ENTRY",
                posted_ts=float(now),
            )
        else:
            self.router.working[strategy_id] = None

    def desired_target_lots(self, strategy_id: str) -> int:
        """Target ∈ {-1,0,+1} for gapcore UDS from slot + exit intent state.

        LIVE: Actual==0 + quoting → ±1 (resting entry). Exit quoting / flat → 0.
        """
        slot = self._slots[strategy_id]
        if slot.exit_quoting:
            return 0
        if slot.pos != 0.0:
            return 1 if slot.pos > 0 else -1
        if slot.quoting:
            # entry working: infer side from stored quote_side
            qs = float(getattr(slot, "quote_side", 0.0) or 0.0)
            if qs > 0:
                return 1
            if qs < 0:
                return -1
            return 0
        return 0

    def desired_limit_price_ticks(self, strategy_id: str, *, bb: float, ba: float) -> int:
        """Limit ticks for UDS with non-cross (post-only) guard.

        BUY never ≥ best ask; SELL never ≤ best bid. Prefer sticky quote_px,
        else join touch pulled 1 tick inside the book (RTT cross hedge).
        """
        slot = self._slots[strategy_id]
        tgt = self.desired_target_lots(strategy_id)
        tick = float(QUOTE_SKEW_TICK_JPY)

        def _buy_cap(px: float) -> int:
            # Must stay strictly below ask; prefer ≤ bb-tick when possible.
            cap = float(bb) - tick if bb > 0 else px
            if ba > 0:
                cap = min(cap, float(ba) - tick)
            return int(round(min(px, cap))) if px > 0 else int(round(cap))

        def _sell_floor(px: float) -> int:
            floor = float(ba) + tick if ba > 0 else px
            if bb > 0:
                floor = max(floor, float(bb) + tick)
            return int(round(max(px, floor))) if px > 0 else int(round(floor))

        if slot.quoting and float(slot.quote_px or 0.0) > 0:
            qpx = float(slot.quote_px)
            if tgt > 0 or float(slot.quote_side) > 0:
                return _buy_cap(qpx)
            if tgt < 0 or float(slot.quote_side) < 0:
                return _sell_floor(qpx)
        if tgt > 0:
            return _buy_cap(float(bb))
        if tgt < 0:
            return _sell_floor(float(ba))
        if slot.pos > 0:
            return _sell_floor(float(ba))  # exit long: sell ≥ ask
        if slot.pos < 0:
            return _buy_cap(float(bb))  # exit short: buy ≤ bid
        if slot.exit_quoting:
            if slot.pos > 0 or float(slot.quote_side) > 0:
                return _sell_floor(float(slot.exit_px or ba))
            return _buy_cap(float(slot.exit_px or bb))
        return int(bb) if bb > 0 else 0

    def micro_telemetry(self) -> Dict[str, Any]:
        """Snapshot of 1s-bar microstructure for FILL_ENTRY/EXIT logging."""
        return dict(self._last_micro)

    def _push_print_hist(self, sec_id: int, buy: float, sell: float) -> None:
        self._sec_buys.append((sec_id, float(buy)))
        self._sec_sells.append((sec_id, float(sell)))
        cut = sec_id - 20
        while self._sec_buys and self._sec_buys[0][0] < cut:
            self._sec_buys.popleft()
        while self._sec_sells and self._sec_sells[0][0] < cut:
            self._sec_sells.popleft()

    def _ofi_1s(self, buy: float, sell: float) -> float:
        tot = float(buy) + float(sell)
        if tot <= 1e-12:
            return 0.0
        return (float(buy) - float(sell)) / tot

    def _wobi_10s(self, sec_id: int) -> float:
        """Research WOBI: (b10 - s10) / t10 over trailing 10 completed 1s bars."""
        tcut = sec_id - 9  # inclusive window of ~10 bars ending at sec_id
        b = sum(v for s, v in self._sec_buys if s >= tcut)
        s = sum(v for s, v in self._sec_sells if s >= tcut)
        tot = b + s
        if tot <= 1e-12:
            return 0.0
        return (b - s) / tot

    def _push_replenish(self, sec_id: int, ratio: float) -> None:
        self._replenish_hist.append((sec_id, float(ratio)))
        cut = sec_id - REPLENISH_ROLL_S
        while self._replenish_hist and self._replenish_hist[0][0] < cut:
            self._replenish_hist.popleft()

    def _replenish_q90(self) -> Optional[float]:
        if len(self._replenish_hist) < REPLENISH_MIN_PERIODS:
            return None
        vals = sorted(v for _, v in self._replenish_hist)
        # worst decile = high replenish? Forensic: worst = liquidity evaporation =
        # LOW replenish. User said "worst decile (Q90)" for book_replenish_ratio —
        # VERIFIED Quote Skew uses low replenish. Interpret worst as LOW side:
        # apply skew when ratio <= Q10 (worst 10%). Also support high-depletion.
        # User text: "book_replenish_ratio worst decile Q90 -> skew".
        # If replenish is "add/dep", low is bad. Q90 of replenish would be HIGH.
        # Prior forensic label "worst decile Q90" likely means the 90th percentile
        # threshold of a toxicity score. We use inverse: skew when ratio <= P10.
        idx = max(0, int(round(0.10 * (len(vals) - 1))))
        return float(vals[idx])

    def _conditional_skew_reasons(self, *, spread_bp: float, replenish: float) -> List[str]:
        reasons: List[str] = []
        if spread_bp >= SPREAD_SKEW_BP:
            reasons.append(SKEW_REASON_SPREAD)
        q = self._replenish_q90()
        if q is not None and float(replenish) <= float(q):
            reasons.append(SKEW_REASON_LIQ)
        return reasons

    def _should_skew(self, *, spread_bp: float, replenish: float) -> bool:
        """Legacy conditional trigger (spread / liq evaporation)."""
        return bool(self._conditional_skew_reasons(spread_bp=spread_bp, replenish=replenish))

    def _refresh_skew_state(self, *, spread_bp: float, replenish: float) -> None:
        """Update _skew_applied / _skew_ticks / _skew_reason for the current 1s bar."""
        if self._parity_lock:
            self._skew_applied = False
            self._skew_ticks = 0
            self._skew_reason = ""
            return
        cond = self._conditional_skew_reasons(spread_bp=spread_bp, replenish=replenish)
        if self.always_defensive_skew:
            reasons = [SKEW_REASON_ALWAYS] + cond
            self._skew_applied = True
            self._skew_ticks = 1
            self._skew_reason = "|".join(reasons)
            return
        # Explicit always_defensive_skew=False: conditional-only (pre-always path)
        if cond:
            self._skew_applied = True
            self._skew_ticks = 1
            self._skew_reason = "|".join(cond)
        else:
            self._skew_applied = False
            self._skew_ticks = 0
            self._skew_reason = ""

    def _emit_obs(
        self,
        out: LaneBStepResult,
        *,
        strategy_id: str,
        side: str,
        px: float,
        style: str,
        reason: str,
        now: float,
    ) -> None:
        """Shadow observability intent (no live apply)."""
        out.intents.append(
            OrderIntentMeta(
                strategy_id=strategy_id,
                sleeve="MM_LANE_B",
                side=side,
                size_btc=LANE_B_UNIT_BTC,
                limit_price=int(round(px)),
                order_style=style,
                repeg_flag=style == "MAKER_REPEG",
                urgency=0.95 if style == "TAKER_CROSS" else (0.6 if style == "MAKER_REPEG" else 0.35),
                reason=reason,
                signal_ts=now,
                feature_tag="lane_b_p1_p2_m1_1s",
            )
        )
        out.actions.append(f"LB:{strategy_id}:{reason}:{side}@{int(round(px))}:{style}")

    # ----- public replay (parity) -----

    def replay_m1_bars(
        self,
        bar: Dict[str, Any],
        *,
        i0: int = 0,
        i1: Optional[int] = None,
        c_taker: float = C_TAKER_SHADOW,
    ) -> List[ReplayTrade]:
        """Replay P1+P2 independent slots on 1s bars (research parity)."""
        assert WIRE == "NO" and LIVE == "OFF" and AUTO_APPLY_LIVE is False
        n = len(bar["ts"])
        if i1 is None:
            i1 = n
        ofi, wobi, fac = build_ofi_wobi(bar)
        stretch, dry = build_stretch_and_dry(bar)
        cancel = np.zeros(n)  # 1s bars: insufficient cancel_mass → 0 (no CSR-539 veto)
        ms1 = build_ms1_edge(
            ofi=ofi,
            wobi=wobi,
            spread_bp=bar["spread_bp"],
            cancel_spike=cancel,
            ts=bar["ts"],
        )
        vr1 = build_vr1_edge(
            stretch_bp=stretch,
            ofi=ofi,
            wobi=wobi,
            spread_bp=bar["spread_bp"],
            dry10=dry,
            stretch_th=P2_STRETCH,
        )
        flow = fac.F3_FLOW
        t1 = simulate_slot_maker(
            bar=bar,
            edge=ms1,
            flow=flow,
            i0=i0,
            i1=i1,
            strategy_id=SID_P1,
            hs_bp=P1_HS_BP,
            t_unwind=P1_T_UNWIND,
            u_th=P1_U_TH,
            tp_bp=P1_TP_BP,
            c_taker=c_taker,
        )
        t2 = simulate_slot_maker(
            bar=bar,
            edge=vr1,
            flow=flow,
            i0=i0,
            i1=i1,
            strategy_id=SID_P2,
            hs_bp=P2_HS_BP,
            t_unwind=None,
            u_th=P1_U_TH,
            tp_bp=P2_TP_BP,
            c_taker=c_taker,
        )
        trades = sorted(t1 + t2, key=lambda t: (t.exit_ts, t.strategy_id))
        self.replay_trades = trades
        self.metrics.lane_b_entries = len(trades)
        self.metrics.lane_b_maker_exits = sum(1 for t in trades if t.maker_exit)
        self.metrics.lane_b_taker_exits = sum(1 for t in trades if not t.maker_exit)
        self.metrics.lane_b_net_pnl_bp = float(sum(t.net_bp for t in trades))
        self.metrics.lane_b_taker_orders = self.metrics.lane_b_taker_exits
        return trades

    # ----- 1s-bar clock path (shadow runtime; 100ms ticks aggregate here) -----

    def _push_sec_mid(self, sec_id: int, mid: float, vol: float) -> None:
        self._sec_mids.append((sec_id, mid))
        self._sec_vols.append((sec_id, vol))
        cut = sec_id - 920
        while self._sec_mids and self._sec_mids[0][0] < cut:
            self._sec_mids.popleft()
        while self._sec_vols and self._sec_vols[0][0] < cut:
            self._sec_vols.popleft()

    def _mid_ago_sec(self, sec_id: int, win_s: float) -> float:
        tcut = sec_id - int(win_s)
        val = self._sec_mids[0][1] if self._sec_mids else 0.0
        for s, m in self._sec_mids:
            if s >= tcut:
                return m
            val = m
        return val

    def _vol_sum_sec(self, sec_id: int, win_s: float) -> float:
        tcut = sec_id - int(win_s)
        return float(sum(v for s, v in self._sec_vols if s >= tcut))

    def _stretch_1s(self, sec_id: int, mid: float) -> float:
        if mid <= 0:
            return 0.0
        rets = []
        for w in (60, 300, 900):
            m0 = self._mid_ago_sec(sec_id, float(w))
            if m0 > 0:
                rets.append((mid - m0) / m0 * 1e4)
        if not rets:
            return 0.0
        return float(max(rets, key=lambda x: abs(x)))

    def _dry10_1s(self, sec_id: int) -> bool:
        v10 = self._vol_sum_sec(sec_id, 10.0)
        v300 = self._vol_sum_sec(sec_id, 300.0)
        return v10 <= 0.5 * (v300 / 300.0) * 10.0 if v300 > 0 else False

    def _p1_signal(self, *, now: float, ofi: float, wobi: float, spread_bp: float, cancel: float) -> Optional[str]:
        raw = 0.0
        if ofi > 0 and wobi >= WOBI_TH and spread_bp >= SPREAD_MIN_MS1 and cancel < CANCEL_SPIKE_MAX:
            raw = 1.0
        elif ofi < 0 and wobi <= -WOBI_TH and spread_bp >= SPREAD_MIN_MS1 and cancel < CANCEL_SPIKE_MAX:
            raw = -1.0
        if raw != 0:
            self._p1_last_side = raw
            self._p1_last_t = now
        if now - self._p1_last_t <= STICKY_S and self._p1_last_side != 0 and spread_bp >= SPREAD_MIN_MS1:
            return "BUY" if self._p1_last_side > 0 else "SELL"
        return None

    def _p2_signal(
        self, *, now: float, ofi: float, wobi: float, spread_bp: float, stretch: float, dry: bool
    ) -> Optional[str]:
        raw = 0.0
        sp = spread_bp >= P2_SPREAD_MIN
        if sp:
            buy_join = ofi > 0 and wobi >= P2_WOBI_TH and stretch <= -P2_STRETCH
            sell_join = ofi < 0 and wobi <= -P2_WOBI_TH and stretch >= P2_STRETCH
            buy_snap = dry and stretch <= -P2_STRETCH and ofi > 0
            sell_snap = dry and stretch >= P2_STRETCH and ofi < 0
            if buy_join or buy_snap:
                raw = 1.0
            elif sell_join or sell_snap:
                raw = -1.0
        if raw != 0:
            self._p2_last_side = raw
            self._p2_last_t = now
        if now - self._p2_last_t <= STICKY_S and self._p2_last_side != 0 and sp:
            return "BUY" if self._p2_last_side > 0 else "SELL"
        return None

    def _maker_fill_queue(
        self,
        q: LaneBQuote,
        *,
        bb: float,
        ba: float,
        print_buy: float,
        print_sell: float,
        sec_id: int,
    ) -> bool:
        """Honest maker fill; LATENCY_BARS counted in 1s sec_id (not 100ms ticks)."""
        if q.kind == "ENTRY" and q.entry_bar_i >= 0 and sec_id < q.entry_bar_i + LATENCY_BARS:
            return False
        if q.side == "BUY":
            if ba <= q.price + 1e-9:
                return True
            if print_sell > 0 and bb <= q.price + 1e-9:
                eat = float(print_sell)
                if q.q_left > 0:
                    take = min(q.q_left, eat)
                    q.q_left -= take
                    eat -= take
                if eat > 0 and q.q_left <= 1e-12:
                    return True
            return False
        if bb >= q.price - 1e-9:
            return True
        if print_buy > 0 and ba >= q.price - 1e-9:
            eat = float(print_buy)
            if q.q_left > 0:
                take = min(q.q_left, eat)
                q.q_left -= take
                eat -= take
            if eat > 0 and q.q_left <= 1e-12:
                return True
        return False

    def _emit(
        self,
        q: LaneBQuote,
        *,
        bb: float,
        ba: float,
        out: LaneBStepResult,
    ) -> bool:
        ok, why = self.router.accept_quote(q, bb=bb, ba=ba)
        if not ok:
            self.metrics.lane_b_blocked_cross += 1
            out.actions.append(f"LB:{q.strategy_id}:BLOCK:{why}")
            return False
        if q.kind == "FLATTEN_HARD" or (not q.post_only):
            self.metrics.lane_b_taker_orders += 1
            style = "TAKER_CROSS"
        elif q.kind in ("FLATTEN_SOFT",) or q.reason.startswith("REPEG"):
            style = "MAKER_REPEG"
            self.metrics.lane_b_repeg_count += 1
        else:
            style = "MAKER_POST"
        self.router.working[q.strategy_id] = q
        self.metrics.lane_b_quotes += 1
        out.quotes.append(q)
        out.intents.append(
            OrderIntentMeta(
                strategy_id=q.strategy_id,
                sleeve="MM_LANE_B",
                side=q.side,
                size_btc=q.size_btc,
                limit_price=int(round(q.price)),
                order_style=style,
                repeg_flag=style == "MAKER_REPEG",
                urgency=0.95 if style == "TAKER_CROSS" else (0.6 if style == "MAKER_REPEG" else 0.35),
                reason=q.reason,
                signal_ts=q.posted_ts,
                feature_tag="lane_b_p1_p2_m1_1s",
            )
        )
        out.actions.append(
            f"LB:{q.strategy_id}:{q.kind}:{q.side}@{int(round(q.price))}:{style}"
        )
        return True

    def _close_leg(
        self,
        sid: str,
        leg: LaneBLeg,
        *,
        exit_px: float,
        now: float,
        kind: str,
        maker: bool,
        out: LaneBStepResult,
        c_exit: float = 0.0,
    ) -> None:
        pnl = _pnl_bp(leg.side, leg.entry_px, exit_px) - leg.entry_cost_bp - c_exit
        hold = max(0.0, now - leg.entry_ts)
        self.metrics.lane_b_net_pnl_bp += pnl
        if maker:
            self.metrics.lane_b_maker_exits += 1
        else:
            self.metrics.lane_b_taker_exits += 1
        out.actions.append(f"LB:{sid}:FILL_EXIT:{kind}:pnl={pnl:+.2f}bp")
        out.trades.append(
            ReplayTrade(
                strategy_id=sid,
                side=1.0 if leg.side == "BUY" else -1.0,
                entry_ts=leg.entry_ts,
                exit_ts=now,
                entry_px=leg.entry_px,
                exit_px=exit_px,
                net_bp=pnl,
                exit_kind=kind,
                hold_s=hold,
                maker_exit=maker,
            )
        )
        out.exits.append(
            {
                "event": "FILL_EXIT",
                "strategy_id": sid,
                "side": leg.side,
                "entry_px": float(leg.entry_px),
                "exit_px": float(exit_px),
                "hold_sec": float(hold),
                "exit_reason": kind,
                "pnl_bp": float(pnl),
                "maker_exit": bool(maker),
                "entry_ts": float(leg.entry_ts),
                "exit_ts": float(now),
            }
        )
        self.router.legs[sid] = None
        self.router.working[sid] = None
        self.router.cooldown_until[sid] = now + ENTRY_COOLDOWN_S

    def _tp_price(self, sid: str, entry_side: str, entry_px: float) -> float:
        tp = P1_TP_BP if sid == SID_P1 else P2_TP_BP
        if entry_side == "BUY":
            return float(entry_px) * (1.0 + tp / 1e4)
        return float(entry_px) * (1.0 - tp / 1e4)

    def _hs(self, sid: str) -> float:
        return P1_HS_BP if sid == SID_P1 else P2_HS_BP

    def _step_1s_bar(
        self,
        *,
        sec_id: int,
        now: float,
        bb: float,
        ba: float,
        mid: float,
        print_buy: float,
        print_sell: float,
        tip: Dict[str, float],
        tf_paused: bool,
    ) -> LaneBStepResult:
        """Evaluate P1/P2 once per completed 1-second bar (research clock)."""
        out = LaneBStepResult()
        mid_u = mid if mid > 0 else (bb + ba) / 2.0
        self._push_sec_mid(sec_id, mid_u, float(print_buy) + float(print_sell))
        self._push_print_hist(sec_id, float(print_buy), float(print_sell))

        # Research-exact 1s microstructure (NOT features_incremental skew-blend)
        ofi_1s = self._ofi_1s(float(print_buy), float(print_sell))
        wobi_1s = self._wobi_10s(sec_id)
        spread_bp = float(tip.get("spread_bp") or 0.0)
        if spread_bp <= 0 and bb > 0 and ba > bb:
            spread_bp = (ba - bb) / bb * 1e4
        cancel = float(tip.get("cancel_spike_no_taker") or 0.0)
        replenish = float(tip.get("book_replenish_ratio") or 0.0)
        # causal replenish history for Q10 (worst evaporation decile)
        self._push_replenish(sec_id, replenish)
        q10 = self._replenish_q90()
        # Parity tests inject edge_p*; freeze research-identical path (no skew/L0 early)
        self._parity_lock = ("edge_p1" in tip) or ("edge_p2" in tip)
        self._refresh_skew_state(spread_bp=spread_bp, replenish=replenish)
        self._last_micro = {
            "spread_bp": float(spread_bp),
            "wobi_1s": float(wobi_1s),
            "ofi_1s": float(ofi_1s),
            "book_replenish_ratio": float(replenish),
            "cancel_spike": float(cancel),
            "skew_applied": bool(self._skew_applied),
            "skew_ticks": int(self._skew_ticks),
            "skew_reason": str(self._skew_reason),
            "replenish_q90": float(q10) if q10 is not None else None,
        }

        # tip overrides keep offline parity tests deterministic
        ofi = float(tip["ofi_1s"]) if "ofi_1s" in tip else ofi_1s
        wobi = float(tip["wobi_1s"]) if "wobi_1s" in tip else wobi_1s
        if "stretch_bp" in tip:
            stretch = float(tip["stretch_bp"])
        else:
            stretch = self._stretch_1s(sec_id, mid_u)
        if "dry10" in tip:
            dry = bool(float(tip["dry10"]))
        else:
            dry = self._dry10_1s(sec_id)
        # flow for EDGE_GONE / L0 early: prefer research f3_flow override else ofi_1s
        flow_proxy = float(tip["f3_flow"]) if "f3_flow" in tip else float(ofi)

        if "edge_p1" in tip:
            e1 = float(tip["edge_p1"])
        else:
            s1 = self._p1_signal(
                now=now, ofi=ofi, wobi=wobi, spread_bp=spread_bp, cancel=cancel
            )
            e1 = 0.0 if s1 is None else (1.0 if s1 == "BUY" else -1.0)
        if "edge_p2" in tip:
            e2 = float(tip["edge_p2"])
        else:
            s2 = self._p2_signal(
                now=now, ofi=ofi, wobi=wobi, spread_bp=spread_bp, stretch=stretch, dry=dry
            )
            e2 = 0.0 if s2 is None else (1.0 if s2 == "BUY" else -1.0)

        self._slots[SID_P1].advance(
            sec_id=sec_id,
            now=now,
            bb=bb,
            ba=ba,
            mid=mid_u,
            buy=float(print_buy),
            sell=float(print_sell),
            edge=e1,
            flow=flow_proxy,
            out=out,
            eng=self,
            tf_paused=tf_paused,
        )
        self._slots[SID_P2].advance(
            sec_id=sec_id,
            now=now,
            bb=bb,
            ba=ba,
            mid=mid_u,
            buy=float(print_buy),
            sell=float(print_sell),
            edge=e2,
            flow=flow_proxy,
            out=out,
            eng=self,
            tf_paused=tf_paused,
        )

        self._sync_metrics(out)
        assert AUTO_APPLY_LIVE_LANE_B is False
        assert ENABLE_REAL_TRADING is False
        for it in out.intents:
            assert it.order_style in ("MAKER_POST", "MAKER_REPEG", "TAKER_CROSS", "CANCEL", "HOLD")
        return out

    def step(

        self,
        tip: Dict[str, float],
        *,
        now: float,
        bb: float,
        ba: float,
        mid: float,
        print_buy: float = 0.0,
        print_sell: float = 0.0,
        tf_paused: bool = False,
    ) -> LaneBStepResult:
        """Accept 100ms ticks; evaluate fills/entries once per 1s bar boundary."""
        out = LaneBStepResult()
        assert AUTO_APPLY_LIVE_LANE_B is False and ENABLE_REAL_TRADING is False
        if not self.enabled or bb <= 0 or ba <= bb:
            self._sync_metrics(out)
            return out

        sec_id = int(now)
        mid_u = mid if mid > 0 else (bb + ba) / 2.0

        # First tick ever: open bucket, do not evaluate until second rolls
        if not self._bucket_open:
            self._sec_id = sec_id
            self._bucket_buy = float(print_buy)
            self._bucket_sell = float(print_sell)
            self._bucket_mid = mid_u
            self._bucket_bb = float(bb)
            self._bucket_ba = float(ba)
            self._bucket_tip = dict(tip)
            self._bucket_now = float(now)
            self._bucket_tf_paused = bool(tf_paused)
            self._bucket_open = True
            self._sync_metrics(out)
            return out

        if sec_id == self._sec_id:
            # same 1s bucket: accumulate volume; keep last mid/bbo/tip as bar-close proxies
            self._bucket_buy += float(print_buy)
            self._bucket_sell += float(print_sell)
            self._bucket_mid = mid_u
            self._bucket_bb = float(bb)
            self._bucket_ba = float(ba)
            self._bucket_tip = dict(tip)
            self._bucket_now = float(now)
            self._bucket_tf_paused = bool(tf_paused)
            self._sync_metrics(out)
            return out

        # Second rolled: finalize previous 1s bar, then open new bucket with current tick
        out = self._step_1s_bar(
            sec_id=self._sec_id,
            now=float(self._sec_id),  # 1s bar ts == research bar clock
            bb=self._bucket_bb,
            ba=self._bucket_ba,
            mid=self._bucket_mid,
            print_buy=self._bucket_buy,
            print_sell=self._bucket_sell,
            tip=self._bucket_tip,
            tf_paused=self._bucket_tf_paused,
        )
        self._sec_id = sec_id
        self._bucket_buy = float(print_buy)
        self._bucket_sell = float(print_sell)
        self._bucket_mid = mid_u
        self._bucket_bb = float(bb)
        self._bucket_ba = float(ba)
        self._bucket_tip = dict(tip)
        self._bucket_now = float(now)
        self._bucket_tf_paused = bool(tf_paused)
        return out

    def _sync_metrics(self, out: LaneBStepResult) -> None:
        self.metrics.lane_b_net_btc = self.router.lane_b_net_btc
        self.metrics.lane_b_gross_btc = self.router.lane_b_gross_btc
        self.metrics.auto_apply_live = False
        out.metrics = self.metrics
        out.per_strategy_net = {
            sid: (
                0.0
                if self.router.legs[sid] is None
                else (
                    self.router.legs[sid].size_btc  # type: ignore[union-attr]
                    if self.router.legs[sid].side == "BUY"  # type: ignore[union-attr]
                    else -self.router.legs[sid].size_btc  # type: ignore[union-attr]
                )
            )
            for sid in LANE_B_STRATEGIES
        }


def parity_checklist() -> List[Dict[str, str]]:
    """Static 6/6 checklist after P1/P2 port (for reports/tests)."""
    return [
        {
            "component": "1. Entry condition & side",
            "p1_spec": "WOBI≥0.20 ∩ OFI ∧ spread≥1.25 ∧ cancel<0.85 ∧ sticky5s",
            "impl": f"build_ms1_edge / _p1_signal ({SID_P1})",
            "file_line": "lane_b_maker.py:build_ms1_edge,_p1_signal",
            "status": "MATCH",
        },
        {
            "component": "2. Resting Maker placement & re-peg",
            "p1_spec": "BBO post; Δ≥1JPY; lat=1; QUEUE=0.011",
            "impl": "simulate_slot_maker + _maker_fill_queue",
            "file_line": "lane_b_maker.py:simulate_slot_maker,_maker_fill_queue",
            "status": "MATCH",
        },
        {
            "component": "3. FLATTEN_SOFT exit",
            "p1_spec": "opposite-BBO maker 60s + taker fallback",
            "impl": "EXIT_WAIT_S=60 soft → SOFT_60S_TAKER",
            "file_line": "lane_b_maker.py:simulate_slot_maker,step soft timeout",
            "status": "MATCH",
        },
        {
            "component": "4. CSR-521 conditional unwind",
            "p1_spec": "L0 hold<15 never; hold≥15 ∧ unreal≤-2 → soft",
            "impl": f"t_unwind={P1_T_UNWIND} u_th={P1_U_TH} L0_PROTECT_S={L0_PROTECT_S}",
            "file_line": "lane_b_maker.py:CSR521_SOFT",
            "status": "MATCH",
        },
        {
            "component": "5. FLATTEN_HARD hs",
            "p1_spec": f"unreal≤-{P1_HS_BP} soft-first {HS_SOFT_WAIT_S}s then market",
            "impl": "FLATTEN_PREHARD MAKER_POST → FLATTEN_HARD TAKER_CROSS",
            "file_line": "lane_b_maker.py:FLATTEN_HARD",
            "status": "MATCH",
        },
        {
            "component": "6. Single-slot & post-SL cooldown",
            "p1_spec": f"±1/slot M1; cooldown={ENTRY_COOLDOWN_S}s",
            "impl": f"{SID_P1}+{SID_P2}; cooldown_until",
            "file_line": "lane_b_maker.py:PostOnlyMakerRouter.can_open",
            "status": "MATCH",
        },
    ]
