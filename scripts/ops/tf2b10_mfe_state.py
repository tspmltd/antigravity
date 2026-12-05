#!/usr/bin/env python3
"""TF2BP_v1 position-state census.

Question: after path MFE first reaches T bp, what is the later exit.

Population is dryrun TF2BP BUY entries paired with the next TF2BP exit.
The path is the shadow 10-second observation mid. MFE is the running max of
(mid - entry) / entry. The first time that max crosses T is a stopping time.
The outcome is the logged exit pnl in bp. Ask score and P2 are not read.

10-second mids sit under the bar high the live exit machine uses, so this
path MFE is a lower reading than the strategy MFE. No rule is fit and no
strategy file is changed.
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
LOGS = [
    ROOT / "logs/dryrun_umm_tf2bp_24h.log.3",
    ROOT / "logs/dryrun_umm_tf2bp_24h.log.2",
    ROOT / "logs/dryrun_umm_tf2bp_24h.log.1",
    ROOT / "logs/dryrun_umm_tf2bp_24h.log",
]
OBS_DIRS = sorted(
    (ROOT / "data/tf2bp_shadow/observations").glob("date=*")
)
OUT = ROOT / "data/mm_research/tf2b10_mfe_state.json"

JST = timezone(timedelta(hours=9))
THRESHOLDS = [1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20]
ENTRY_RE = re.compile(
    r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[TF2BP\].*新規エントリー: BUY @ ¥([\d,]+)"
)
EXIT_RE = re.compile(
    r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[TF2BP\].*エグジット.*?"
    r"PnL:\s*([+-]?[\d.]+)円\s*\(([+-]?[\d.]+)bp\).*?\(([^)]+)\)\s*$"
)


def log_ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).timestamp()


def obs_ts(text: str) -> float:
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]
    return datetime.fromisoformat(text).timestamp()


def parse_trades() -> list[dict]:
    events: list[tuple] = []
    for path in LOGS:
        if not path.exists():
            continue
        for line in path.read_text(errors="replace").splitlines():
            em = ENTRY_RE.search(line)
            if em:
                events.append(("entry", log_ts(em.group(1)), float(em.group(2).replace(",", ""))))
                continue
            xm = EXIT_RE.search(line)
            if xm:
                events.append(
                    ("exit", log_ts(xm.group(1)), float(xm.group(3)), xm.group(4).strip())
                )
    trades = []
    pending = None
    for kind, ts, *rest in events:
        if kind == "entry":
            pending = {"entry_ts": ts, "entry_px": rest[0]}
        elif kind == "exit" and pending is not None and ts >= pending["entry_ts"]:
            pending["exit_ts"] = ts
            pending["exit_bp"] = rest[0]
            pending["reason"] = rest[1]
            trades.append(pending)
            pending = None
    return trades


def load_mids() -> list[tuple[float, float]]:
    rows: list[tuple[float, float]] = []
    for folder in OBS_DIRS:
        path = folder / "observations.jsonl"
        if not path.exists():
            continue
        with path.open() as handle:
            for line in handle:
                if '"mid"' not in line:
                    continue
                obj = json.loads(line)
                rows.append((obs_ts(obj["timestamp"]), float(obj["mid"])))
    rows.sort()
    return rows


def bisect_left(times: list[float], value: float) -> int:
    lo, hi = 0, len(times)
    while lo < hi:
        mid = (lo + hi) // 2
        if times[mid] < value:
            lo = mid + 1
        else:
            hi = mid
    return lo


def mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def se(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    return statistics.pstdev(xs) / (len(xs) ** 0.5)


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    ordered = sorted(xs)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return ordered[idx]


def rnd(value: float | None, n: int = 3) -> float | None:
    return None if value is None else round(value, n)


def main() -> None:
    trades = parse_trades()
    mids = load_mids()
    times = [t for t, _ in mids]
    joined = []
    missed_rows = []
    for trade in trades:
        i0 = bisect_left(times, trade["entry_ts"] - 2.0)
        i1 = bisect_left(times, trade["exit_ts"] + 2.0)
        path = mids[i0:i1]
        if len(path) < 1:
            missed_rows.append(trade)
            continue
        entry = trade["entry_px"]
        run = 0.0
        hits: dict[int, dict] = {}
        for ts, mid in path:
            mark = (mid - entry) / entry * 1e4
            prev = run
            run = max(run, mark)
            for level in THRESHOLDS:
                if level <= 0 or level in hits:
                    continue
                if prev < level <= run:
                    hits[level] = {
                        "ts": ts,
                        "mark": mark,
                        "lag_s": ts - trade["entry_ts"],
                    }
        trade = dict(trade)
        trade["n_obs"] = len(path)
        trade["path_mfe"] = run
        trade["hits"] = hits
        trade["path_end_mark"] = (path[-1][1] - entry) / entry * 1e4
        joined.append(trade)

    joined.sort(key=lambda row: row["entry_ts"])
    half = len(joined) // 2
    early_ids = {id(row) for row in joined[:half]}

    entry_state = {
        "mfe_bp": 0,
        "n": len(joined),
        "share_of_joined": 1.0,
        "mean_exit_bp": rnd(mean([row["exit_bp"] for row in joined])),
        "se_exit_bp": rnd(se([row["exit_bp"] for row in joined])),
        "median_exit_bp": rnd(pct([row["exit_bp"] for row in joined], 0.5)),
        "mean_mark_at_hit_bp": 0.0,
        "mean_forward_bp": rnd(mean([row["exit_bp"] for row in joined])),
        "se_forward_bp": rnd(se([row["exit_bp"] for row in joined])),
        "median_forward_bp": rnd(pct([row["exit_bp"] for row in joined], 0.5)),
        "p25_forward_bp": rnd(pct([row["exit_bp"] for row in joined], 0.25)),
        "p75_forward_bp": rnd(pct([row["exit_bp"] for row in joined], 0.75)),
        "mean_lag_s": 0.0,
        "median_lag_s": 0.0,
        "share_exit_below_mark": rnd(
            sum(1 for row in joined if row["exit_bp"] < 0) / len(joined), 4
        ),
        "note": "Entry itself. Mark is 0 by definition, so forward equals the exit.",
    }

    rows = [entry_state]
    for level in THRESHOLDS:
        got = [row for row in joined if level in row["hits"]]
        finals = [row["exit_bp"] for row in got]
        marks = [row["hits"][level]["mark"] for row in got]
        forwards = [row["exit_bp"] - row["hits"][level]["mark"] for row in got]
        lags = [row["hits"][level]["lag_s"] for row in got]
        reasons: dict[str, int] = {}
        for row in got:
            reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1
        early = [row for row in got if id(row) in early_ids]
        late = [row for row in got if id(row) not in early_ids]
        early_f = [row["exit_bp"] - row["hits"][level]["mark"] for row in early]
        late_f = [row["exit_bp"] - row["hits"][level]["mark"] for row in late]
        below = sum(1 for fwd in forwards if fwd < 0)
        rows.append(
            {
                "mfe_bp": level,
                "n": len(got),
                "share_of_joined": rnd(len(got) / len(joined) if joined else None, 4),
                "mean_exit_bp": rnd(mean(finals)),
                "se_exit_bp": rnd(se(finals)),
                "median_exit_bp": rnd(pct(finals, 0.5)),
                "mean_mark_at_hit_bp": rnd(mean(marks)),
                "mean_forward_bp": rnd(mean(forwards)),
                "se_forward_bp": rnd(se(forwards)),
                "median_forward_bp": rnd(pct(forwards, 0.5)),
                "p25_forward_bp": rnd(pct(forwards, 0.25)),
                "p75_forward_bp": rnd(pct(forwards, 0.75)),
                "mean_lag_s": rnd(mean(lags), 1),
                "median_lag_s": rnd(pct(lags, 0.5), 1),
                "share_exit_below_mark": rnd(below / len(forwards), 4) if forwards else None,
                "reasons": reasons,
                "early_n": len(early),
                "early_mean_forward_bp": rnd(mean(early_f)),
                "late_n": len(late),
                "late_mean_forward_bp": rnd(mean(late_f)),
            }
        )

    edges = [0.0] + [float(level) for level in THRESHOLDS] + [1e9]
    buckets = []
    for lo, hi in zip(edges, edges[1:]):
        group = [row for row in joined if lo <= row["path_mfe"] < hi]
        if not group:
            continue
        label = f"{lo:g}+" if hi > 1e8 else f"{lo:g} to {hi:g}"
        finals = [row["exit_bp"] for row in group]
        reasons: dict[str, int] = {}
        for row in group:
            reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1
        buckets.append(
            {
                "path_mfe_bucket": label,
                "n": len(group),
                "mean_exit_bp": rnd(mean(finals)),
                "se_exit_bp": rnd(se(finals)),
                "reasons": reasons,
            }
        )

    armed_gap = []
    for reason in ("fade_tp", "trail", "be_stop", "mom_dead"):
        group = [row for row in joined if row["reason"] == reason]
        under = sum(1 for row in group if row["path_mfe"] < 5)
        armed_gap.append(
            {
                "reason": reason,
                "n": len(group),
                "mean_exit_bp": rnd(mean([row["exit_bp"] for row in group])),
                "path_mfe_under_5": under,
            }
        )

    all_final = [row["exit_bp"] for row in joined]
    report = {
        "study": "tf2b10_mfe_state",
        "question": "After path MFE first reaches T, what is the later mid exit and the pnl from that mark.",
        "population": "dryrun TF2BP BUY paired with the next TF2BP exit",
        "clock": "shadow observation mid, 10s",
        "mfe_definition": "running max of (obs_mid - log_entry_px) / log_entry_px * 1e4",
        "outcome": "logged dryrun exit bp, mid fill, before the 1.84bp live haircut",
        "features_used": [],
        "n_exits_parsed": len(trades),
        "n_joined": len(joined),
        "n_unjoined": len(missed_rows),
        "unjoined_mean_exit_bp": rnd(mean([row["exit_bp"] for row in missed_rows])),
        "unjoined_sum_exit_bp": rnd(sum(row["exit_bp"] for row in missed_rows), 1),
        "unjoined_reasons": {
            reason: sum(1 for row in missed_rows if row["reason"] == reason)
            for reason in sorted({row["reason"] for row in missed_rows})
        },
        "book_mean_exit_bp": rnd(mean(all_final)),
        "book_sum_exit_bp": rnd(sum(all_final), 1),
        "stopping_time_rows": rows,
        "terminal_path_mfe_buckets": buckets,
        "exit_vs_path_mfe": armed_gap,
        "sampling_note": "Strategy MFE uses the 10s bar high. This path uses the bar mid, so some fade_tp, trail, and be_stop trades never print path MFE of 5bp.",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("n_exits_parsed", "n_joined", "n_unjoined", "unjoined_mean_exit_bp", "unjoined_sum_exit_bp", "unjoined_reasons", "book_mean_exit_bp", "book_sum_exit_bp")}, ensure_ascii=False))
    for row in rows:
        print(
            f"T={row['mfe_bp']:5.0f} n={row['n']:4d} exit={row['mean_exit_bp']} "
            f"mark={row['mean_mark_at_hit_bp']} fwd={row['mean_forward_bp']} "
            f"se={row['se_forward_bp']} early={row.get('early_mean_forward_bp')} "
            f"late={row.get('late_mean_forward_bp')} below={row.get('share_exit_below_mark')} "
            f"reasons={row.get('reasons')}"
        )
    print("--- buckets ---")
    for row in buckets:
        print(row)
    print("--- gap ---")
    for row in armed_gap:
        print(row)


if __name__ == "__main__":
    main()
