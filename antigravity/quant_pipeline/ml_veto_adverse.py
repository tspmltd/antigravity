#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Score LIVE ML vetoes against 1s/5s adverse.

BUY-only WOBI3 overlay: a veto is true if mid fell ≤ −ADVERSE_BP after skip.
A BUY fill is a miss if 1s markout ≤ −ADVERSE_BP (entry quote got picked).
SELL fill markout is sold-too-early, not an entry-overlay miss — keep it separate.
Join fills to the last same-side ORDER_POSTED (never mix POST_SELL into BUY).
"""
from __future__ import annotations

import json
from pathlib import Path
from collections import Counter
from typing import Any, Dict, List, Optional, Union

ADVERSE_BP = 0.5
LEDGER_ADVERSE_BP = -1.8


def _wobi_bin(wobi: Optional[float]) -> str:
    if wobi is None:
        return "NA"
    w = float(wobi)
    if w >= 0.30:
        return "STRONG_BID"
    if w >= 0.05:
        return "WEAK_BID"
    if w >= -0.15:
        return "NEUTRAL"
    if w >= -0.35:
        return "WEAK_ASK"
    return "STRONG_ASK"


def _load_jsonl(path: Union[str, Path]) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def _mean(xs: List[float]) -> Optional[float]:
    if not xs:
        return None
    return round(sum(xs) / len(xs), 4)


def _posted_side(pred: Dict[str, Any]) -> str:
    ctx = str(pred.get("live_context") or "").upper()
    if "SELL" in ctx:
        return "SELL"
    if "BUY" in ctx:
        return "BUY"
    raw = str(pred.get("side") or (pred.get("ml") or {}).get("side") or "").upper()
    return "SELL" if "SELL" in raw else "BUY"


def _fill_side(row: Dict[str, Any]) -> str:
    raw = str(row.get("side") or "").upper()
    return "SELL" if "SELL" in raw else "BUY"


def score_records(
    shadow: List[Dict[str, Any]],
    ledger: Optional[List[Dict[str, Any]]] = None,
    adverse_bp: float = ADVERSE_BP,
) -> Dict[str, Any]:
    realized_1s: Dict[str, float] = {}
    realized_5s: Dict[str, float] = {}
    vetoes: List[Dict[str, Any]] = []
    markouts_1s: List[float] = []
    mu_err: List[float] = []

    predicts: Dict[str, Dict[str, Any]] = {}
    for row in shadow:
        kind = row.get("kind")
        rid = str(row.get("id") or "")
        if kind == "predict":
            predicts[rid] = row
            if row.get("event") == "ML_VETO":
                vetoes.append(row)
        elif kind == "realized":
            delta = row.get("delta_mid_bp")
            if delta is None:
                continue
            if int(row.get("horizon_s") or 0) == 1:
                realized_1s[rid] = float(delta)
            elif int(row.get("horizon_s") or 0) == 5:
                realized_5s[rid] = float(delta)
        elif kind == "markout" and int(row.get("horizon_s") or 0) == 1:
            if row.get("markout_bp") is not None:
                markouts_1s.append(float(row["markout_bp"]))

    for pred in predicts.values():
        rid = str(pred.get("id") or "")
        mu = pred.get("mu_1s_bp")
        d1 = realized_1s.get(rid)
        if mu is not None and d1 is not None:
            mu_err.append(float(d1) - float(mu))

    true_1s = false_1s = neutral_1s = pending = 0
    true_5s = false_5s = 0
    for v in vetoes:
        rid = str(v.get("id") or "")
        d1 = realized_1s.get(rid)
        if d1 is None:
            pending += 1
        elif d1 <= -adverse_bp:
            true_1s += 1
        elif d1 >= adverse_bp:
            false_1s += 1
        else:
            neutral_1s += 1
        d5 = realized_5s.get(rid)
        if d5 is None:
            continue
        if d5 <= -adverse_bp:
            true_5s += 1
        elif d5 >= adverse_bp:
            false_5s += 1

    mark_rows_1s = [
        r
        for r in shadow
        if r.get("kind") == "markout"
        and int(r.get("horizon_s") or 0) == 1
        and r.get("markout_bp") is not None
    ]
    buy_markouts = [float(r["markout_bp"]) for r in mark_rows_1s if _fill_side(r) != "SELL"]
    sell_markouts = [float(r["markout_bp"]) for r in mark_rows_1s if _fill_side(r) == "SELL"]
    missed = sum(1 for x in buy_markouts if x <= -adverse_bp)
    good = sum(1 for x in buy_markouts if x >= adverse_bp)
    flat = len(buy_markouts) - missed - good
    missed_sell = sum(1 for x in sell_markouts if x <= -adverse_bp)
    good_sell = sum(1 for x in sell_markouts if x >= adverse_bp)
    decided = true_1s + false_1s
    precision = round(true_1s / decided, 4) if decided else None
    caught = true_1s + missed
    recall = round(true_1s / caught, 4) if caught else None

    posted = sorted(
        [p for p in predicts.values() if p.get("event") == "ORDER_POSTED"],
        key=lambda r: float(r.get("ts") or 0.0),
    )
    fills = [r for r in shadow if r.get("kind") == "fill"]
    mark_by_id = {
        str(r.get("id") or ""): r
        for r in mark_rows_1s
    }

    def _last_posted(ts: float, side: str) -> Optional[Dict[str, Any]]:
        best = None
        for p in posted:
            if float(p.get("ts") or 0.0) > ts:
                break
            if _posted_side(p) == side:
                best = p
        return best

    def _posted_for_fill(fr: Dict[str, Any], side: str) -> Optional[Dict[str, Any]]:
        pid = str(fr.get("predict_id") or "")
        pred = predicts.get(pid)
        if pred and pred.get("event") == "ORDER_POSTED" and _posted_side(pred) == side:
            return pred
        return _last_posted(float(fr.get("ts") or 0.0), side)

    miss_bins: Counter = Counter()
    good_bins: Counter = Counter()
    miss_sell_bins: Counter = Counter()
    good_sell_bins: Counter = Counter()
    for fr in fills:
        mk_row = mark_by_id.get(str(fr.get("id") or ""))
        if mk_row is None:
            continue
        mk = float(mk_row["markout_bp"])
        side = _fill_side(fr) if fr.get("side") else _fill_side(mk_row)
        pred = _posted_for_fill(fr, side)
        b = _wobi_bin(None if not pred else pred.get("wobi"))
        if side == "SELL":
            if mk <= -adverse_bp:
                miss_sell_bins[b] += 1
            elif mk >= adverse_bp:
                good_sell_bins[b] += 1
            continue
        if mk <= -adverse_bp:
            miss_bins[b] += 1
        elif mk >= adverse_bp:
            good_bins[b] += 1

    ledger_n = 0
    ledger_adverse = 0
    ledger_pnls: List[float] = []
    for row in ledger or []:
        pnl = row.get("pnl_bp")
        if pnl is None:
            continue
        ledger_n += 1
        ledger_pnls.append(float(pnl))
        if float(pnl) <= LEDGER_ADVERSE_BP:
            ledger_adverse += 1

    return {
        "adverse_bp": adverse_bp,
        "veto_n": len(vetoes),
        "true_veto_1s": true_1s,
        "false_veto_1s": false_1s,
        "neutral_veto_1s": neutral_1s,
        "pending_veto": pending,
        "true_veto_5s": true_5s,
        "false_veto_5s": false_5s,
        "precision_1s": precision,
        "fill_markout_n": len(markouts_1s),
        "fill_markout_buy_n": len(buy_markouts),
        "fill_markout_sell_n": len(sell_markouts),
        "missed_adverse_1s": missed,
        "missed_adverse_sell_1s": missed_sell,
        "good_pass_1s": good,
        "good_pass_sell_1s": good_sell,
        "flat_pass_1s": flat,
        "recall_vs_fill_adverse_1s": recall,
        "mean_fill_markout_1s": _mean(markouts_1s),
        "mean_fill_markout_buy_1s": _mean(buy_markouts),
        "mean_fill_markout_sell_1s": _mean(sell_markouts),
        "mean_mu_error_1s": _mean(mu_err),
        "mu_error_n": len(mu_err),
        "ledger_n": ledger_n,
        "ledger_adverse_cut": ledger_adverse,
        "ledger_mean_pnl_bp": _mean(ledger_pnls),
        "miss_by_wobi_bin": dict(miss_bins),
        "good_by_wobi_bin": dict(good_bins),
        "miss_sell_by_wobi_bin": dict(miss_sell_bins),
        "good_sell_by_wobi_bin": dict(good_sell_bins),
    }


def score_files(
    shadow_path: Union[str, Path],
    ledger_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    return score_records(_load_jsonl(shadow_path), _load_jsonl(ledger_path) if ledger_path else None)
