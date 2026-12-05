#!/usr/bin/env python3
"""Phase-X Execution Feasibility. TF2BP_v1 signal frozen.

Same bars. No EXIT rule, mom_dead, SELL, or 10s-bar change. No LIVE, no orders.
MARKET uses the locked 0.954 + 0.883 = 1.84bp haircut.
Passive numbers come from the public print tape, not from a new entry rule.
"""
from __future__ import annotations

import json
import statistics as st
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "tf2bp_shadow"
EXECS = AG / "data" / "market_feeder" / "executions.jsonl"
OUT = AG / "data" / "mm_research" / "tf2b10_execution_feasibility.json"

JST = timezone(timedelta(hours=9))
THR = 0.55
ENTRY_DRAG = 0.9538503996231581
EXIT_DRAG = 0.8831240961777338
COST = 1.84
ENTRY_LIFE_S = 10.0
EXIT_LIFE_S = 10.0
HOLD_S = 60.0

# (epoch, side, price, size) side is taker side
Print = Tuple[float, str, float, float]


def r4(v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    return round(float(v), 4)


def mean(xs: List[float]) -> Optional[float]:
    return st.mean(xs) if xs else None


def pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    i = (len(ys) - 1) * p / 100.0
    lo = int(i)
    hi = min(lo + 1, len(ys) - 1)
    f = i - lo
    return ys[lo] * (1 - f) + ys[hi] * f


def epoch_of(ts: str) -> float:
    if ts.endswith("Z"):
        base = ts[:-1]
        if "." in base:
            dt = datetime.strptime(base[:26], "%Y-%m-%dT%H:%M:%S.%f")
        else:
            dt = datetime.strptime(base[:19], "%Y-%m-%dT%H:%M:%S")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    raw = ts.replace("+09:00", "").replace("+0900", "")
    if "." in raw:
        dt = datetime.strptime(raw[:26], "%Y-%m-%dT%H:%M:%S.%f")
    else:
        dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S")
    return dt.replace(tzinfo=JST).timestamp()


def load_jsonl(path: Path) -> List[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def load_shadow(kind: str) -> List[dict]:
    root = SHADOW / kind
    rows: List[dict] = []
    for p in sorted(root.rglob("*.jsonl")):
        rows.extend(load_jsonl(p))
    return rows


def load_prints() -> List[Print]:
    out: List[Print] = []
    with EXECS.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            for row in rec.get("rows") or []:
                ts = row.get("exec_date")
                px = row.get("price")
                sz = row.get("size")
                side = row.get("side")
                if not ts or px is None or sz is None or side not in ("BUY", "SELL"):
                    continue
                out.append((epoch_of(ts), side, float(px), float(sz)))
    out.sort(key=lambda x: x[0])
    return out


def window(prints: List[Print], t0: float, t1: float) -> List[Print]:
    i = bisect_left(prints, (t0, "", 0.0, 0.0))
    j = bisect_right(prints, (t1, "Z", 0.0, 0.0))
    return prints[i:j]


def summarize(name: str, execs: List[float], fills: int, signals: int) -> Dict:
    sd = st.pstdev(execs) if len(execs) > 1 else None
    se = (sd / (len(execs) ** 0.5)) if sd is not None else None
    return {
        "name": name,
        "signals": signals,
        "fills": fills,
        "fill_rate": r4(fills / signals if signals else None),
        "exec_bp_if_filled": r4(mean(execs)),
        "exec_sd_bp": r4(sd),
        "exec_se_bp": r4(se),
        "exec_bp_per_signal_skip0": r4((sum(execs) / signals) if signals else None),
    }


def main() -> None:
    outcomes = {
        r["observation_id"]: r
        for r in load_shadow("outcomes")
        if r.get("observation_id")
    }
    quotes: Dict[float, Tuple[float, float, float]] = {}
    bars = []
    for r in load_shadow("observations"):
        bid_q = float(r.get("best_bid") or 0)
        ask_q = float(r.get("best_ask") or 0)
        mid_q = float(r.get("mid") or 0)
        if bid_q > 0 and ask_q > 0 and mid_q > 0:
            quotes[round(epoch_of(r["timestamp"]), 0)] = (bid_q, ask_q, mid_q)
        if float(r.get("raw_ask_score") or 0) < THR:
            continue
        out = outcomes.get(r.get("observation_id"))
        if not out:
            continue
        cell = (out.get("futures") or {}).get("h60") or {}
        fut = cell.get("future_mid")
        mid60 = cell.get("future_return_bp")
        if fut is None or mid60 is None:
            continue
        bid = float(r.get("best_bid") or 0)
        ask = float(r.get("best_ask") or 0)
        mid = float(r.get("mid") or 0)
        if bid <= 0 or ask <= 0 or mid <= 0 or ask <= bid:
            continue
        ts = epoch_of(r["timestamp"])
        quotes[round(ts, 0)] = (bid, ask, mid)
        bars.append({
            "ts": ts,
            "day": (r.get("timestamp") or "")[:10],
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "bid_sz": float(r.get("best_bid_size") or 0),
            "spread_bp": (ask - bid) / mid * 1e4,
            "mid60": float(mid60),
            "fut": float(fut),
        })
    bars.sort(key=lambda z: z["ts"])

    prints = load_prints()
    tape0 = prints[0][0] if prints else 0.0
    tape1 = prints[-1][0] if prints else 0.0

    market_all: List[float] = []
    mid_all: List[float] = []
    half_all: List[float] = []
    ceil_entry: List[float] = []
    ceil_both: List[float] = []
    by_day_market: Dict[str, List[float]] = {}

    # tape models
    touch_exec: List[float] = []
    clear_exec: List[float] = []
    midnear_exec: List[float] = []
    maker_hybrid: List[float] = []
    maker_pure: List[float] = []
    maker60: List[float] = []
    market_on_maker60: List[float] = []
    touch_n = clear_n = mid_n = maker_exit_n = maker60_n = 0
    covered = 0
    covered_market: List[float] = []
    covered_mid: List[float] = []
    covered_half: List[float] = []

    for b in bars:
        half = b["spread_bp"] / 2.0
        mkt = b["mid60"] - COST
        market_all.append(mkt)
        mid_all.append(b["mid60"])
        half_all.append(half)
        by_day_market.setdefault(b["day"], []).append(mkt)
        # 100% fill at the bid, same market exit. No queue, no extra selection.
        ceil_entry.append((b["fut"] - b["bid"]) / b["bid"] * 1e4 - EXIT_DRAG)
        q60 = quotes.get(round(b["ts"] + HOLD_S, 0))
        if q60 is not None:
            ask60 = q60[1]
            ceil_both.append((ask60 - b["bid"]) / b["bid"] * 1e4)

        if not (tape0 <= b["ts"] and b["ts"] + HOLD_S + EXIT_LIFE_S <= tape1):
            continue
        # Require prints in the entry window so a hole is not counted as a miss.
        entry_prints = window(prints, b["ts"], b["ts"] + ENTRY_LIFE_S)
        if not entry_prints:
            continue
        covered += 1
        covered_market.append(mkt)
        covered_mid.append(b["mid60"])
        covered_half.append(half)

        sell_sz = 0.0
        sold_through = False
        any_sell = False
        for t, side, px, sz in entry_prints:
            if side != "SELL":
                continue
            any_sell = True
            if px <= b["bid"]:
                sold_through = True
                sell_sz += sz
        if sold_through:
            touch_n += 1
            touch_exec.append((b["fut"] - b["bid"]) / b["bid"] * 1e4 - EXIT_DRAG)
        if sold_through and sell_sz + 1e-12 >= b["bid_sz"] and b["bid_sz"] > 0:
            clear_n += 1
            clear_exec.append((b["fut"] - b["bid"]) / b["bid"] * 1e4 - EXIT_DRAG)
        if any_sell:
            # Buy limit stepped to mid becomes the new best bid. Next taker sell hits it.
            mid_n += 1
            midnear_exec.append(b["mid60"] - EXIT_DRAG)

        if sold_through:
            # Rest the sell at the ask quoted at entry. Hold the 60s bet.
            # Filled only if a taker buy lifts that ask in the 10s after the mark.
            exit_prints = window(prints, b["ts"] + HOLD_S, b["ts"] + HOLD_S + EXIT_LIFE_S)
            lifted = any(side == "BUY" and px >= b["ask"] for _, side, px, _ in exit_prints)
            if lifted:
                maker_exit_n += 1
                maker_pure.append((b["ask"] - b["bid"]) / b["bid"] * 1e4)
                maker_hybrid.append((b["ask"] - b["bid"]) / b["bid"] * 1e4)
            else:
                maker_hybrid.append((b["fut"] - b["bid"]) / b["bid"] * 1e4 - EXIT_DRAG)
            q60 = quotes.get(round(b["ts"] + HOLD_S, 0))
            if q60 is not None:
                ask60 = q60[1]
                lifted60 = any(side == "BUY" and px + 1e-9 >= ask60 for _, side, px, _ in exit_prints)
                if lifted60:
                    maker60_n += 1
                    maker60.append((ask60 - b["bid"]) / b["bid"] * 1e4)
                    market_on_maker60.append(mkt)

    def block(execs: List[float], fills: int, signals: int, name: str) -> Dict:
        return summarize(name, execs, fills, signals)

    market_mean = mean(market_all)
    maker_hold = mean(maker60)
    # Headline maker: buy the bid only if a sell prints through it, sell the ask
    # that is there 60s later only if a buy lifts that ask. Same 60s hold.
    # Entry-only passive with a market exit is reported, and is not this headline.
    mkt_same = mean(market_on_maker60)
    if maker_hold is None or maker60_n < 30:
        case = "INCONCLUSIVE_DATA_GAP"
        case_reason = "Not enough post-only round trips at the 60s ask."
    elif maker_hold > 0.15 and (mkt_same or 0) < 0:
        case = "CASE_A_EXECUTION"
        case_reason = "Passive 60s round trip is positive while MARKET on the same fills is negative."
    elif maker_hold < -0.50:
        case = "CASE_B_SIGNAL"
        case_reason = "Passive 60s round trip stays clearly negative. The forecast, not the take, is the loss."
    else:
        case = "EXECUTION_ERASES_THE_LOSS_NO_POSITIVE_EDGE"
        case_reason = (
            "Passive 60s round trip is about zero, not +0.30 and not -1.10. "
            "Taking liquidity explains the MARKET loss. It does not leave a positive edge."
        )

    report = {
        "title": "TF2B10.0 Phase-X Execution Feasibility",
        "case": case,
        "case_reason": case_reason,
        "signal": "TF2BP_v1 raw_ask_score>=0.55 frozen. No new entry rule.",
        "cost_locked": {
            "entry_drag_bp": ENTRY_DRAG,
            "exit_drag_bp": EXIT_DRAG,
            "roundtrip_bp": COST,
            "market_exec": "mid60 - 1.84",
            "refit": False,
        },
        "frozen_reference": {
            "mid60_bp": 0.17,
            "exec60_bp": -1.67,
            "note": "Prior lock. Not recomputed. Same-bar comparisons below use this study's own mid60.",
        },
        "all_baseline_bars": {
            "n": len(bars),
            "days": sorted(by_day_market),
            "mid60": r4(mean(mid_all)),
            "half_spread_bp_mean": r4(mean(half_all)),
            "half_spread_bp_p50": r4(pct(half_all, 50)),
            "market_exec60": r4(market_mean),
            "ceiling_bid_entry_market_exit": r4(mean(ceil_entry)),
            "ceiling_bid_to_ask60_both_filled": r4(mean(ceil_both)),
            "ceiling_n_both": len(ceil_both),
            "by_day_market_exec60": {k: {"n": len(v), "exec60": r4(mean(v))} for k, v in sorted(by_day_market.items())},
            "note": "Ceilings assume every signal fills at the quote. They are not a fill model.",
        },
        "tape": {
            "prints": len(prints),
            "start_jst": datetime.fromtimestamp(tape0, JST).isoformat() if prints else None,
            "end_jst": datetime.fromtimestamp(tape1, JST).isoformat() if prints else None,
            "covered_signals": covered,
            "market_exec60": r4(mean(covered_market)),
            "mid60": r4(mean(covered_mid)),
            "half_spread_bp": r4(mean(covered_half)),
            "models": [
                block(covered_market, covered, covered, "MARKET entry + MARKET exit"),
                block(touch_exec, touch_n, covered, "best bid passive, sell printed <= bid, MARKET exit"),
                block(clear_exec, clear_n, covered, "best bid passive, bid size cleared, MARKET exit"),
                block(midnear_exec, mid_n, covered, "mid-near limit, any taker sell, MARKET exit"),
                block(maker_hybrid, touch_n, covered, "post-only entry, maker exit if ask lifted else MARKET exit"),
                block(maker_pure, maker_exit_n, touch_n, "spread scalp at the entry ask, not the 60s hold"),
                block(maker60, maker60_n, covered, "post-only buy at bid, post-only sell at the 60s ask"),
                {
                    "name": "MARKET on the same 60s maker fills",
                    "signals": covered,
                    "fills": maker60_n,
                    "fill_rate": r4(maker60_n / covered if covered else None),
                    "exec_bp_if_filled": r4(mean(market_on_maker60)),
                    "exec_bp_per_signal_skip0": None,
                },
            ],
        },
        "definitions": {
            "best_bid_passive": "Rest buy at the signal bid for 10s. Fill if a taker sell prints at or below that bid.",
            "queue_clear": "Same, and sold size at or below the bid is at least the displayed bid size.",
            "mid_near": "Rest buy at mid for 10s. The order is the new best bid, so any taker sell fills it at mid.",
            "maker_exit": "After a bid fill, rest the sell at the entry ask until 10s after the 60s mark. If it does not lift, pay the locked exit drag against the 60s mid.",
            "pure_both": "Buy the bid and sell the entry ask. This earns the spread by identity when both fill. It is not the 60s signal.",
            "not_done": ["EXIT rule change", "mom_dead change", "SELL strategy", "10s bar change", "LIVE restart", "real orders", "TF2BP_v1 edit"],
        },
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        "case": case,
        "n": len(bars),
        "mid": report["all_baseline_bars"]["mid60"],
        "half": report["all_baseline_bars"]["half_spread_bp_mean"],
        "market": report["all_baseline_bars"]["market_exec60"],
        "ceil_entry": report["all_baseline_bars"]["ceiling_bid_entry_market_exit"],
        "ceil_both": report["all_baseline_bars"]["ceiling_bid_to_ask60_both_filled"],
        "covered": covered,
        "covered_market": report["tape"]["market_exec60"],
        "models": report["tape"]["models"],
        "by_day": report["all_baseline_bars"]["by_day_market_exec60"],
    }, indent=2))


if __name__ == "__main__":
    main()
