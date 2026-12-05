#!/usr/bin/env python3
"""TF2B11.0 market-state discovery.

Label, fixed before any cut: on a TF2BP_v1 dryrun entry, YES when the shadow
10-second mid reaches +5bp versus the logged entry inside the next 120 seconds.

Features are the prior completed bar only. Tercile cuts and the ridge groups
are fit on the earlier half and scored once on the later half. Ask score and
P2 are reference rows. Nothing is written back to the strategy.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tf2b10_mfe_state import OBS_DIRS, ROOT, bisect_left, obs_ts, parse_trades  # noqa: E402

OUT = ROOT / "data/mm_research/tf2b11_market_state.json"
HORIZON_S = 120.0
MFE_BP = 5.0
JOIN_SEC = 20.0
MIN_PATH = 8
MIN_SPAN_S = 90.0
MIN_N = 60
MIN_CELL = 20
AUC_PASS = 0.60
AUC_STRONG = 0.65
L2 = 1.0

MARKET = [
    "ask_depth",
    "bid_depth",
    "ask_deplete",
    "bid_deplete",
    "ask_refill",
    "bid_refill",
    "ask_cancel",
    "bid_cancel",
    "imb",
    "d_imb",
    "micro_dev_bp",
    "d_micro_bp",
    "taker_buy",
    "taker_sell",
    "buy_accel",
    "sell_accel",
    "flow_accel",
    "spread_bp",
    "ask_touch_share",
    "bid_touch_share",
    "ask_resiliency",
    "bid_resiliency",
]
REFERENCE = ["ask_score", "p2"]
GROUPS = {
    "book": [
        "ask_depth",
        "bid_depth",
        "ask_deplete",
        "bid_deplete",
        "ask_refill",
        "bid_refill",
        "ask_cancel",
        "bid_cancel",
        "spread_bp",
        "ask_touch_share",
        "bid_touch_share",
        "ask_resiliency",
        "bid_resiliency",
    ],
    "flow": ["taker_buy", "taker_sell", "buy_accel", "sell_accel", "flow_accel"],
    "pressure": ["imb", "d_imb", "micro_dev_bp", "d_micro_bp"],
    "all_listed": MARKET,
}


def num(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def rnd(value, n: int = 4):
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return round(float(value), n)


def mean(xs: list[float]):
    return sum(xs) / len(xs) if xs else None


def pct(xs: list[float], q: float):
    if not xs:
        return None
    ordered = sorted(xs)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return ordered[idx]


def auc(scores: list[float], labels: list[int]):
    pos = [s for s, y in zip(scores, labels) if y == 1]
    neg = [s for s, y in zip(scores, labels) if y == 0]
    if not pos or not neg:
        return None
    order = sorted((s, y) for s, y in zip(scores, labels))
    n = len(order)
    rank_sum = 0.0
    n_pos = 0
    i = 0
    while i < n:
        j = i + 1
        while j < n and order[j][0] == order[i][0]:
            j += 1
        avg = (i + 1 + j) / 2.0
        for k in range(i, j):
            if order[k][1] == 1:
                rank_sum += avg
                n_pos += 1
        i = j
    n_neg = n - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def ratio(part, whole_other) -> float | None:
    if part is None or whole_other is None:
        return None
    return part / (part + whole_other + 1e-12)


def load_observations() -> list[dict]:
    raw = []
    for folder in OBS_DIRS:
        path = folder / "observations.jsonl"
        if not path.exists():
            continue
        with path.open() as handle:
            for line in handle:
                obj = json.loads(line)
                mid = num(obj.get("mid"))
                if not mid or mid <= 0:
                    continue
                bid = num(obj.get("best_bid"))
                ask = num(obj.get("best_ask"))
                ask_depth = num(obj.get("ask_depth"))
                bid_depth = num(obj.get("bid_depth"))
                ask_sz = num(obj.get("best_ask_size"))
                bid_sz = num(obj.get("best_bid_size"))
                ask_refill = num(obj.get("ask_refill"))
                bid_refill = num(obj.get("bid_refill"))
                micro = num(obj.get("micro_dev"))
                raw.append(
                    {
                        "ts": obs_ts(obj["timestamp"]),
                        "mid": mid,
                        "ask_depth": ask_depth,
                        "bid_depth": bid_depth,
                        "ask_deplete": ratio(num(obj.get("ask_cancel")), ask_refill),
                        "bid_deplete": ratio(num(obj.get("bid_cancel")), bid_refill),
                        "ask_refill": ask_refill,
                        "bid_refill": bid_refill,
                        "ask_cancel": num(obj.get("ask_cancel")),
                        "bid_cancel": num(obj.get("bid_cancel")),
                        "imb": num(obj.get("imbalance")),
                        "micro_dev_bp": (micro / mid * 1e4) if micro is not None else None,
                        "taker_buy": num(obj.get("buy10")),
                        "taker_sell": num(obj.get("sell10")),
                        "buy_accel": num(obj.get("buy_acceleration")),
                        "sell_accel": num(obj.get("sell_acceleration")),
                        "flow_accel": num(obj.get("flow_acceleration_10_60")),
                        "spread_bp": ((ask - bid) / mid * 1e4) if ask and bid and ask >= bid else None,
                        "ask_touch_share": (ask_sz / ask_depth) if ask_sz is not None and ask_depth else None,
                        "bid_touch_share": (bid_sz / bid_depth) if bid_sz is not None and bid_depth else None,
                        "ask_resiliency": (ask_refill / ask_depth) if ask_refill is not None and ask_depth else None,
                        "bid_resiliency": (bid_refill / bid_depth) if bid_refill is not None and bid_depth else None,
                        "ask_score": num(obj.get("raw_ask_score")),
                        "p2": num(obj.get("p2")),
                    }
                )
    raw.sort(key=lambda row: row["ts"])
    prev = None
    for row in raw:
        row["d_imb"] = None
        row["d_micro_bp"] = None
        if prev is not None and 0 < row["ts"] - prev["ts"] <= 15:
            if row["imb"] is not None and prev["imb"] is not None:
                row["d_imb"] = row["imb"] - prev["imb"]
            if row["micro_dev_bp"] is not None and prev["micro_dev_bp"] is not None:
                row["d_micro_bp"] = row["micro_dev_bp"] - prev["micro_dev_bp"]
        prev = row
    return raw


def label_path(mids: list[tuple[float, float]], entry_ts: float, entry_px: float):
    window = [(ts, mid) for ts, mid in mids if entry_ts < ts <= entry_ts + HORIZON_S]
    if len(window) < MIN_PATH or window[-1][0] - entry_ts < MIN_SPAN_S:
        return None
    marks = [(mid - entry_px) / entry_px * 1e4 for _, mid in window]
    mfe = max(marks)
    return {
        "yes": mfe >= MFE_BP,
        "mfe": mfe,
        "mae": min(marks),
        "n_mids": len(window),
    }


def cell(rows: list[dict], base_hit: float | None) -> dict:
    n = len(rows)
    hits = [row for row in rows if row["yes"]]
    rate = len(hits) / n if n else None
    return {
        "n": n,
        "hit_rate": rnd(rate),
        "lift": rnd(None if rate is None or base_hit is None else rate - base_hit),
        "mean_mfe_bp": rnd(mean([row["mfe"] for row in rows]), 3),
        "mean_mae_bp": rnd(mean([row["mae"] for row in rows]), 3),
    }


def tercile(value: float, lo: float, hi: float) -> str:
    if value <= lo:
        return "low"
    if value >= hi:
        return "high"
    return "mid"


def ridge_auc(disc_x, disc_y, val_x, val_y):
    mu = disc_x.mean(axis=0)
    sd = disc_x.std(axis=0)
    keep = sd > 1e-8
    if keep.sum() < 1 or len(disc_y) < MIN_N or len(val_y) < MIN_N:
        return None
    disc_z = (disc_x[:, keep] - mu[keep]) / sd[keep]
    val_z = (val_x[:, keep] - mu[keep]) / sd[keep]
    x_d = np.column_stack([np.ones(len(disc_z)), disc_z])
    x_v = np.column_stack([np.ones(len(val_z)), val_z])
    w = np.zeros(x_d.shape[1])
    y = disc_y.astype(float)
    for _ in range(30):
        z = np.clip(x_d @ w, -20, 20)
        p_hat = 1 / (1 + np.exp(-z))
        weight = np.maximum(p_hat * (1 - p_hat), 1e-6)
        grad = x_d.T @ (p_hat - y)
        grad[1:] += L2 * w[1:]
        hess = x_d.T @ (x_d * weight[:, None])
        hess[1:, 1:] += L2 * np.eye(len(w) - 1)
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            return None
        w -= step
        if np.max(np.abs(step)) < 1e-6:
            break
    return {
        "n_features_used": int(keep.sum()),
        "n_discovery": int(len(disc_y)),
        "n_validation": int(len(val_y)),
        "auc_discovery": rnd(auc((x_d @ w).tolist(), disc_y.astype(int).tolist())),
        "auc_validation": rnd(auc((x_v @ w).tolist(), val_y.astype(int).tolist())),
    }


def main() -> None:
    obs = load_observations()
    times = [row["ts"] for row in obs]
    mids = [(row["ts"], row["mid"]) for row in obs]
    trades = parse_trades()
    labeled = []
    no_obs = 0
    incomplete = 0
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx < 0 or trade["entry_ts"] - times[idx] > JOIN_SEC:
            no_obs += 1
            continue
        path = label_path(mids, trade["entry_ts"], trade["entry_px"])
        if path is None:
            incomplete += 1
            continue
        row = dict(obs[idx])
        row.update(trade)
        row.update(path)
        labeled.append(row)

    labeled.sort(key=lambda row: row["entry_ts"])
    half = len(labeled) // 2
    early, late = labeled[:half], labeled[half:]
    early_hit = mean([1.0 if row["yes"] else 0.0 for row in early])
    late_hit = mean([1.0 if row["yes"] else 0.0 for row in late])

    def base(name, group, hit):
        stats = cell(group, None)
        stats["split"] = name
        stats["hit_rate"] = rnd(hit)
        return stats

    passes = []
    feature_rows = []
    for name in MARKET + REFERENCE:
        usable = lambda group, feature=name: [row for row in group if row.get(feature) is not None]
        e_rows, l_rows = usable(early), usable(late)
        e_vals = [row[name] for row in e_rows]
        lo, hi = pct(e_vals, 1 / 3), pct(e_vals, 2 / 3)
        record = {
            "feature": name,
            "role": "reference_score" if name in REFERENCE else "market",
            "n_discovery": len(e_rows),
            "n_validation": len(l_rows),
        }
        if lo is None or hi is None or lo == hi or len(e_rows) < MIN_N or len(l_rows) < MIN_N:
            record["status"] = "insufficient"
            feature_rows.append(record)
            continue
        parts = {}
        aucs = {}
        for split, group, hit in (("discovery", e_rows, early_hit), ("validation", l_rows, late_hit)):
            buckets = {"low": [], "mid": [], "high": []}
            for row in group:
                buckets[tercile(row[name], lo, hi)].append(row)
            parts[split] = {key: cell(val, hit) for key, val in buckets.items()}
            aucs[split] = auc([row[name] for row in group], [1 if row["yes"] else 0 for row in group])
        gap_e = parts["discovery"]["high"]["hit_rate"] - parts["discovery"]["low"]["hit_rate"]
        gap_v = parts["validation"]["high"]["hit_rate"] - parts["validation"]["low"]["hit_rate"]
        cells_ok = all(
            parts[split][side]["n"] >= MIN_CELL
            for split in ("discovery", "validation")
            for side in ("low", "high")
        )
        same_auc = (aucs["discovery"] - 0.5) * (aucs["validation"] - 0.5) > 0
        same_gap = gap_e * gap_v > 0
        oriented_e = max(aucs["discovery"], 1 - aucs["discovery"])
        oriented_v = max(aucs["validation"], 1 - aucs["validation"])
        passed = (
            name in MARKET
            and cells_ok
            and same_auc
            and same_gap
            and oriented_e >= AUC_PASS
            and oriented_v >= AUC_PASS
        )
        strong = passed and oriented_e >= AUC_STRONG and oriented_v >= AUC_STRONG
        record.update(
            {
                "low_cut_discovery": rnd(lo, 6),
                "high_cut_discovery": rnd(hi, 6),
                "auc_discovery": rnd(aucs["discovery"]),
                "auc_validation": rnd(aucs["validation"]),
                "oriented_auc_discovery": rnd(oriented_e),
                "oriented_auc_validation": rnd(oriented_v),
                "high_minus_low_discovery": rnd(gap_e),
                "high_minus_low_validation": rnd(gap_v),
                "same_direction": bool(same_auc and same_gap),
                "passes_bar": passed,
                "passes_strong_bar": strong,
                "parts": parts,
            }
        )
        feature_rows.append(record)
        if passed:
            passes.append(
                {
                    "kind": "feature",
                    "name": name,
                    "strong": strong,
                    "auc_discovery": record["auc_discovery"],
                    "auc_validation": record["auc_validation"],
                }
            )

    group_rows = []
    for gname, cols in {**GROUPS, "all_listed": MARKET}.items():
        if gname in group_rows:
            continue
        def matrix(group, columns=cols):
            kept = []
            for row in group:
                vals = [row.get(col) for col in columns]
                if all(v is not None for v in vals):
                    kept.append((vals, 1 if row["yes"] else 0))
            if not kept:
                return None, None
            return np.array([v for v, _ in kept], dtype=float), np.array([y for _, y in kept], dtype=int)

        xd, yd = matrix(early)
        xv, yv = matrix(late)
        if xd is None or xv is None:
            group_rows.append({"group": gname, "status": "insufficient"})
            continue
        fitted = ridge_auc(xd, yd, xv, yv)
        if fitted is None:
            group_rows.append({"group": gname, "status": "fit_failed", "n_discovery": len(yd), "n_validation": len(yv)})
            continue
        passed = (
            fitted["auc_discovery"] is not None
            and fitted["auc_validation"] is not None
            and fitted["auc_discovery"] >= AUC_PASS
            and fitted["auc_validation"] >= AUC_PASS
        )
        strong = passed and fitted["auc_discovery"] >= AUC_STRONG and fitted["auc_validation"] >= AUC_STRONG
        fitted.update({"group": gname, "passes_bar": passed, "passes_strong_bar": strong, "l2": L2})
        group_rows.append(fitted)
        if passed:
            passes.append({"kind": "group", "name": gname, "strong": strong, **fitted})

    # de-duplicate all_listed if GROUPS already has it
    seen = set()
    unique_groups = []
    for row in group_rows:
        key = row.get("group")
        if key in seen:
            continue
        seen.add(key)
        unique_groups.append(row)

    verdict = "TF2B11_FEATURE_CANDIDATE" if passes else "NO_FEATURE_MEETS_TF2B11_BAR"
    report = {
        "study": "tf2b11_market_state",
        "question": "At a TF2BP entry, which market state reaches MFE +5bp inside 120 seconds.",
        "label": "YES if max 10s mid in (entry, entry+120s] is at least +5bp versus the logged entry price.",
        "clock_limit": "Shadow stores the 10s mid, not the bar high. Intrabar highs can reach +5bp without this label saying YES.",
        "slope_limit": "Price-distance depth slope is not stored. ask_touch_share and bid_touch_share are best size divided by displayed depth.",
        "resiliency_definition": "refill divided by displayed depth on that side, for the entry bar.",
        "split": "Earlier half is discovery. Later half is validation. Cuts and ridge fits use discovery only.",
        "bar": "Same direction on AUC and on the high-minus-low hit rate, oriented AUC >= 0.60 on both halves, n >= 60 and extreme cells >= 20. Strong bar is 0.65.",
        "n_exits": len(trades),
        "n_labeled": len(labeled),
        "n_no_entry_observation": no_obs,
        "n_incomplete_120s_path": incomplete,
        "discovery_entry_ts": early[0]["entry_ts"] if early else None,
        "validation_entry_ts": late[0]["entry_ts"] if late else None,
        "bases": {
            "discovery": base("discovery", early, early_hit),
            "validation": base("validation", late, late_hit),
        },
        "features": feature_rows,
        "groups": unique_groups,
        "passes": passes,
        "verdict": verdict,
        "action": "no THR change, no P2 change, no EXIT change, no SELL, LIVE stays down",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"n_labeled": len(labeled), "no_obs": no_obs, "incomplete": incomplete, "bases": report["bases"], "verdict": verdict, "passes": passes}, ensure_ascii=False, indent=2))
    for row in feature_rows:
        if row.get("status"):
            print(f"{row['feature']:20} {row['status']} n={row['n_discovery']}/{row['n_validation']}")
            continue
        print(
            f"{row['feature']:20} auc {row['auc_discovery']} / {row['auc_validation']} "
            f"gap {row['high_minus_low_discovery']} / {row['high_minus_low_validation']} "
            f"same={row['same_direction']} pass={row['passes_bar']}"
        )
    for row in unique_groups:
        print(
            f"GROUP {row.get('group'):16} auc {row.get('auc_discovery')} / {row.get('auc_validation')} "
            f"n={row.get('n_discovery')}/{row.get('n_validation')} pass={row.get('passes_bar')}"
        )


if __name__ == "__main__":
    main()
