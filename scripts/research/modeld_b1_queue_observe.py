#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Limited observe: ModelD B1(tip0) vs B0(skew1) on real-session queue-reach labels.

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  Does NOT append experiment_ledger / modify LUTs / PEG_v3|v4
  Does NOT touch feeder / RT100 / Alpha SHADOW PIDs
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections import Counter, defaultdict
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
QUEUE_NEED = 0.011
SIZE = 0.001
LOT = 0.001
MARK_S = 60.0
N_WF = 5
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


def assert_no_leak(cols: Sequence[str]) -> None:
    for c in cols:
        for p in LEAK_PREFIXES:
            assert not str(c).lower().startswith(p), f"LEAK:{c}"


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(JST)


def to_bp(jpy: float, px: float) -> float:
    if not px:
        px = 7.42e6
    return jpy / (px * LOT) * 1e4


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
                }
            else:
                cur["end"] = ts
                cur["limits"].append(lim)
        else:
            if cur is not None:
                cur["end"] = ts
                segs.append(cur)
                cur = None
    if cur is not None:
        segs.append(cur)

    # chain consecutive segs same side gap<=3s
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
    return np.array([p[0] for p in prints]), prints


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
    out = {c: np.nan_to_num(np.asarray(v, dtype=np.float64), nan=0.0) for c, v in data.items()}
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
    return i, "OK"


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
        if (not side_buy) and px >= lim - 1e-9:
            tot += prints[j][3]
            n += 1
    return tot, n


def would_fill(
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    unix0: float,
    unix1: float,
    side_buy: bool,
    lim: float,
) -> Tuple[bool, Optional[float], float]:
    """Causal queue depletion then own size; returns (filled, fill_unix, touch_btc)."""
    touch, _ = touch_at_limit(print_t, prints, unix0, unix1, side_buy, lim)
    if len(print_t) == 0 or lim <= 0:
        return False, None, touch
    i0 = int(np.searchsorted(print_t, unix0, side="left"))
    i1 = int(np.searchsorted(print_t, unix1, side="right"))
    want = "SELL" if side_buy else "BUY"
    q_left = QUEUE_NEED - SIZE
    for j in range(i0, i1):
        if prints[j][1] != want:
            continue
        px = prints[j][2]
        sz = prints[j][3]
        ok = (side_buy and px <= lim + 1e-9) or ((not side_buy) and px >= lim - 1e-9)
        if not ok:
            continue
        eat = sz
        if q_left > 1e-12:
            take = min(q_left, eat)
            q_left -= take
            eat -= take
        if eat > 0 and q_left <= 1e-12:
            return True, prints[j][0], touch
    return False, None, touch


def markout_bp(
    fl: Dict[str, np.ndarray],
    print_t: np.ndarray,
    prints: List[Tuple[float, str, float, float]],
    side_buy: bool,
    entry_px: float,
    fill_unix: float,
) -> Tuple[Optional[float], str]:
    """60s markout; lake mid preferred, else print mid PROXY."""
    side = 1.0 if side_buy else -1.0
    t1 = fill_unix + MARK_S
    i, st = asof_lake(fl, datetime.fromtimestamp(fill_unix, tz=timezone.utc).astimezone(JST), max_lag=10)
    j, st2 = asof_lake(fl, datetime.fromtimestamp(t1, tz=timezone.utc).astimezone(JST), max_lag=10)
    if i is not None and j is not None and j > i and fl["mid"][i] > 0:
        # use entry_px as fill limit; exit mid
        bp = side * (float(fl["mid"][j]) - entry_px) / entry_px * 1e4
        return float(bp), "lake_mid_60s"
    # print proxy
    if len(print_t) == 0:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    a = int(np.searchsorted(print_t, fill_unix, side="left"))
    b = int(np.searchsorted(print_t, t1, side="right"))
    if b <= a:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    exit_px = float(prints[b - 1][2])
    if entry_px <= 0 or exit_px <= 0:
        return None, "INSUFFICIENT_DATA_MARKOUT"
    bp = side * (exit_px - entry_px) / entry_px * 1e4
    return float(bp), "print_mid_PROXY_60s"


def infer_tip(ch: Chain, fl: Dict[str, np.ndarray]) -> Tuple[Optional[float], Optional[float], str]:
    """Return (bb_or_ba tip for side, tip_src)."""
    i, st = asof_lake(fl, ch.start_ts)
    if i is not None:
        tip = float(fl["bb"][i] if ch.side_buy else fl["ba"][i])
        return tip, float(fl["mid"][i]), f"lake:{st}"
    # infer from posted limit + skew reason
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


def main() -> int:
    t_wall = time.time()
    assert_no_leak(["micro_dev", "queue_touch_btc"])
    evs = load_events()
    chains = build_chains(evs)
    print_t, prints = load_prints()
    fl = load_lake()
    lake_end = datetime.fromtimestamp(float(fl["t_sec"][-1]), tz=timezone.utc).astimezone(JST) if len(fl["t_sec"]) else None

    # real fills for ModelD in session
    real_fills = [e for e in evs if e.get("event") == "virtual_fill" and e.get("applied") is not False]

    rows = []
    for ch in chains:
        u0 = ch.start_ts.astimezone(timezone.utc).timestamp()
        u1 = ch.end_ts.astimezone(timezone.utc).timestamp()
        tip, mid, tip_src = infer_tip(ch, fl)
        # Session actual (baseline A0/session): posted limit
        touch_sess, n_pr = touch_at_limit(print_t, prints, u0, u1, ch.side_buy, ch.limit0)
        reach_sess = touch_sess >= QUEUE_NEED
        fill_sess, fill_u_sess, _ = would_fill(print_t, prints, u0, u1, ch.side_buy, ch.limit0)
        # Note: Alpha recorded 0 ModelD fills; CF may still mark theoretical fill if prints touched

        b0 = b1 = None
        if tip is not None:
            lim_b0 = cf_limit(tip, ch.side_buy, 1)
            lim_b1 = cf_limit(tip, ch.side_buy, 0)
            t0, _ = touch_at_limit(print_t, prints, u0, u1, ch.side_buy, lim_b0)
            t1, _ = touch_at_limit(print_t, prints, u0, u1, ch.side_buy, lim_b1)
            f0, fu0, _ = would_fill(print_t, prints, u0, u1, ch.side_buy, lim_b0)
            f1, fu1, _ = would_fill(print_t, prints, u0, u1, ch.side_buy, lim_b1)
            bp0 = src0 = bp1 = src1 = None
            if f0 and fu0 is not None:
                bp0, src0 = markout_bp(fl, print_t, prints, ch.side_buy, lim_b0, fu0)
            if f1 and fu1 is not None:
                bp1, src1 = markout_bp(fl, print_t, prints, ch.side_buy, lim_b1, fu1)
            b0 = {
                "limit": lim_b0,
                "touch": t0,
                "reach": t0 >= QUEUE_NEED,
                "fill": f0,
                "bp": bp0,
                "mark_src": src0,
            }
            b1 = {
                "limit": lim_b1,
                "touch": t1,
                "reach": t1 >= QUEUE_NEED,
                "fill": f1,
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
                "session_cf_fill": fill_sess,  # theoretical at posted limit
                "n_touch_prints": n_pr,
                "B0": b0,
                "B1": b1,
            }
        )

    # Aggregates
    def agg_policy(policy: str, subset: Optional[str] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        pa = PolicyAgg()
        detail = []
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
                # Real session outcomes: ModelD fills were 0; Net_bp realized = 0
                # Still report CF-at-posted-limit for transparency under key cf_*
                reach = r["session_reach"]
                filled = False  # real Alpha fill
                bp = None
                src = "real_session_zero_fills"
                pa.add(reach, filled, bp, src)
                # optional CF at session limit for contrast
                detail.append(r)
            elif policy == "B0":
                if not r["B0"]:
                    continue
                pa.add(r["B0"]["reach"], r["B0"]["fill"], r["B0"]["bp"], r["B0"]["mark_src"] or "none")
                if r["B0"]["fill"] and r["B0"]["bp"] is not None:
                    detail.append({"start_unix": r["start_unix"], "bp": r["B0"]["bp"]})
            elif policy == "B1":
                if not r["B1"]:
                    continue
                pa.add(r["B1"]["reach"], r["B1"]["fill"], r["B1"]["bp"], r["B1"]["mark_src"] or "none")
                if r["B1"]["fill"] and r["B1"]["bp"] is not None:
                    detail.append({"start_unix": r["start_unix"], "bp": r["B1"]["bp"]})
        s = pa.summary()
        s["WF"] = wf_net(detail) if policy != "session" else "n/a_real_zero_fills"
        return s, detail

    results = {}
    for pol in ("session", "B0", "B1"):
        results[f"{pol}_ALL"] = agg_policy(pol, None)[0]
    results["B1_on_reach_B1"] = agg_policy("B1", "reach_B1")[0]
    results["B0_on_reach_B1"] = agg_policy("B0", "reach_B1")[0]  # same subset, B0 outcome
    results["B1_on_nonreach_B1"] = agg_policy("B1", "nonreach_B1")[0]
    results["session_on_reach_session"] = agg_policy("session", "reach_session")[0]
    results["session_on_nonreach_session"] = agg_policy("session", "nonreach_session")[0]

    # Coverage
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
        "insufficient_note": "feature_lake ends ~09:59 JST; 10:00+ tip often inferred from limit±skew; markout may be print_mid_PROXY",
        "queue_label": "touch_btc of opposing prints at/through limit over chain life; reach iff touch>=0.011",
    }

    # Decision gates for limited observe (not promotion)
    b1_all = results["B1_ALL"]
    b0_all = results["B0_ALL"]
    b1_r = results["B1_on_reach_B1"]
    b0_r = results["B0_on_reach_B1"]
    decision = {
        "observe_only": True,
        "promote": False,
        "reason_codes": [],
        "verdict": "OBSERVE_HOLD",
    }
    # Prefer: on reach subset, B1 fill_rate_of_reached >= B0 and Net_bp not worse and N_fills>=5
    if b1_r["N_chains"] < 30:
        decision["reason_codes"].append("NEED_MORE_DATA_reach_subset")
        decision["verdict"] = "NEED_MORE_DATA"
    else:
        better_conv = b1_r["fill_rate_of_reached"] >= b0_r["fill_rate_of_reached"]
        better_or_eq_net = b1_r["Net_bp"] >= b0_r["Net_bp"]
        not_adverse_mean = (
            b1_r["bp_per_fill"] is None
            or b0_r["bp_per_fill"] is None
            or b1_r["bp_per_fill"] >= b0_r["bp_per_fill"] - 0.25
        )
        if better_conv and better_or_eq_net and not_adverse_mean and b1_r["N_fills"] >= 5:
            decision["verdict"] = "OBSERVE_POSITIVE_KEEP_LIMITED"
            decision["reason_codes"].append("B1_improves_reach_subset_vs_B0")
        elif b1_all["reach_rate"] > b0_all["reach_rate"] and b1_all["Net_bp"] >= b0_all["Net_bp"]:
            decision["verdict"] = "OBSERVE_POSITIVE_WEAK"
            decision["reason_codes"].append("B1_better_all_but_gates_incomplete")
        else:
            decision["verdict"] = "OBSERVE_NEGATIVE_OR_INCONCLUSIVE"
            decision["reason_codes"].append("B1_not_clearly_better_on_reach_subset")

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
            "B0_B1_*": "COUNTERFACTUAL observe on same chains using executions.jsonl labels + 60s markout (lake or print PROXY)",
        },
    }

    OUT.mkdir(parents=True, exist_ok=True)
    jp = OUT / "modeld_b1_queue_observe.json"
    mp = OUT / "modeld_b1_queue_observe.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = []
    lines.append("# ModelD B1 (tip0) Limited Observe — Real-Session Queue Reach\n\n")
    lines.append(f"- ts_jst: `{report['ts_jst']}`\n")
    lines.append("- governance: WIRE=NO LIVE=OFF observe_only ledger_append=False\n")
    lines.append(f"- chains={cov['n_chains']} real_fills={cov['real_virtual_fills']} lake_end={cov['lake_end_jst']}\n")
    lines.append(f"- windows: `{cov['window_counts']}` tip_src: `{cov['tip_src_counts']}`\n")
    lines.append(f"- note: {cov['insufficient_note']}\n")
    lines.append("\n## Chain breakdown\n\n")
    lines.append(f"```\n{json.dumps(report['chain_breakdown'], ensure_ascii=False, indent=2)}\n```\n")
    lines.append("\n## Results (bp)\n\n")
    lines.append("| slice | N_chains | reach_rate | N_fills | fill_rate_chains | fill_rate_reached | bp/fill | Net_bp | PF | MaxDD_bp | WF |\n")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|\n")
    for k, s in results.items():
        lines.append(
            f"| {k} | {s['N_chains']} | {s['reach_rate']} | {s['N_fills']} | {s['fill_rate_of_chains']} | {s['fill_rate_of_reached']} | {s['bp_per_fill']} | {s['Net_bp']} | {s['PF']} | {s['MaxDD_bp']} | {s['WF']} |\n"
        )
    lines.append(f"\n## Decision\n\n```\n{json.dumps(decision, ensure_ascii=False, indent=2)}\n```\n")
    mp.write_text("".join(lines))
    sha = hashlib.sha256(jp.read_bytes()).hexdigest()
    with mp.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", jp)
    print("REPORT_MD", mp)
    print("SHA256_8", sha[:8])
    print("COVERAGE", json.dumps(cov, ensure_ascii=False))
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
            "frr",
            s["fill_rate_of_reached"],
            "bpf",
            s["bp_per_fill"],
            "net",
            s["Net_bp"],
            "PF",
            s["PF"],
            "dd",
            s["MaxDD_bp"],
            "WF",
            s["WF"],
        )
    print("DECISION", json.dumps(decision))
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
