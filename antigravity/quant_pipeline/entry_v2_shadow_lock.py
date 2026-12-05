"""Frozen Phase-1B ENTRY v2 Shadow observers (A2 / C3 / B1).

Baseline stays TF2BP_v1. These keys only log research fires + outcomes.
Thresholds are locked from Discovery — do not re-fit online.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
LOCK_PATH = AG / "configs" / "tf2bp_entry_v2_shadow_lock.json"
EPS = 1e-9
COST_BP = 1.84


def load_lock(path: Path = LOCK_PATH) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def clip01(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def features_from_obs(obs: Dict[str, Any]) -> Dict[str, float]:
    mid = float(obs.get("mid") or 0) or 1.0
    buy10 = float(obs.get("buy10") or 0)
    sell10 = float(obs.get("sell10") or 0)
    buy60 = float(obs.get("buy60") or 0)
    sell60 = float(obs.get("sell60") or 0)
    ac = float(obs.get("ask_cancel") or 0)
    ar = float(obs.get("ask_refill") or 0)
    dep = ac / (ac + ar + EPS)
    micro = (float(obs.get("micro_dev") or 0) / mid) * 1e4
    aggr60 = buy60 / (buy60 + sell60 + EPS)
    aggr10 = buy10 / (buy10 + sell10 + EPS)
    d10 = float(obs.get("flow_delta10") or 0)
    past60 = float(obs.get("past_mid_return_60s_bp") or 0)
    past180 = float(obs.get("past_mid_return_180s_bp") or 0)
    score_v2_liq = clip01(aggr60 * (1.0 - dep) * (0.5 + 0.5 * math.tanh(micro / 2.0)))
    broken = aggr60 >= 0.55 and dep >= 0.55
    return {
        "buy_aggr60": aggr60,
        "buy_aggr10": aggr10,
        "ask_deplete_ratio": dep,
        "ask_cancel": ac,
        "ask_refill": ar,
        "micro_dev_bp": micro,
        "score_v2_liq": score_v2_liq,
        "past60": past60,
        "past180": past180,
        "d10": d10,
        "imb": float(obs.get("imbalance") or 0),
        "mid_improve": 1.0 if past60 > past180 else 0.0,
        "buy_confirm10": 1.0 if (d10 > 0 and aggr10 >= 0.55) else 0.0,
        "bg_weak_sell": 1.0 if (past180 <= 0 or float(obs.get("flow_delta180") or 0) <= 0) else 0.0,
        "broken": 1.0 if broken else 0.0,
        "baseline": 1.0 if float(obs.get("raw_ask_score") or 0) >= 0.55 else 0.0,
    }


class EntryV2ShadowLock:
    """Evaluate locked A2/C3/B1 gates; queue pending outcome joins."""

    def __init__(self, lock: Optional[Dict[str, Any]] = None):
        self.lock = lock or load_lock()
        self.thr = self.lock["discovery_thresholds_frozen"]
        self.pending: List[Dict[str, Any]] = []
        self.counts = {k: 0 for k in self.lock["priority_order"]}
        self.counts["TF2BP_v1_Baseline"] = 0

    def evaluate(self, obs: Dict[str, Any]) -> Dict[str, bool]:
        f = features_from_obs(obs)
        t = self.thr
        a2 = (
            f["buy_aggr60"] >= float(t["buy_aggr60_p50"])
            and f["micro_dev_bp"] >= float(t["micro_dev_bp_p60"])
            and f["ask_refill"] >= f["ask_cancel"]
            and f["ask_deplete_ratio"] <= float(t["ask_deplete_ratio_p40"])
        )
        c3 = (
            f["score_v2_liq"] >= float(t["score_v2_liq_p80"])
            and f["mid_improve"] >= 1.0
            and f["buy_confirm10"] >= 1.0
        )
        b1 = (
            f["bg_weak_sell"] >= 1.0
            and f["mid_improve"] >= 1.0
            and f["buy_confirm10"] >= 1.0
            and f["broken"] < 1.0
            and f["micro_dev_bp"] >= float(t["micro_dev_bp_p50"])
        )
        base = f["baseline"] >= 1.0
        return {
            "TF2BP_v1_Baseline": base,
            "A2_buy_aggr_x_micro_x_refill": a2,
            "C3_score_v2_liq_transition": c3,
            "B1_transition_core": b1,
        }

    def on_observation(self, obs: Dict[str, Any]) -> List[Dict[str, Any]]:
        fires = self.evaluate(obs)
        f = features_from_obs(obs)
        rows = []
        for key, hit in fires.items():
            if not hit:
                continue
            self.counts[key] = self.counts.get(key, 0) + 1
            row = {
                "ts_wall": time.time(),
                "timestamp": obs.get("timestamp"),
                "observation_id": obs.get("observation_id"),
                "bar_start_ms": obs.get("bar_start_ms"),
                "candidate_key": key,
                "role": (self.lock.get("roles") or {}).get(key, "baseline"),
                "priority": (
                    self.lock.get("priority_order") or []
                ).index(key)
                if key in (self.lock.get("priority_order") or [])
                else -1,
                "entry_mid": obs.get("mid"),
                "wire": "NO",
                "features": f,
                "future_pending": True,
            }
            rows.append(row)
            self.pending.append(
                {
                    "observation_id": obs.get("observation_id"),
                    "candidate_key": key,
                    "entry_mid": float(obs.get("mid") or 0),
                    "bar_start_ms": obs.get("bar_start_ms"),
                    "needed": {30: None, 60: None, 120: None},
                }
            )
        return rows

    def resolve_with_mid(self, mid: float, bar_start_ms: int) -> List[Dict[str, Any]]:
        """Fill pending futures when newer bars arrive (same as shadow horizons)."""
        done = []
        keep = []
        for item in self.pending:
            entry = float(item["entry_mid"] or 0)
            if entry <= 0:
                continue
            age_s = (int(bar_start_ms) - int(item["bar_start_ms"] or 0)) / 1000.0
            ret = (mid / entry - 1.0) * 1e4
            for h in list(item["needed"].keys()):
                if item["needed"][h] is None and age_s + 1e-9 >= float(h):
                    item["needed"][h] = ret
            if all(v is not None for v in item["needed"].values()):
                mid60 = float(item["needed"][60])
                done.append(
                    {
                        "observation_id": item["observation_id"],
                        "candidate_key": item["candidate_key"],
                        "mid30_bp": item["needed"][30],
                        "mid60_bp": mid60,
                        "mid120_bp": item["needed"][120],
                        "exec60_bp": mid60 - COST_BP,
                        "cost_haircut_bp": COST_BP,
                        "wire": "NO",
                    }
                )
            else:
                keep.append(item)
        self.pending = keep
        return done
