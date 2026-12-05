#!/usr/bin/env python3
"""MS1 Soft EV scorecard BT — observe only · Economic_PASS=NO.

Scores _live_long_ev (wobi≥0.20 ∧ ofi≥0) at True→False (EV_GONE onset):
  exit_help_bp = -(mid_t - mid0)/mid0 * 1e4   # price drop helps long EXIT
  flicker = Soft recovers within 1s/3s/5s
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
)
from antigravity.quant_pipeline.wobimm3_policy import FAVORABLE_WOBI  # noqa: E402

FAVORABLE_OFI = 0.0
EV_HOLD_OFI = 0.05
MK_HORIZONS = (0.5, 1.0, 3.0, 10.0)
FLICKER_TS = (1.0, 3.0, 5.0)


def soft_ev(wobi: float, ofi: float) -> bool:
    return float(wobi) >= FAVORABLE_WOBI and float(ofi) >= FAVORABLE_OFI


def hard_ev(wobi: float, ofi: float) -> bool:
    return float(wobi) >= FAVORABLE_WOBI and float(ofi) >= EV_HOLD_OFI


def break_tag(wobi: float, ofi: float) -> str:
    ofi_break = float(ofi) < FAVORABLE_OFI
    wobi_break = float(wobi) < FAVORABLE_WOBI
    if ofi_break and wobi_break:
        return "BOTH"
    if ofi_break:
        return "OFI_BREAK"
    if wobi_break:
        return "WOBI_BREAK"
    return "NONE"


def ofi_slice(ofi: float) -> str:
    if ofi < -0.05:
        return "ofi_lt_-0.05"
    if ofi < 0.0:
        return "ofi_-0.05_0"
    return "ofi_ge_0"


def wobi_slice(wobi: float) -> str:
    if wobi < 0.0:
        return "wobi_lt_0"
    if wobi < FAVORABLE_WOBI:
        return "wobi_0_0.20"
    return "wobi_ge_0.20"


def _book_apply(book: Dict[float, float], levels: List[Dict[str, Any]]) -> None:
    for lv in levels or []:
        px = float(lv.get("price") or 0.0)
        sz = float(lv.get("size") or 0.0)
        if px <= 0:
            continue
        if sz <= 0:
            book.pop(px, None)
        else:
            book[px] = sz


def _top(book: Dict[float, float], side: str, n: int = 8) -> List[Dict[str, float]]:
    if not book:
        return []
    keys = sorted(book.keys(), reverse=(side == "bid"))[:n]
    return [{"price": k, "size": book[k]} for k in keys]


@dataclass
class Onset:
    t0: float
    mid0: float
    wobi: float
    ofi: float
    tag: str
    ofi_sl: str
    wobi_sl: str
    hard_at_onset: bool
    help: Dict[float, Optional[float]] = field(default_factory=dict)
    flicker: Dict[float, bool] = field(default_factory=dict)
    recovered: bool = False


@dataclass
class Agg:
    n: int = 0
    sum_help: Dict[float, float] = field(default_factory=lambda: defaultdict(float))
    n_help: Dict[float, int] = field(default_factory=lambda: defaultdict(int))
    wins_1s: int = 0
    flicker: Dict[float, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, o: Onset) -> None:
        self.n += 1
        for dt, h in o.help.items():
            if h is None:
                continue
            self.sum_help[dt] += h
            self.n_help[dt] += 1
            if dt == 1.0 and h > 0:
                self.wins_1s += 1
        for t, hit in o.flicker.items():
            if hit:
                self.flicker[t] += 1

    def report(self) -> Dict[str, Any]:
        n = self.n
        out: Dict[str, Any] = {
            "n": n,
            "judge": "UNJUDGED" if n < 20 else "OK",
        }
        for dt in MK_HORIZONS:
            nh = self.n_help.get(dt, 0)
            key = f"ev_help_{str(dt).replace('.', 'p')}s"
            out[key] = round(self.sum_help[dt] / nh, 4) if nh else None
            out[f"n_help_{str(dt).replace('.', 'p')}s"] = nh
        out["wr_help_1s"] = round(100.0 * self.wins_1s / self.n_help.get(1.0, 1), 2) if self.n_help.get(1.0) else None
        for t in FLICKER_TS:
            out[f"flicker_{str(t).replace('.', 'p')}s_pct"] = (
                round(100.0 * self.flicker[t] / n, 2) if n else None
            )
        return out


def mid_at(hist: Deque[Tuple[float, float]], target: float, tol: float = 0.40) -> Optional[float]:
    best = None
    best_d = 1e9
    for t, m in hist:
        d = abs(t - target)
        if d < best_d:
            best_d = d
            best = m
    if best is None or best_d > tol:
        return None
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--dates",
        default="2026-11-03,2026-11-04,2026-11-05,2026-11-06,2026-11-07,2026-11-08,2026-11-09,2026-11-10,2026-11-11",
    )
    ap.add_argument("--min-dt-ms", type=int, default=250)
    ap.add_argument(
        "--out",
        default=str(AG / "data/mm_research/ms1_wobi_live/soft_ev_scorecard.json"),
    )
    args = ap.parse_args()
    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    raw_root = AG / "data" / "market_feeder" / "raw"

    engine = WOBIDirectionalEngine3(depth_k=6, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3)
    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    last_sample_ms = 0
    mid_hist: Deque[Tuple[float, float]] = deque()
    pending: List[Onset] = []
    closed: List[Onset] = []
    prev_soft: Optional[bool] = None
    snaps = 0
    onsets = 0

    def settle(now: float, force: bool = False) -> None:
        nonlocal pending
        keep: List[Onset] = []
        for o in pending:
            age = now - o.t0
            # markouts
            for dt in MK_HORIZONS:
                if dt in o.help:
                    continue
                if age + 1e-9 < dt and not force:
                    continue
                m = mid_at(mid_hist, o.t0 + dt)
                if m is None or o.mid0 <= 0:
                    o.help[dt] = None
                else:
                    mk = (m - o.mid0) / o.mid0 * 1e4
                    o.help[dt] = -mk  # exit_help
            # flicker windows
            for t in FLICKER_TS:
                if t not in o.flicker:
                    if o.recovered and age >= 0:
                        # recovered flag set when Soft flipped True; age at recover checked below
                        pass
            done = force or (age >= MK_HORIZONS[-1] and all(dt in o.help for dt in MK_HORIZONS))
            if done:
                for t in FLICKER_TS:
                    o.flicker.setdefault(t, False)
                closed.append(o)
            else:
                keep.append(o)
        pending = keep

    def on_soft_true(now: float) -> None:
        for o in pending:
            if o.recovered:
                continue
            age = now - o.t0
            o.recovered = True
            for t in FLICKER_TS:
                o.flicker[t] = age <= t + 1e-9

    for date in dates:
        path = raw_root / f"date={date}" / "raw.jsonl"
        if not path.exists():
            print(f"MISS {path}", file=sys.stderr)
            continue
        print(f"READ {path}", flush=True)
        prev_soft = None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                wall_ms = int(o.get("recv_wall_ms") or 0)
                if wall_ms <= 0:
                    continue
                payload = o.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = str(o.get("kind") or "")
                pl_bids = payload.get("bids") or []
                pl_asks = payload.get("asks") or []
                if not pl_bids and not pl_asks and kind != "snapshot":
                    continue
                if kind == "snapshot":
                    bids = {}
                    asks = {}
                _book_apply(bids, pl_bids)
                _book_apply(asks, pl_asks)

                if last_sample_ms and wall_ms - last_sample_ms < args.min_dt_ms:
                    continue
                last_sample_ms = wall_ms
                now = wall_ms / 1000.0

                tb = _top(bids, "bid")
                ta = _top(asks, "ask")
                if not tb or not ta:
                    continue
                bb, ba = float(tb[0]["price"]), float(ta[0]["price"])
                if bb <= 0 or ba <= 0 or ba <= bb:
                    continue
                mid = 0.5 * (bb + ba)
                mid_hist.append((now, mid))
                while mid_hist and now - mid_hist[0][0] > 15.0:
                    mid_hist.popleft()

                eng = engine.update_and_evaluate(tb, ta, bb, ba, now=now) or {}
                ofi = float(eng.get("recent_ofi") or 0.0)
                wobi = float(eng.get("wobi") or 0.0)
                s = soft_ev(wobi, ofi)
                snaps += 1

                if prev_soft is True and s is False:
                    # GONE onset
                    onset = Onset(
                        t0=now,
                        mid0=mid,
                        wobi=wobi,
                        ofi=ofi,
                        tag=break_tag(wobi, ofi),
                        ofi_sl=ofi_slice(ofi),
                        wobi_sl=wobi_slice(wobi),
                        hard_at_onset=hard_ev(wobi, ofi),
                    )
                    pending.append(onset)
                    onsets += 1
                elif prev_soft is False and s is True:
                    on_soft_true(now)

                prev_soft = s
                settle(now)

        if mid_hist:
            settle(mid_hist[-1][0] + 12.0, force=True)
        pending.clear()

    # Aggregate
    overall = Agg()
    by_tag: Dict[str, Agg] = defaultdict(Agg)
    by_ofi: Dict[str, Agg] = defaultdict(Agg)
    by_wobi: Dict[str, Agg] = defaultdict(Agg)
    for o in closed:
        overall.add(o)
        by_tag[o.tag].add(o)
        by_ofi[o.ofi_sl].add(o)
        by_wobi[o.wobi_sl].add(o)

    # Validity read (descriptive only)
    rep = overall.report()
    ev1 = rep.get("ev_help_1p0s")
    fl1 = rep.get("flicker_1p0s_pct")
    fl3 = rep.get("flicker_3p0s_pct")
    validity = "UNJUDGED"
    note = ""
    if overall.n >= 20 and ev1 is not None and fl1 is not None:
        if ev1 > 0.15 and fl1 < 40.0:
            validity = "SUPPORTIVE"
            note = "help>0.15bp @1s and flicker_1s<40% — Soft usable as exit trigger (not PASS)"
        elif ev1 <= 0.0:
            validity = "ADVERSE"
            note = (
                "EV_help_1s≤0 — after Soft GONE, mid tends to rise (EXIT hurts long). "
                f"flicker_1s={fl1}% flicker_3s={fl3}% — thrash/recovery common"
            )
        elif ev1 <= 0.05 and (fl1 >= 40.0 or (fl3 is not None and fl3 >= 55.0)):
            validity = "WEAK_NOISY"
            note = "help≈0 and high flicker — Soft is thrash fuel, not predictive EXIT"
        elif fl1 >= 50.0 or (fl3 is not None and fl3 >= 60.0):
            validity = "FLICKERY"
            note = "high recover rate — EXIT latch needed even if mean help mild"
        else:
            validity = "MIXED"
            note = "no clear edge; do not Economic_PASS; prefer latch over threshold tweak"

    out = {
        "dates": dates,
        "min_dt_ms": args.min_dt_ms,
        "snaps": snaps,
        "onsets": onsets,
        "closed": len(closed),
        "soft_def": f"wobi>={FAVORABLE_WOBI} && ofi>={FAVORABLE_OFI}",
        "hard_def": f"wobi>={FAVORABLE_WOBI} && ofi>={EV_HOLD_OFI}",
        "yardstick": "exit_help_bp = -mk_bp (long); primary EV_help_1s",
        "overall": overall.report(),
        "by_break_tag": {k: v.report() for k, v in sorted(by_tag.items())},
        "by_ofi_slice": {k: v.report() for k, v in sorted(by_ofi.items())},
        "by_wobi_slice": {k: v.report() for k, v in sorted(by_wobi.items())},
        "validity": validity,
        "validity_note": note,
        "economic_pass": False,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"WROTE {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
