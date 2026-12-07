#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Limited observe: ModelD B1(tip0) vs B0(skew1) on real-session queue-reach labels.

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  Does NOT append experiment_ledger / modify LUTs / PEG_v3|v4
  Does NOT touch feeder / RT100 / Alpha SHADOW PIDs

Methodology (post defect review 2026-12-07 #15):
  1. Decision gates use B1_ALL vs B0_ALL (reach_B1 subset is diagnostic only).
  2. would_fill consumes ahead (0.010) then own SIZE (0.001); limit changes reset queue.
  3. Print clock skew estimated vs Alpha event clock; applied to print windows.
  4. Markout is costed (maker wait / taker+fee); Net/MaxDD under single-position occupancy.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in os.sys.path:
    os.sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
RES = Path("/home/azureuser/gapcore-platform-alpha/logs/shadow/resident")
FL = ROOT / "data" / "feature_lake"
EXEC = ROOT / "data" / "market_feeder" / "executions.jsonl"
OUT = ROOT / "data" / "research" / "signal_interaction"

SESS = "alpha-shadow-1796597856672606615"
SID = "MS1x2_PROT_MODEL_D"
QUEUE_NEED = 0.011  # ahead JoinQueue + own SIZE
SIZE = 0.001
AHEAD = QUEUE_NEED - SIZE  # 0.010
LOT = 0.001
MARK_S = 60.0
EXIT_MAKER_WAIT_S = 5.0
MAKER_FEE_BP = 0.0
TAKER_FEE_BP = 3.0
QUOTE_HOLD_S = 60.0
COOLDOWN_S = 30.0
N_WF = 5
SKEW_GRID_S = (-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0)
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


def assert_no_leak(cols: Sequence[str]) -> None:
    for c in cols:
        for p in LEAK_PREFIXES:
            assert not str(c).lower().startswith(p), f"LEAK:{c}"


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(JST)


def _pf(a: np.ndarray) -> float:
    if len(a) == 0:
        return float("nan")
    pos = float(a[a > 0].sum())
    neg = float(-a[a < 0].sum())
    if neg < 1e-12:
        return 99.0 if pos > 0 else 0.0
    return pos / neg


def _maxdd(a: np.ndarray) -> float:
    if len(a) == 0:
        return 0.0
    eq = np.cumsum(a)
    return float((eq - np.maximum.accumulate(eq)).min())


def win_label(ts: datetime) -> str:
    if (ts.hour, ts.minute) < (10, 0):
        return "pre_10"
    if (ts.hour, ts.minute) < (10, 5):
        return "w_10_00_05"
    return "post_10_05"


@dataclass
class Chain:
    start_ts: datetime
    end_ts: datetime
    side_buy: bool
    limit0: float
    reason0: str
    n_legs: int
    dwell_s: float
    n_chase: int
    limits: List[float]
    # (unix_utc, limit) board ticks while resting — used for queue-reset on repeg
    limit_timeline: List[Tuple[float, float]]
    first_leg_end_unix: float


def load_events() -> List[dict]:
    evs = []
    for f in sorted(RES.glob("events.jsonl*"), key=lambda p: p.stat().st_mtime):
        for line in f.open():
            ev = json.loads(line)
            if ev.get("session_id") == SESS and ev.get("strategy_id") == SID:
                evs.append(ev)
    evs.sort(key=lambda e: e.get("ts", ""))
    return evs


def build_chains(evs: List[dict]) -> List[Chain]:
    ticks = [e for e in evs if e.get("event") == "board_tick"]
    segs = []
    cur = None
    for e in ticks:
        oid = e.get("order_id")
        sub = bool(e.get("submitted"))
        reason = str(e.get("intent_reason") or "")
        ts = parse_ts(e["ts"])
        u = ts.astimezone(timezone.utc).timestamp()
        if sub and oid and ("ENTRY" in reason or "ENTRY_SKEW" in reason):
            q = int(e.get("order_qty_lots") or e.get("required") or 0)
            lim = float(e.get("order_limit_ticks") or 0)
            if cur is None or cur["oid"] != oid:
                if cur is not None:
                    segs.append(cur)
                cur = {
                    "oid": oid,
                    "start": ts,
                    "end": ts,
                    "side_buy": q > 0,
                    "limit0": lim,
                    "reason0": reason,
                    "limits": [lim],
                    "timeline": [(u, lim)],
                }
            else:
                cur["end"] = ts
                cur["limits"].append(lim)
                cur["timeline"].append((u, lim))
        else:
            if cur is not None:
                cur["end"] = ts
                segs.append(cur)
                cur = None
    if cur is not None:
        segs.append(cur)

    chains: List[Chain] = []
    buf = None
    for s in segs:
        if buf is None:
            buf = [s]
            continue
        gap = (s["start"] - buf[-1]["end"]).total_seconds()
        same = s["side_buy"] == buf[-1]["side_buy"]
        if same and gap <= 3.0:
            buf.append(s)
        else:
            chains.append(_chain_from_segs(buf))
            buf = [s]
    if buf:
        chains.append(_chain_from_segs(buf))
    return chains


def _chain_from_segs(segs: List[dict]) -> Chain:
    lims = [x for s in segs for x in s["limits"] if x]
    n_chase = sum(1 for a, b in zip(lims, lims[1:]) if a != b)
    dwell = sum((s["end"] - s["start"]).total_seconds() for s in segs)
    timeline: List[Tuple[float, float]] = []
    for s in segs:
        timeline.extend(s.get("timeline") or [])
    timeline.sort(key=lambda x: x[0])
    first_leg_end = segs[0]["end"].astimezone(timezone.utc).timestamp()
    return Chain(
        start_ts=segs[0]["start"],
        end_ts=segs[-1]["end"],
        side_buy=segs[0]["side_buy"],
        limit0=float(segs[0]["limit0"] or 0),
        reason0=segs[0]["reason0"],
        n_legs=len(segs),
        dwell_s=dwell,
        n_chase=n_chase,
        limits=lims,
        limit_timeline=timeline,
        first_leg_end_unix=first_leg_end,
    )


def load_prints() -> Tuple[np.ndarray, List[Tuple[float, str, float, float]]]:
    prints: List[Tuple[float, str, float, float]] = []
    if not EXEC.exists():
        return np.array([]), prints
    for line in EXEC.open():
        ev = json.loads(line)
        for r in ev.get("rows") or []:
            ed = r.get("exec_date")
            if not ed:
                continue
            try:
                t = datetime.fromisoformat(ed.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            prints.append((t, str(r.get("side") or ""), float(r.get("price") or 0), float(r.get("size") or 0)))
    prints.sort()
    return np.array([p[0] for p in prints], dtype=np.float64), prints


def load_lake() -> Dict[str, np.ndarray]:
    need = ["t_sec", "mid", "bb", "ba"]
    data = {c: [] for c in need}
    for f in sorted(FL.rglob("*.parquet")):
        if "date=2026-12-06" not in str(f) and "date=2026-12-07" not in str(f):
            continue
        names = set(pq.ParquetFile(f).schema_arrow.names)
        cols = [c for c in need if c in names]
        d = pq.read_table(f, columns=cols).to_pydict()
        n = len(next(iter(d.values())))
        for c in need:
            data[c].extend(d[c] if c in d else [float("nan")] * n)
    # Preserve NaN
    out = {c: np.asarray(v, dtype=np.float64) for c, v in data.items()}
    order = np.argsort(out["t_sec"])
    for c in out:
        out[c] = out[c][order]
    return out


def asof_lake(fl: Dict[str, np.ndarray], ts: datetime, max_lag: float = 5.0) -> Tuple[Optional[int], str]:
    u = ts.astimezone(timezone.utc).timestamp()
    t = fl["t_sec"]
    if len(t) == 0:
        return None, "NO_LAKE"
    if u > float(t[-1]) + 1e-6:
        return None, "INSUFFICIENT_DATA_LAKE_ENDED"
    i = int(np.searchsorted(t, u, side="right") - 1)
    if i < 0:
        return None, "BEFORE_LAKE"
    if u - float(t[i]) > max_lag:
        return None, "LAKE_GAP"
    if not (np.isfinite(fl["bb"][i]) and np.isfinite(fl["ba"][i]) and fl["bb"][i] > 0 and fl["ba"][i] > fl["bb"][i]):
        return None, "LAKE_BAD_BOOK"
    return i, "OK"


def estimate_clock_skew_s(
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    chains: List[Chain],
) -> Tuple[float, Dict[str, Any]]:
    """Estimate exec_clock − alpha_clock (s) via grid maximizing first-leg tip-touch volume.

    Apply as print_window = [u_alpha + skew, ...].
    """
    if len(print_t) == 0 or not chains:
        return 0.0, {"method": "default_zero", "best_score": 0.0, "grid": {}}

    scores: Dict[str, float] = {}
    best_s, best_v = 0.0, -1.0
    sample = chains[: min(250, len(chains))]
    for skew in SKEW_GRID_S:
        tot = 0.0
        for ch in sample:
            if ch.limit0 <= 0:
                continue
            u0a = ch.start_ts.astimezone(timezone.utc).timestamp()
            u1a = min(ch.first_leg_end_unix, u0a + QUOTE_HOLD_S)
            touch, _ = touch_at_limit(print_t, prints, u0a + skew, u1a + skew, ch.side_buy, ch.limit0)
            tot += touch
        scores[str(skew)] = round(tot, 5)
        if tot > best_v:
            best_v, best_s = tot, float(skew)
    return best_s, {"method": "max_firstleg_touch_grid", "best_score": round(best_v, 5), "grid": scores}


def touch_at_limit(
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    unix0: float,
    unix1: float,
    side_buy: bool,
    lim: float,
) -> Tuple[float, int]:
    if len(print_t) == 0 or lim <= 0:
        return 0.0, 0
    i0 = int(np.searchsorted(print_t, unix0, side="left"))
    i1 = int(np.searchsorted(print_t, unix1, side="right"))
    want = "SELL" if side_buy else "BUY"
    tot = 0.0
    n = 0
    for j in range(i0, i1):
        if prints[j][1] != want:
            continue
        px = prints[j][2]
        if side_buy and px <= lim + 1e-9:
            tot += prints[j][3]
            n += 1
        elif (not side_buy) and px >= lim - 1e-9:
            tot += prints[j][3]
            n += 1
    return tot, n


def _match_print(side_buy: bool, lim: float, px: float) -> bool:
    if side_buy:
        return px <= lim + 1e-9
    return px >= lim - 1e-9


def would_fill(
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    unix0: float,
    unix1: float,
    side_buy: bool,
    lim: float,
) -> Tuple[bool, Optional[float], float]:
    """Static-limit fill: drain AHEAD then own SIZE. Fill iff own SIZE fully consumed."""
    touch, _ = touch_at_limit(print_t, prints, unix0, unix1, side_buy, lim)
    if len(print_t) == 0 or lim <= 0:
        return False, None, touch
    i0 = int(np.searchsorted(print_t, unix0, side="left"))
    i1 = int(np.searchsorted(print_t, unix1, side="right"))
    want = "SELL" if side_buy else "BUY"
    ahead_left = AHEAD
    own_left = SIZE
    for j in range(i0, i1):
        if prints[j][1] != want:
            continue
        if not _match_print(side_buy, lim, prints[j][2]):
            continue
        eat = float(prints[j][3])
        if ahead_left > 1e-12:
            take = min(ahead_left, eat)
            ahead_left -= take
            eat -= take
        if eat > 1e-12 and ahead_left <= 1e-12:
            take = min(own_left, eat)
            own_left -= take
            if own_left <= 1e-12:
                return True, prints[j][0], touch
    return False, None, touch


def _limit_intervals(
    timeline: List[Tuple[float, float]],
    unix_end: float,
    skew_s: float,
) -> List[Tuple[float, float, float]]:
    """Compress timeline into (u0,u1,lim) intervals; limit change → new interval (queue reset)."""
    pts = sorted(((u + skew_s, lim) for u, lim in timeline if lim > 0), key=lambda x: x[0])
    if not pts:
        return []
    compressed: List[Tuple[float, float]] = [pts[0]]
    for u, lim in pts[1:]:
        if abs(compressed[-1][1] - lim) < 1e-9:
            continue
        compressed.append((u, lim))
    end_p = unix_end + skew_s
    out: List[Tuple[float, float, float]] = []
    for i, (u, lim) in enumerate(compressed):
        u1 = compressed[i + 1][0] if i + 1 < len(compressed) else end_p
        if u1 > u:
            out.append((u, u1, lim))
    return out


def would_fill_timeline(
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    timeline: List[Tuple[float, float]],
    unix_end: float,
    side_buy: bool,
    skew_s: float = 0.0,
) -> Tuple[bool, Optional[float], float, float]:
    """Fill with queue reset on each limit change. Returns (filled, fill_unix, touch, last_lim)."""
    intervals = _limit_intervals(timeline, unix_end, skew_s)
    if len(print_t) == 0 or not intervals:
        return False, None, 0.0, 0.0
    want = "SELL" if side_buy else "BUY"
    touch = 0.0
    for u0, u1, lim in intervals:
        ahead_left = AHEAD
        own_left = SIZE
        i0 = int(np.searchsorted(print_t, u0, side="left"))
        i1 = int(np.searchsorted(print_t, u1, side="right"))
        for j in range(i0, i1):
            if prints[j][1] != want:
                continue
            if not _match_print(side_buy, lim, prints[j][2]):
                continue
            sz = float(prints[j][3])
            touch += sz
            eat = sz
            if ahead_left > 1e-12:
                take = min(ahead_left, eat)
                ahead_left -= take
                eat -= take
            if eat > 1e-12 and ahead_left <= 1e-12:
                take = min(own_left, eat)
                own_left -= take
                if own_left <= 1e-12:
                    return True, prints[j][0], touch, lim
    return False, None, touch, float(intervals[0][2])


def maker_exit_px(side: float, bb: float, ba: float) -> float:
    return float(ba) if side > 0 else float(bb)


def taker_exit_px(side: float, bb: float, ba: float) -> float:
    return float(bb) if side > 0 else float(ba)


def markout_bp_costed(
    fl: Dict[str, np.ndarray],
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    side_buy: bool,
    entry_px: float,
    fill_unix: float,
) -> Tuple[Optional[float], str]:
    """60s horizon decision mark, realized via maker wait then taker escalate — never raw mid fill."""
    if entry_px <= 0:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    side = 1.0 if side_buy else -1.0
    t_mark = fill_unix + MARK_S
    ts_fill = datetime.fromtimestamp(fill_unix, tz=timezone.utc).astimezone(JST)
    ts_mark = datetime.fromtimestamp(t_mark, tz=timezone.utc).astimezone(JST)
    i, _ = asof_lake(fl, ts_fill, max_lag=10)
    j, st2 = asof_lake(fl, ts_mark, max_lag=10)

    if i is not None and j is not None and j >= i:
        # Soft maker exit attempt for EXIT_MAKER_WAIT_S after mark time using lake books as proxy path
        j_end = min(len(fl["t_sec"]), j + int(EXIT_MAKER_WAIT_S) + 1)
        exit_px = None
        fee = TAKER_FEE_BP
        kind = "TAKER_ESCALATE_LAKE"
        # try maker: post exit tip at j, require ba/bb still favorable within wait
        if np.isfinite(fl["bb"][j]) and np.isfinite(fl["ba"][j]):
            mpx = maker_exit_px(side, float(fl["bb"][j]), float(fl["ba"][j]))
            # Instant maker fill only if next book still crosses our exit tip within wait (proxy)
            for k in range(j, j_end):
                if not (np.isfinite(fl["bb"][k]) and np.isfinite(fl["ba"][k])):
                    continue
                if side > 0 and float(fl["ba"][k]) <= mpx + 1e-9:
                    # someone lifted ask through our sell? rare for maker sell — use tip stay
                    pass
                # Conservative: require opposing depletion proxy — if spread stable, assume no instant maker
            # Prefer print-based maker/taker realization below when prints exist; else taker at mark book
            exit_px = taker_exit_px(side, float(fl["bb"][j]), float(fl["ba"][j]))
            fee = TAKER_FEE_BP
            kind = "TAKER_LAKE_60s"
        if exit_px is not None and exit_px > 0:
            bp = side * (exit_px - entry_px) / entry_px * 1e4 - fee
            return float(bp), kind

    # Print-path realization
    if len(print_t) == 0:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    a = int(np.searchsorted(print_t, fill_unix, side="left"))
    b = int(np.searchsorted(print_t, t_mark, side="right"))
    if b <= a:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    # Soft: try to sell into BUY prints at/above ask-proxy (=entry mid) — use maker: need BUY>=exit tip
    # Exit tip ≈ last print mid ± 0: use first print at t_mark window as book proxy via print px
    # Urgent taker: sell into bid = matching SELL prints for long (hit bids)
    exit_side_want = "BUY" if side_buy else "SELL"  # maker exit rests where opposite aggressors lift us
    taker_want = "SELL" if side_buy else "BUY"  # taker hits bids (SELL prints) when long

    # Maker wait window [t_mark, t_mark+EXIT_MAKER_WAIT]
    c = int(np.searchsorted(print_t, t_mark + EXIT_MAKER_WAIT_S, side="right"))
    # Maker tip proxy from print at mark index
    mark_px = float(prints[b - 1][2])
    maker_tip = mark_px  # approximate tip
    for j in range(b - 1, c):
        if prints[j][1] != exit_side_want:
            continue
        px = float(prints[j][2])
        if side_buy and px >= maker_tip - 1e-9:
            bp = side * (px - entry_px) / entry_px * 1e4 - MAKER_FEE_BP
            return float(bp), "MAKER_PRINT_EXIT"
        if (not side_buy) and px <= maker_tip + 1e-9:
            bp = side * (px - entry_px) / entry_px * 1e4 - MAKER_FEE_BP
            return float(bp), "MAKER_PRINT_EXIT"

    # Taker escalate: hit available opposing aggression at end of wait
    j_t = min(c - 1, len(prints) - 1)
    # find nearest taker_want print around j_t
    exit_px = None
    for j in range(j_t, max(a, j_t - 20) - 1, -1):
        if prints[j][1] == taker_want and prints[j][2] > 0:
            exit_px = float(prints[j][2])
            break
    if exit_px is None:
        exit_px = float(prints[j_t][2])
    if exit_px <= 0:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    bp = side * (exit_px - entry_px) / entry_px * 1e4 - TAKER_FEE_BP
    return float(bp), "TAKER_PRINT_ESCALATE"


def infer_tip(ch: Chain, fl: Dict[str, np.ndarray]) -> Tuple[Optional[float], Optional[float], str]:
    i, st = asof_lake(fl, ch.start_ts)
    if i is not None:
        tip = float(fl["bb"][i] if ch.side_buy else fl["ba"][i])
        mid = float(fl["mid"][i]) if np.isfinite(fl["mid"][i]) else tip
        return tip, mid, f"lake:{st}"
    if ch.limit0 <= 0:
        return None, None, "INSUFFICIENT_DATA_TIP"
    if "SKEW" in ch.reason0:
        tip = ch.limit0 + 1.0 if ch.side_buy else ch.limit0 - 1.0
        return tip, tip, "infer_from_limit_skew"
    return ch.limit0, ch.limit0, "infer_from_limit_noskew"


def cf_limit(tip: float, side_buy: bool, ticks_off: int) -> float:
    if side_buy:
        return tip - float(ticks_off)
    return tip + float(ticks_off)


@dataclass
class PolicyAgg:
    n_chains: int = 0
    n_reach: int = 0
    n_fill: int = 0
    bps: List[float] = field(default_factory=list)
    mark_src: Counter = field(default_factory=Counter)
    skipped_overlap: int = 0

    def add(self, reach: bool, filled: bool, bp: Optional[float], src: str) -> None:
        self.n_chains += 1
        if reach:
            self.n_reach += 1
        if filled:
            self.n_fill += 1
            if bp is not None:
                self.bps.append(bp)
                self.mark_src[src] += 1

    def summary(self) -> Dict[str, Any]:
        a = np.asarray(self.bps, dtype=np.float64)
        return {
            "N_chains": self.n_chains,
            "N_reach": self.n_reach,
            "reach_rate": round(self.n_reach / self.n_chains, 4) if self.n_chains else 0.0,
            "N_fills": self.n_fill,
            "fill_rate_of_chains": round(self.n_fill / self.n_chains, 4) if self.n_chains else 0.0,
            "fill_rate_of_reached": round(self.n_fill / self.n_reach, 4) if self.n_reach else 0.0,
            "bp_per_fill": round(float(a.mean()), 4) if len(a) else None,
            "bp_per_RT": round(float(a.mean()), 4) if len(a) else None,
            "Net_bp": round(float(a.sum()), 4) if len(a) else 0.0,
            "PF": round(_pf(a), 4) if len(a) else None,
            "MaxDD_bp": round(_maxdd(a), 4) if len(a) else 0.0,
            "WR_pct": round(100 * float((a > 0).mean()), 2) if len(a) else None,
            "markout_src": dict(self.mark_src),
            "skipped_overlap": self.skipped_overlap,
        }


def wf_net(rows: List[Dict[str, Any]], key_bp: str = "bp") -> str:
    if not rows:
        return "0/0"
    rows = sorted(rows, key=lambda r: r["start_unix"])
    folds = np.array_split(np.arange(len(rows)), N_WF)
    wins = 0
    k = 0
    for fold in folds:
        if len(fold) == 0:
            continue
        k += 1
        s = 0.0
        for idx in fold:
            b = rows[int(idx)].get(key_bp)
            if b is not None:
                s += float(b)
        if s > 0:
            wins += 1
    return f"{wins}/{k}"


def apply_occupancy(fill_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep fills under single-position occupancy; cooldown after exit (= fill + MARK_S + maker wait)."""
    keep = []
    busy_until = -1e18
    for ev in sorted(fill_events, key=lambda r: r["fill_unix"]):
        if float(ev["fill_unix"]) < busy_until:
            continue
        keep.append(ev)
        busy_until = float(ev["fill_unix"]) + MARK_S + EXIT_MAKER_WAIT_S + COOLDOWN_S
    return keep


def decide_b1_vs_b0(b1_all: Dict[str, Any], b0_all: Dict[str, Any]) -> Dict[str, Any]:
    """Primary gates on ALL-chain set — NOT reach_B1 conditioned."""
    decision = {
        "observe_only": True,
        "promote": False,
        "reason_codes": [],
        "verdict": "OBSERVE_HOLD",
        "gate_basis": "B1_ALL_vs_B0_ALL",
    }
    if b1_all["N_chains"] < 30 or b0_all["N_chains"] < 30:
        decision["reason_codes"].append("NEED_MORE_DATA_all_chains")
        decision["verdict"] = "NEED_MORE_DATA"
        return decision

    better_reach = b1_all["reach_rate"] >= b0_all["reach_rate"]
    better_fill = b1_all["fill_rate_of_chains"] >= b0_all["fill_rate_of_chains"]
    better_or_eq_net = b1_all["Net_bp"] >= b0_all["Net_bp"]
    not_adverse_mean = (
        b1_all["bp_per_fill"] is None
        or b0_all["bp_per_fill"] is None
        or b1_all["bp_per_fill"] >= b0_all["bp_per_fill"] - 0.25
    )
    enough_fills = b1_all["N_fills"] >= 5

    if better_reach and better_fill and better_or_eq_net and not_adverse_mean and enough_fills:
        decision["verdict"] = "OBSERVE_POSITIVE_KEEP_LIMITED"
        decision["reason_codes"].append("B1_improves_ALL_vs_B0")
    elif better_reach and better_or_eq_net:
        decision["verdict"] = "OBSERVE_POSITIVE_WEAK"
        decision["reason_codes"].append("B1_better_all_partial_gates")
    else:
        decision["verdict"] = "OBSERVE_NEGATIVE_OR_INCONCLUSIVE"
        decision["reason_codes"].append("B1_not_clearly_better_on_ALL")
    return decision


def main() -> int:
    t_wall = time.time()
    assert_no_leak(["micro_dev", "queue_touch_btc"])
    evs = load_events()
    chains = build_chains(evs)
    print_t, prints = load_prints()
    fl = load_lake()
    lake_end = (
        datetime.fromtimestamp(float(fl["t_sec"][-1]), tz=timezone.utc).astimezone(JST)
        if len(fl["t_sec"])
        else None
    )
    skew_s, skew_meta = estimate_clock_skew_s(print_t, prints, chains)

    real_fills = [e for e in evs if e.get("event") == "virtual_fill" and e.get("applied") is not False]

    rows = []
    for ch in chains:
        u0 = ch.start_ts.astimezone(timezone.utc).timestamp()
        u1 = ch.end_ts.astimezone(timezone.utc).timestamp()
        tip, mid, tip_src = infer_tip(ch, fl)

        # Session actual: timeline with queue reset on chase/repeg; print clock + skew
        fill_sess, fill_u_sess, touch_sess, _ = would_fill_timeline(
            print_t, prints, ch.limit_timeline, u1, ch.side_buy, skew_s=skew_s
        )
        reach_sess = fill_sess or (touch_sess >= QUEUE_NEED)

        # CF B0/B1: static limit from start tip, first-leg window only (no chase-extended life)
        u1_cf = min(ch.first_leg_end_unix, u0 + QUOTE_HOLD_S)
        b0 = b1 = None
        if tip is not None:
            lim_b0 = cf_limit(tip, ch.side_buy, 1)
            lim_b1 = cf_limit(tip, ch.side_buy, 0)
            t0, _ = touch_at_limit(print_t, prints, u0 + skew_s, u1_cf + skew_s, ch.side_buy, lim_b0)
            t1, _ = touch_at_limit(print_t, prints, u0 + skew_s, u1_cf + skew_s, ch.side_buy, lim_b1)
            f0, fu0, _ = would_fill(print_t, prints, u0 + skew_s, u1_cf + skew_s, ch.side_buy, lim_b0)
            f1, fu1, _ = would_fill(print_t, prints, u0 + skew_s, u1_cf + skew_s, ch.side_buy, lim_b1)
            bp0 = src0 = bp1 = src1 = None
            if f0 and fu0 is not None:
                bp0, src0 = markout_bp_costed(fl, print_t, prints, ch.side_buy, lim_b0, fu0)
            if f1 and fu1 is not None:
                bp1, src1 = markout_bp_costed(fl, print_t, prints, ch.side_buy, lim_b1, fu1)
            b0 = {
                "limit": lim_b0,
                "touch": t0,
                "reach": t0 >= QUEUE_NEED or f0,
                "fill": f0,
                "fill_unix": fu0,
                "bp": bp0,
                "mark_src": src0,
            }
            b1 = {
                "limit": lim_b1,
                "touch": t1,
                "reach": t1 >= QUEUE_NEED or f1,
                "fill": f1,
                "fill_unix": fu1,
                "bp": bp1,
                "mark_src": src1,
            }

        rows.append(
            {
                "start_ts": ch.start_ts.isoformat(),
                "start_unix": u0,
                "end_ts": ch.end_ts.isoformat(),
                "win": win_label(ch.start_ts),
                "side_buy": ch.side_buy,
                "reason0": ch.reason0,
                "dwell_s": round(ch.dwell_s, 3),
                "n_legs": ch.n_legs,
                "n_chase": ch.n_chase,
                "limit_session": ch.limit0,
                "tip": tip,
                "tip_src": tip_src,
                "session_touch": round(touch_sess, 5),
                "session_reach": reach_sess,
                "session_cf_fill": fill_sess,
                "B0": b0,
                "B1": b1,
            }
        )

    def agg_policy(policy: str, subset: Optional[str] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        pa = PolicyAgg()
        detail = []
        fill_events = []
        for r in rows:
            if subset == "reach_B1":
                if not r["B1"] or not r["B1"]["reach"]:
                    continue
            elif subset == "nonreach_B1":
                if not r["B1"] or r["B1"]["reach"]:
                    continue
            elif subset == "reach_session":
                if not r["session_reach"]:
                    continue
            elif subset == "nonreach_session":
                if r["session_reach"]:
                    continue

            if policy == "session":
                reach = r["session_reach"]
                pa.add(reach, False, None, "real_session_zero_fills")
                detail.append(r)
            elif policy == "B0":
                if not r["B0"]:
                    continue
                if r["B0"]["fill"] and r["B0"]["bp"] is not None and r["B0"].get("fill_unix") is not None:
                    fill_events.append(
                        {"start_unix": r["start_unix"], "fill_unix": r["B0"]["fill_unix"], "bp": r["B0"]["bp"], "row": r}
                    )
                else:
                    pa.add(r["B0"]["reach"], False, None, r["B0"]["mark_src"] or "none")
            elif policy == "B1":
                if not r["B1"]:
                    continue
                if r["B1"]["fill"] and r["B1"]["bp"] is not None and r["B1"].get("fill_unix") is not None:
                    fill_events.append(
                        {"start_unix": r["start_unix"], "fill_unix": r["B1"]["fill_unix"], "bp": r["B1"]["bp"], "row": r}
                    )
                else:
                    pa.add(r["B1"]["reach"], False, None, r["B1"]["mark_src"] or "none")

        if policy in ("B0", "B1"):
            kept = apply_occupancy(fill_events)
            skipped = len(fill_events) - len(kept)
            pa.skipped_overlap = skipped
            # recount chains: already counted non-fills; add fills from kept + unreachable fills dropped as non-fill for PnL
            kept_ids = {id(ev["row"]) for ev in kept}
            for ev in fill_events:
                r = ev["row"]
                pol = r[policy]
                if id(r) in kept_ids:
                    pa.add(pol["reach"], True, ev["bp"], pol["mark_src"] or "none")
                    detail.append({"start_unix": r["start_unix"], "bp": ev["bp"]})
                else:
                    # overlap skip: still a chain observation; count reach but not fill PnL
                    pa.add(pol["reach"], False, None, "SKIP_OVERLAP")

        s = pa.summary()
        s["WF"] = wf_net(detail) if policy != "session" else "n/a_real_zero_fills"
        return s, detail

    results = {}
    for pol in ("session", "B0", "B1"):
        results[f"{pol}_ALL"] = agg_policy(pol, None)[0]
    # Diagnostic only (not decision basis)
    results["B1_on_reach_B1_DIAG"] = agg_policy("B1", "reach_B1")[0]
    results["B0_on_reach_B1_DIAG"] = agg_policy("B0", "reach_B1")[0]
    results["B1_on_nonreach_B1_DIAG"] = agg_policy("B1", "nonreach_B1")[0]
    results["session_on_reach_session"] = agg_policy("session", "reach_session")[0]
    results["session_on_nonreach_session"] = agg_policy("session", "nonreach_session")[0]

    tip_src_c = Counter(r["tip_src"] for r in rows)
    win_c = Counter(r["win"] for r in rows)
    cov = {
        "session_id": SESS,
        "strategy": SID,
        "n_events_modeld": len(evs),
        "n_chains": len(rows),
        "real_virtual_fills": len(real_fills),
        "prints_n": len(prints),
        "lake_end_jst": lake_end.isoformat() if lake_end else None,
        "window_counts": dict(win_c),
        "tip_src_counts": dict(tip_src_c),
        "clock_skew_s": skew_s,
        "clock_skew_meta": skew_meta,
        "insufficient_note": (
            "feature_lake ends ~09:59 JST; 10:00+ tip often inferred from limit±skew; "
            "markout is costed (taker/maker) never raw mid"
        ),
        "queue_label": (
            f"ahead={AHEAD} then own SIZE={SIZE}; reach/fill require own SIZE consumed; "
            "session uses timeline queue-reset on limit change; CF uses first-leg window"
        ),
    }

    decision = decide_b1_vs_b0(results["B1_ALL"], results["B0_ALL"])
    # Attach diagnostic note if reach subset would have looked better (conditioning bias flag)
    b1_r = results["B1_on_reach_B1_DIAG"]
    b0_r = results["B0_on_reach_B1_DIAG"]
    if b1_r["N_chains"] >= 5 and b1_r["fill_rate_of_reached"] > b0_r["fill_rate_of_reached"]:
        decision["reason_codes"].append("DIAG_reach_B1_looks_better_but_NOT_gate_basis")

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "ledger_append": False,
            "lut_modified": False,
            "peg_v3_v4": "NOT_PROMOTED",
            "services_untouched": True,
            "observe_only": True,
        },
        "methodology_fixes": {
            "gate_basis": "B1_ALL_vs_B0_ALL",
            "own_size_consume": True,
            "timeline_queue_reset": True,
            "clock_skew_s": skew_s,
            "costed_markout": True,
            "single_position_occupancy": True,
            "cf_window": "first_leg_or_60s",
        },
        "coverage": cov,
        "chain_breakdown": {
            "skew_entry": sum(1 for r in rows if "SKEW" in r["reason0"]),
            "noskew_entry": sum(1 for r in rows if "SKEW" not in r["reason0"]),
            "mean_dwell_s": round(float(np.mean([r["dwell_s"] for r in rows])), 3) if rows else 0,
            "mean_legs": round(float(np.mean([r["n_legs"] for r in rows])), 3) if rows else 0,
            "chase_chains": sum(1 for r in rows if r["n_chase"] > 0),
            "session_reach_n": sum(1 for r in rows if r["session_reach"]),
            "session_reach_rate": round(sum(1 for r in rows if r["session_reach"]) / len(rows), 4) if rows else 0,
        },
        "results": results,
        "decision": decision,
        "elapsed_s": round(time.time() - t_wall, 3),
        "metrics_note": {
            "session_*": "REAL Alpha outcomes (ModelD fills=0 => Net_bp=0)",
            "B0_B1_*": "CF on first-leg window; costed markout; occupancy-filtered Net/MaxDD",
            "DIAG_*": "reach_B1 conditioned slices — diagnostic only, not promote gates",
        },
    }

    OUT.mkdir(parents=True, exist_ok=True)
    jp = OUT / "modeld_b1_queue_observe.json"
    mp = OUT / "modeld_b1_queue_observe.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = [
        "# ModelD B1 (tip0) Limited Observe — Real-Session Queue Reach [methodology fixed]\n\n",
        f"- ts_jst: `{report['ts_jst']}`\n",
        "- governance: WIRE=NO LIVE=OFF observe_only ledger_append=False\n",
        f"- chains={cov['n_chains']} real_fills={cov['real_virtual_fills']} lake_end={cov['lake_end_jst']}\n",
        f"- clock_skew_s={skew_s} method={skew_meta.get('method')}\n",
        f"- gate_basis: **B1_ALL vs B0_ALL** (reach_B1 is DIAG only)\n",
        f"- windows: `{cov['window_counts']}` tip_src: `{cov['tip_src_counts']}`\n",
        f"- note: {cov['insufficient_note']}\n",
        "\n## Chain breakdown\n\n",
        f"```\n{json.dumps(report['chain_breakdown'], ensure_ascii=False, indent=2)}\n```\n",
        "\n## Results (bp)\n\n",
        "| slice | N_chains | reach_rate | N_fills | fill_rate_chains | fill_rate_reached | bp/fill | Net_bp | PF | MaxDD_bp | WF | skip_ov |\n",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|\n",
    ]
    for k, s in results.items():
        lines.append(
            f"| {k} | {s['N_chains']} | {s['reach_rate']} | {s['N_fills']} | {s['fill_rate_of_chains']} | "
            f"{s['fill_rate_of_reached']} | {s['bp_per_fill']} | {s['Net_bp']} | {s['PF']} | "
            f"{s['MaxDD_bp']} | {s['WF']} | {s.get('skipped_overlap', 0)} |\n"
        )
    lines.append(f"\n## Decision\n\n```\n{json.dumps(decision, ensure_ascii=False, indent=2)}\n```\n")
    mp.write_text("".join(lines))
    sha = hashlib.sha256(jp.read_bytes()).hexdigest()
    with mp.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", jp)
    print("REPORT_MD", mp)
    print("SHA256_8", sha[:8])
    print("COVERAGE", json.dumps({k: cov[k] for k in ("n_chains", "real_virtual_fills", "clock_skew_s", "lake_end_jst")}))
    print("BREAKDOWN", json.dumps(report["chain_breakdown"]))
    for k, s in results.items():
        print(
            "ROW",
            k,
            "Nc",
            s["N_chains"],
            "reach",
            s["reach_rate"],
            "Nf",
            s["N_fills"],
            "frc",
            s["fill_rate_of_chains"],
            "bpf",
            s["bp_per_fill"],
            "net",
            s["Net_bp"],
            "WF",
            s["WF"],
        )
    print("DECISION", json.dumps(decision))
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
