#!/usr/bin/env python3
"""Which entry-time market state reaches +5bp on TF2BP_v1.

Population: dryrun TF2BP BUY paired with the next TF2BP exit, joined to the
last shadow observation at or before the entry (within 20s).

Reach means the exit machine armed: fade_tp, trail, or be_stop. Those three
require bar-high MFE of at least 5bp. mom_dead does not.

Market features are read at that prior bar. Ask score and P2 are reported
as reference rows and are not eligible for the repeat call. Tercile cuts
come from the earlier half of trades only. A feature repeats only when the
high tercile and the low tercile differ by at least 15 percentage points
on the early half and again on the late half, with at least 25 trades in
each of those four cells. No rule is installed.
"""

from __future__ import annotations

import json
import math
import statistics
from pathlib import Path

from tf2b10_mfe_state import OBS_DIRS, ROOT, bisect_left, load_mids, obs_ts, parse_trades

OUT = ROOT / "data/mm_research/tf2b10_mfe_reach.json"
ARMED = {"fade_tp", "trail", "be_stop"}
LOCK = {"fade_tp", "trail"}
MARKET = [
    "past20",
    "past60",
    "past180",
    "spread_bp",
    "rv180_bp",
    "imb",
    "micro_dev_bp",
    "d60",
    "buy_aggr60",
    "ask_depth",
    "ask_deplete",
]
REFERENCE = ["ask_score", "p2"]
MIN_N = 25
MIN_GAP = 0.15
JOIN_SEC = 20.0
LOCKED_HIGH_VOL_BP = 1.9748


def num(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


def rnd(value: float | None, n: int = 4) -> float | None:
    return None if value is None else round(value, n)


def mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    ordered = sorted(xs)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return ordered[idx]


def auc(scores: list[float], labels: list[int]) -> float | None:
    pos = [s for s, y in zip(scores, labels) if y == 1]
    neg = [s for s, y in zip(scores, labels) if y == 0]
    if not pos or not neg:
        return None
    ranks = sorted((s, 0) for s in neg) + sorted((s, 1) for s in pos)
    ranks.sort(key=lambda item: item[0])
    # Average ranks for ties.
    n = len(ranks)
    i = 0
    rank_sum_pos = 0.0
    while i < n:
        j = i
        while j < n and ranks[j][0] == ranks[i][0]:
            j += 1
        avg = (i + 1 + j) / 2.0
        for k in range(i, j):
            if ranks[k][1] == 1:
                rank_sum_pos += avg
        i = j
    n_pos = len(pos)
    n_neg = len(neg)
    return (rank_sum_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def load_observations() -> list[dict]:
    mids = load_mids()
    mid_times = [t for t, _ in mids]
    mid_px = [p for _, p in mids]
    rets: list[float | None] = [None]
    for i in range(1, len(mids)):
        prev = mid_px[i - 1]
        rets.append((mid_px[i] - prev) / prev * 1e4 if prev else None)

    rows = []
    for folder in OBS_DIRS:
        path = folder / "observations.jsonl"
        if not path.exists():
            continue
        with path.open() as handle:
            for line in handle:
                obj = json.loads(line)
                ts = obs_ts(obj["timestamp"])
                mid = num(obj.get("mid")) or 0.0
                bid = num(obj.get("best_bid"))
                ask = num(obj.get("best_ask"))
                spread_bp = None
                if mid > 0 and bid is not None and ask is not None and ask >= bid:
                    spread_bp = (ask - bid) / mid * 1e4
                buy60 = num(obj.get("buy60")) or 0.0
                sell60 = num(obj.get("sell60")) or 0.0
                ask_cancel = num(obj.get("ask_cancel")) or 0.0
                ask_refill = num(obj.get("ask_refill")) or 0.0
                micro = num(obj.get("micro_dev")) or 0.0
                k = bisect_left(mid_times, ts)
                window = [r for r in rets[max(1, k - 17) : k + 1] if r is not None]
                rv = statistics.pstdev(window) if len(window) >= 12 else None
                rows.append(
                    {
                        "ts": ts,
                        "past20": num(obj.get("past_mid_return_20s_bp")),
                        "past60": num(obj.get("past_mid_return_60s_bp")),
                        "past180": num(obj.get("past_mid_return_180s_bp")),
                        "spread_bp": spread_bp,
                        "rv180_bp": rv,
                        "imb": num(obj.get("imbalance")),
                        "micro_dev_bp": (micro / mid * 1e4) if mid else None,
                        "d60": num(obj.get("flow_delta60")),
                        "buy_aggr60": buy60 / (buy60 + sell60 + 1e-12),
                        "ask_depth": num(obj.get("ask_depth")),
                        "ask_deplete": ask_cancel / (ask_cancel + ask_refill + 1e-12),
                        "ask_score": num(obj.get("raw_ask_score")),
                        "p2": num(obj.get("p2")),
                        "ask_failed": ask_cancel > ask_refill,
                    }
                )
    rows.sort(key=lambda row: row["ts"])
    return rows


def cell_stats(group: list[dict], base: float | None) -> dict:
    n = len(group)
    reach = [row for row in group if row["reach"]]
    exits = [row["exit_bp"] for row in group]
    rate = len(reach) / n if n else None
    return {
        "n": n,
        "reach_n": len(reach),
        "reach_rate": rnd(rate),
        "lift_vs_half": rnd(None if rate is None or base is None else rate - base),
        "mean_exit_bp": rnd(mean(exits), 3),
        "lock_given_reach": rnd(sum(1 for row in reach if row["reason"] in LOCK) / len(reach) if reach else None),
        "reasons": {
            reason: sum(1 for row in group if row["reason"] == reason)
            for reason in ("fade_tp", "trail", "be_stop", "mom_dead")
            if any(row["reason"] == reason for row in group)
        },
    }


def assign_tercile(value: float, lo: float, hi: float) -> str:
    if value <= lo:
        return "low"
    if value >= hi:
        return "high"
    return "mid"


def main() -> None:
    trades = parse_trades()
    obs = load_observations()
    times = [row["ts"] for row in obs]
    joined = []
    missed = 0
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx < 0 or trade["entry_ts"] - times[idx] > JOIN_SEC:
            missed += 1
            continue
        row = dict(obs[idx])
        row.update(trade)
        row["reach"] = trade["reason"] in ARMED
        row["lag_s"] = trade["entry_ts"] - times[idx]
        joined.append(row)

    joined.sort(key=lambda row: row["entry_ts"])
    half = len(joined) // 2
    early = joined[:half]
    late = joined[half:]

    def pack(name: str, group: list[dict]) -> dict:
        stats = cell_stats(group, None)
        stats["split"] = name
        stats["reach_rate_is_base"] = True
        return stats

    bases = {"early": pack("early", early), "late": pack("late", late)}
    early_base = bases["early"]["reach_rate"]
    late_base = bases["late"]["reach_rate"]

    feature_rows = []
    repeats = []
    for name in MARKET + REFERENCE:
        early_vals = [row[name] for row in early if row.get(name) is not None]
        lo = pct(early_vals, 1 / 3)
        hi = pct(early_vals, 2 / 3)
        if lo is None or hi is None or lo == hi:
            feature_rows.append({"feature": name, "status": "cuts_collapsed", "low_cut": lo, "high_cut": hi})
            continue
        parts = {}
        aucs = {}
        for split_name, group, base in (
            ("early", early, early_base),
            ("late", late, late_base),
        ):
            buckets = {"low": [], "mid": [], "high": []}
            scored = [(row[name], 1 if row["reach"] else 0) for row in group if row.get(name) is not None]
            for row in group:
                value = row.get(name)
                if value is None:
                    continue
                buckets[assign_tercile(value, lo, hi)].append(row)
            parts[split_name] = {key: cell_stats(val, base) for key, val in buckets.items()}
            aucs[split_name] = rnd(auc([s for s, _ in scored], [y for _, y in scored]))
        high_early = parts["early"]["high"]
        low_early = parts["early"]["low"]
        high_late = parts["late"]["high"]
        low_late = parts["late"]["low"]
        gaps_ok = all(
            cell["n"] >= MIN_N and cell["reach_rate"] is not None
            for cell in (high_early, low_early, high_late, low_late)
        )
        if all(cell["reach_rate"] is not None for cell in (high_early, low_early, high_late, low_late)):
            gap_early = high_early["reach_rate"] - low_early["reach_rate"]
            gap_late = high_late["reach_rate"] - low_late["reach_rate"]
        else:
            gap_early = None
            gap_late = None
        same_sign = gap_early is not None and gap_late is not None and gap_early * gap_late > 0
        repeated = (
            name in MARKET
            and gaps_ok
            and same_sign
            and abs(gap_early) >= MIN_GAP
            and abs(gap_late) >= MIN_GAP
        )
        record = {
            "feature": name,
            "role": "reference_score" if name in REFERENCE else "market",
            "low_cut_from_early": rnd(lo, 6),
            "high_cut_from_early": rnd(hi, 6),
            "auc_early": aucs["early"],
            "auc_late": aucs["late"],
            "high_minus_low_early": rnd(gap_early),
            "high_minus_low_late": rnd(gap_late),
            "repeats": repeated,
            "parts": parts,
        }
        feature_rows.append(record)
        if repeated:
            side = "high" if gap_early > 0 else "low"
            repeats.append(
                {
                    "feature": name,
                    "higher_reach_tercile": side,
                    "early_gap": rnd(gap_early),
                    "late_gap": rnd(gap_late),
                }
            )

    binary_rows = []
    binary_defs = {
        "rising_past180_and_past60": lambda row: (row.get("past180") or 0) > 0 and (row.get("past60") or 0) > 0,
        "falling_past180_and_past60": lambda row: (row.get("past180") or 0) < 0 and (row.get("past60") or 0) < 0,
        "high_vol_locked_p70": lambda row: (row.get("rv180_bp") or -1) >= LOCKED_HIGH_VOL_BP,
        "ask_failed": lambda row: bool(row.get("ask_failed")),
    }
    for name, pred in binary_defs.items():
        parts = {}
        for split_name, group, base in (("early", early, early_base), ("late", late, late_base)):
            yes = [row for row in group if pred(row)]
            no = [row for row in group if not pred(row)]
            parts[split_name] = {"yes": cell_stats(yes, base), "no": cell_stats(no, base)}
        ye, yl = parts["early"]["yes"], parts["late"]["yes"]
        ne, nl = parts["early"]["no"], parts["late"]["no"]
        ok = all(cell["n"] >= MIN_N and cell["reach_rate"] is not None for cell in (ye, yl, ne, nl))
        gap_e = (ye["reach_rate"] or 0) - (ne["reach_rate"] or 0)
        gap_l = (yl["reach_rate"] or 0) - (nl["reach_rate"] or 0)
        repeated = ok and gap_e * gap_l > 0 and abs(gap_e) >= MIN_GAP and abs(gap_l) >= MIN_GAP
        binary_rows.append(
            {
                "state": name,
                "yes_minus_no_early": rnd(gap_e),
                "yes_minus_no_late": rnd(gap_l),
                "repeats": repeated,
                "parts": parts,
            }
        )
        if repeated:
            repeats.append({"feature": name, "higher_reach_side": "yes" if gap_e > 0 else "no"})

    verdict = "NO_MARKET_STATE_REPEATS" if not repeats else "REACH_RATE_REPEATS_DESCRIBE_ONLY"
    report = {
        "study": "tf2b10_mfe_reach",
        "question": "Which market state at entry has a higher rate of later reaching +5bp MFE.",
        "reach_definition": "exit reason in fade_tp, trail, be_stop. The machine arms those only after bar-high MFE >= 5bp.",
        "population": "dryrun TF2BP BUY with a shadow observation at or before entry, within 20s",
        "split": "early half then late half by entry time. Tercile cuts from the early half only.",
        "repeat_rule": "high vs low reach rate differs by >= 0.15 on both halves, n >= 25 in each extreme cell. Scores are not eligible.",
        "n_exits": len(trades),
        "n_joined": len(joined),
        "n_unjoined": missed,
        "median_join_lag_s": rnd(pct([row["lag_s"] for row in joined], 0.5), 1),
        "bases": bases,
        "features": feature_rows,
        "binary_states": binary_rows,
        "repeats": repeats,
        "verdict": verdict,
        "action": "no entry change, no filter, TF2BP_v1 untouched",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"n_joined": len(joined), "n_unjoined": missed, "bases": bases, "verdict": verdict, "repeats": repeats}, ensure_ascii=False, indent=2))
    for row in feature_rows:
        if row.get("status"):
            print(row["feature"], row["status"])
            continue
        print(
            f"{row['feature']:16} auc {row['auc_early']} / {row['auc_late']} "
            f"gap {row['high_minus_low_early']} / {row['high_minus_low_late']} "
            f"repeat={row['repeats']}"
        )
    for row in binary_rows:
        print(
            f"{row['state']:32} gap {row['yes_minus_no_early']} / {row['yes_minus_no_late']} repeat={row['repeats']}"
        )


if __name__ == "__main__":
    main()
