#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/unified/challenger_arena.py — Hot-reload Challenger slots for Unified DRYRUN.

Governance:
  WIRE = "NO" / ENFORCE = 0 / LIVE = "OFF" / AUTO_APPLY_LIVE = False
Max simultaneous active arena slots: 8 (+ promoted_hold retained for DRYRUN).
Lane A baselines are never mutated.
"""
from __future__ import annotations

import json
import operator
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

OPS: Dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}

MAX_ARENA_SLOTS = 8
LANE_A_FROZEN = ("MS1x2_PROT", "WOBIMM4x2_PROT")
ALLOWED_PARENT_BASES = ("MS1x2_PROT", "WOBIMM4x2_PROT")
FORBIDDEN_STRUCTURES = (
    "market_order_abuse",
    "immediate_timeout_market_stoploss",
    "best_quote_thin_profit_passive_wait",
)
ALLOWED_CHALLENGER_STATUSES = (
    "READY_FOR_ARENA",
    "ACTIVE_ARENA",
    "PROMOTED_LIVE_CANDIDATE",
    "PROMOTED_HOLD",
)
# PRUNED is intentionally excluded — defs retained but not evaluated


class ChallengerArenaReloader:
    """Load arena_registry.json and challenger defs; fail-closed."""

    def __init__(
        self,
        registry_path: Path | str,
        check_interval_sec: float = 60.0,
    ) -> None:
        self.registry_path = Path(registry_path)
        self.check_interval_sec = check_interval_sec
        self.last_check_ts: float = 0.0
        self.last_mtime: float = 0.0
        self.active: Dict[str, Dict[str, Any]] = {}
        self._load()

    def maybe_reload(self, now_ts: Optional[float] = None) -> bool:
        now = now_ts if now_ts is not None else time.time()
        if (now - self.last_check_ts) < self.check_interval_sec:
            return False
        self.last_check_ts = now
        try:
            if not self.registry_path.exists():
                if self.active:
                    self.active = {}
                    return True
                return False
            mtime = self.registry_path.stat().st_mtime
            if mtime == self.last_mtime:
                return False
            return self._load()
        except Exception:
            return False

    def _load(self) -> bool:
        if not self.registry_path.exists():
            self.active = {}
            return True
        try:
            mtime = self.registry_path.stat().st_mtime
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except Exception:
            return False

        lock = data.get("governance_lock") or {}
        if (
            lock.get("WIRE") != "NO"
            or int(lock.get("ENFORCE", 1)) != 0
            or lock.get("LIVE") != "OFF"
            or lock.get("AUTO_APPLY_LIVE") is not False
        ):
            return False

        active_slots: List[Dict[str, Any]] = list(data.get("active") or [])[:MAX_ARENA_SLOTS]
        hold_slots: List[Dict[str, Any]] = list(data.get("promoted_hold") or [])
        # Active exploration slots first; promoted_hold retained for Unified DRYRUN compare
        slots: List[Dict[str, Any]] = list(active_slots) + list(hold_slots)
        loaded: Dict[str, Dict[str, Any]] = {}
        for slot in slots:
            sid = str(slot.get("strategy_id") or "")
            if not sid.startswith("CH_"):
                continue
            def_path = Path(str(slot.get("def_path") or ""))
            if not def_path.is_absolute():
                # resolve relative to antigravity root (parents of data/)
                root = self.registry_path
                for _ in range(6):
                    root = root.parent
                    if (root / "scripts").is_dir():
                        break
                def_path = root / def_path
            if not def_path.exists():
                continue
            try:
                cdef = json.loads(def_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if cdef.get("status") not in ALLOWED_CHALLENGER_STATUSES:
                continue
            base = str(cdef.get("base_strategy") or "")
            if not base:
                continue
            if base not in ALLOWED_PARENT_BASES:
                continue
            # Clone Lane A parent behavior only; never mutate Lane A itself
            struct = cdef.get("structure") or {}
            if struct.get("order_type") != "LIMIT_MAKER_ONLY":
                continue
            if struct.get("no_immediate_timeout_market_sl") is not True:
                continue
            if struct.get("no_thin_profit_best_passive") is not True:
                continue
            rejected = set(cdef.get("forbidden_structures_rejected") or [])
            if not all(b in rejected for b in FORBIDDEN_STRUCTURES):
                continue
            slot_obj: Dict[str, Any] = {
                "strategy_id": sid,
                "base_strategy": base,
                "entry_gates": list(cdef.get("entry_gates") or []),
                "structure": dict(struct),
                "def_path": str(def_path),
                "status": cdef.get("status"),
            }
            if cdef.get("exit_controls"):
                ec = dict(cdef["exit_controls"])
                # Runtime MFE arm only — never treat as Feature Lake columns
                if str(ec.get("exit_type") or "") == "PASSIVE_MAKER_LOCK":
                    slot_obj["exit_controls"] = ec
            loaded[sid] = slot_obj
        self.active = loaded
        self.last_mtime = mtime
        return True

    def strategy_ids(self) -> List[str]:
        return sorted(self.active.keys())

    def get(self, strategy_id: str) -> Optional[Dict[str, Any]]:
        return self.active.get(strategy_id)


def feature_snapshot(
    m: Dict[str, Any],
    flow: Dict[str, Any],
    bb: float,
    ba: float,
    mid: float,
) -> Dict[str, float]:
    """Map realtime board/flow into challenger gate feature names."""
    spread_bp = ((ba - bb) / mid * 1e4) if mid > 0 else 0.0
    cancel_spread = float(flow.get("cancel_spread") or 0.0)
    own_rf = float(flow.get("own_refill_ratio") or 0.5)
    td_2s = float(flow.get("td_2s") or 0.0)
    micro_dev = float(m.get("micro_dev_bp") or m.get("norm_disloc") or m.get("micro_dev") or 0.0)
    return {
        "spread_bp": spread_bp,
        "cancel_velocity_qty_1s": abs(cancel_spread),
        "cancel_velocity_cnt_1s": 1.0 if abs(cancel_spread) > 0 else 0.0,
        "book_replenish_ratio": own_rf,
        "queue_depletion_rate_bid": max(0.0, -td_2s),
        "queue_depletion_rate_ask": max(0.0, td_2s),
        "wobi": float(m.get("wobi") or 0.0),
        "l1_ratio": float(m.get("l1_ratio") or 0.5),
        "micro_dev_bp": micro_dev,
        "micro_dev": micro_dev,
    }


def gates_allow_entry(gates: List[Dict[str, Any]], feats: Dict[str, float]) -> bool:
    """ALL gates must pass (ALLOW_ONLY_IF semantics). Empty gates → reject (fail-closed)."""
    if not gates:
        return False
    for g in gates:
        feat = str(g.get("feature") or "")
        op = str(g.get("op") or "")
        thr = float(g.get("threshold") or 0.0)
        fn = OPS.get(op)
        if fn is None or feat not in feats:
            return False
        if not fn(float(feats[feat]), thr):
            return False
    return True
