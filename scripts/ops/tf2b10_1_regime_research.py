#!/usr/bin/env python3
"""TF2B10.1 Regime classification only.

TF2BP_v1 entries are labeled by information known at the bar.
No filter is applied. No EXIT, SELL, LIVE, or signal change.
Vol threshold is the Discovery p70. Validation is scored once.
"""
from __future__ import annotations

import json
import statistics as st
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "tf2bp_shadow"
OUT = AG / "data" / "mm_research" / "tf2b10_1_regime_research.json"

JST = timezone(timedelta(hours=9))
THR = 0.55
COST = 1.84
FROZEN_BASELINE = -1.67
DISCOVERY = {"2026-10-06", "2026-10-07"}
VALIDATION = {"2026-10-08"}
MIN_OOS_N = 40

# Exclusive priority. First match wins. All inputs are lagged.
ORDER = [
    "反発失敗",
    "反発初動",
    "売り枯渇",
    "高ボラ下落",
    "下落継続",
    "上昇トレンド",
    "売り吸収",
    "レンジ",
]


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
    raw = ts.replace("+09:00", "").replace("+0900", "")
    dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=JST)
    return dt.timestamp()


def load_jsonl(path: Path) -> List[dict]:
    rows = []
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
    rows: List[dict] = []
    for p in sorted((SHADOW / kind).rglob("*.jsonl")):
        rows.extend(load_jsonl(p))
    return rows


def classify(r: dict, vol_cut: float) -> str:
    past20 = r["past20"]
    past60 = r["past60"]
    past180 = r["past180"]
    down = past180 < 0
    sell_rate60 = r["sell60"] / 60.0
    sell_rate180 = r["sell180"] / 180.0
    sell_fade = r["sell180"] > 0 and sell_rate60 < 0.6 * sell_rate180
    high_vol = r["rv"] is not None and r["rv"] >= vol_cut
    # Short price leg is past20. past10 is identically 0 in this archive.
    if down and past60 > 0 and past20 < 0:
        return "反発失敗"
    if down and past20 > 0 and past60 > past180:
        return "反発初動"
    if down and sell_fade and past60 <= 0 and past20 <= 0:
        return "売り枯渇"
    if down and past60 < 0 and past20 <= 0 and high_vol:
        return "高ボラ下落"
    if down and past60 < 0 and past20 <= 0:
        return "下落継続"
    if past180 > 0 and past60 > 0:
        return "上昇トレンド"
    if r["sell60"] > r["buy60"] and past60 > -1.0:
        return "売り吸収"
    return "レンジ"


def metrics(rows: List[dict], baseline_n: int) -> Dict:
    n = len(rows)
    execs = [r["exec60"] for r in rows]
    mids = [r["mid60"] for r in rows]
    mfes = [r["mfe"] for r in rows if r["mfe"] is not None]
    maes = [r["mae"] for r in rows if r["mae"] is not None]
    ex = mean(execs)
    return {
        "n": n,
        "hit2": r4(mean([1.0 if r["hit2"] else 0.0 for r in rows])),
        "mfe": r4(mean(mfes)),
        "mae": r4(mean(maes)),
        "mid60": r4(mean(mids)),
        "exec60": r4(ex),
        "pnl_sum_exec60_bp": r4(sum(execs) if execs else None),
        "baseline_ratio_bp": r4((ex - FROZEN_BASELINE) if ex is not None else None),
        "trade_retention": r4(n / baseline_n if baseline_n else None),
    }


def main() -> None:
    outcomes = {
        r["observation_id"]: r
        for r in load_shadow("outcomes")
        if r.get("observation_id")
    }
    raw = []
    for r in load_shadow("observations"):
        past60 = r.get("past_mid_return_60s_bp")
        past180 = r.get("past_mid_return_180s_bp")
        # past_mid_return_10s_bp is 0 on every baseline bar. The short price leg is 20s.
        past20 = r.get("past_mid_return_20s_bp")
        if past60 is None or past180 is None or past20 is None:
            continue
        out = outcomes.get(r.get("observation_id"))
        if not out:
            continue
        cell = (out.get("futures") or {}).get("h60") or {}
        mid60 = cell.get("future_return_bp")
        if mid60 is None:
            continue
        mfe = out.get("max_favorable_mid_bp")
        mae = out.get("max_adverse_mid_bp")
        raw.append({
            "ts": epoch_of(r["timestamp"]),
            "day": (r.get("timestamp") or "")[:10],
            "mid": float(r.get("mid") or 0),
            "past20": float(past20),
            "past60": float(past60),
            "past180": float(past180),
            "buy60": float(r.get("buy60") or 0),
            "sell60": float(r.get("sell60") or 0),
            "sell180": float(r.get("sell180") or 0),
            "baseline": float(r.get("raw_ask_score") or 0) >= THR,
            "mid60": float(mid60),
            "exec60": float(mid60) - COST,
            "hit2": float(mid60) >= 2.0,
            "mfe": float(mfe) if mfe is not None else None,
            "mae": float(mae) if mae is not None else None,
            "simple_down5": float(past60) <= -5.0,
        })
    raw.sort(key=lambda z: z["ts"])

    # Trailing 180s realized vol of consecutive mid changes, in bp. Past only.
    for i, r in enumerate(raw):
        rets = []
        j = i - 1
        while j >= 0 and raw[j]["ts"] >= r["ts"] - 180:
            prev = raw[j]["mid"]
            nxt = raw[j + 1]["mid"]
            if prev > 0 and nxt > 0:
                rets.append((nxt - prev) / prev * 1e4)
            j -= 1
        r["rv"] = st.pstdev(rets) if len(rets) >= 6 else None

    entries = [r for r in raw if r["baseline"]]
    disc = [r for r in entries if r["day"] in DISCOVERY]
    vol_sample = [r["rv"] for r in disc if r["rv"] is not None]
    vol_cut = pct(vol_sample, 70) or 0.0
    for r in entries:
        r["regime"] = classify(r, vol_cut)

    def split_rows(dayset):
        return [r for r in entries if r["day"] in dayset]

    blocks = {
        "discovery": split_rows(DISCOVERY),
        "validation": split_rows(VALIDATION),
        "oct9_not_used": [r for r in entries if r["day"] == "2026-10-09"],
    }

    tables = {}
    for name, rows in blocks.items():
        base_n = len(rows)
        base = metrics(rows, base_n)
        groups = {}
        for key in ORDER:
            groups[key] = metrics([r for r in rows if r["regime"] == key], base_n)
        groups["参考_past60<=-5bp"] = metrics([r for r in rows if r["simple_down5"]], base_n)
        # Rolled-up downtrend = continuation + high vol, still exclusive of rebounds.
        down_keys = {"下落継続", "高ボラ下落"}
        groups["下落トレンド_継続のみ"] = metrics(
            [r for r in rows if r["regime"] in down_keys], base_n
        )
        tables[name] = {"baseline": base, "groups": groups}

    val = tables["validation"]["groups"]
    disc_g = tables["discovery"]["groups"]
    calls = []
    for key in ORDER:
        v = val[key]
        d = disc_g[key]
        disc_book = tables["discovery"]["baseline"]["exec60"]
        val_book = tables["validation"]["baseline"]["exec60"]
        if v["n"] < MIN_OOS_N or d["n"] < MIN_OOS_N or v["exec60"] is None or d["exec60"] is None:
            label = "OOS_N_不足"
        elif (
            d["exec60"] < disc_book
            and v["exec60"] < val_book
            and v["exec60"] < FROZEN_BASELINE
            and d["exec60"] < FROZEN_BASELINE
        ):
            label = "LONG禁止候補"
        elif d["exec60"] > 0 and v["exec60"] > 0:
            label = "LONG推奨候補"
        elif (d["exec60"] - disc_book) * (v["exec60"] - val_book) < 0:
            label = "OOS不安定"
        else:
            label = "分離せず"
        calls.append({
            "regime": key,
            "label": label,
            "discovery_n": d["n"],
            "validation_n": v["n"],
            "discovery_exec60": d["exec60"],
            "validation_exec60": v["exec60"],
            "validation_baseline_ratio_bp": v["baseline_ratio_bp"],
            "validation_retention": v["trade_retention"],
        })

    report = {
        "title": "TF2B10.1 Regime classification",
        "filter_built": False,
        "signal": "TF2BP_v1 raw_ask_score>=0.55. Regime is a label, not a gate.",
        "cost": "exec60 = mid60 - 1.84. Baseline ratio = exec60 - (-1.67).",
        "vol_cut_discovery_p70_bp": vol_cut,
        "rules": {
            "short_price_leg": "past20. past_mid_return_10s_bp is 0 on every baseline bar.",
            "反発失敗": "past180<0 AND past60>0 AND past20<0",
            "反発初動": "past180<0 AND past20>0 AND past60>past180",
            "売り枯渇": "past180<0 AND sell rate 60s < 0.6x sell rate 180s AND past60<=0 AND past20<=0",
            "高ボラ下落": "past180<0 AND past60<0 AND past20<=0 AND rv180>=discovery p70",
            "下落継続": "past180<0 AND past60<0 AND past20<=0 AND vol not high",
            "上昇トレンド": "past180>0 AND past60>0",
            "売り吸収": "sell60>buy60 AND past60>-1bp, after the trend rules miss",
            "レンジ": "remainder",
            "priority": ORDER,
        },
        "splits": {k: {"n": len(v)} for k, v in blocks.items()},
        "tables": tables,
        "oos_calls": calls,
        "not_done": [
            "no prohibition filter",
            "no signal change",
            "no EXIT change",
            "no SELL",
            "no LIVE restart",
        ],
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        "vol_cut": round(vol_cut, 4),
        "splits": report["splits"],
        "calls": calls,
        "validation_baseline_exec": tables["validation"]["baseline"]["exec60"],
        "discovery_baseline_exec": tables["discovery"]["baseline"]["exec60"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
