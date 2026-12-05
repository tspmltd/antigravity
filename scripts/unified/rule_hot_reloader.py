#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/unified/rule_hot_reloader.py — Hot Reloader for Shadow Rules.

Governance Invariants:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = False

Phase A: pinned EXIT_HAZARD / ML_INVENTORY_HAZARD_* load without oos evidence gate.
Reload + observe events append to data/audit/unified_shadow_eval.jsonl (SoT log).
"""
from __future__ import annotations

import json
import operator
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
OPS: Dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}

DEFAULT_SHADOW_EVAL_LOG = (
    Path(__file__).resolve().parents[2] / "data" / "audit" / "unified_shadow_eval.jsonl"
)
SHADOW_EVAL_MAX_BYTES = 50 * 1024 * 1024  # 50MB rotation


def _rotate_shadow_eval_log(path: Path, max_bytes: int = SHADOW_EVAL_MAX_BYTES) -> None:
    if not path.exists():
        return
    try:
        if path.stat().st_size < max_bytes:
            return
        bak = path.with_suffix(path.suffix + ".1")
        if bak.exists():
            bak.unlink()
        os.replace(path, bak)
    except Exception:
        pass


def append_shadow_eval_event(
    event: Dict[str, Any],
    *,
    path: Path | None = None,
) -> None:
    """Append one JSONL row to unified_shadow_eval.jsonl (observe-only SoT)."""
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    out = path or DEFAULT_SHADOW_EVAL_LOG
    out.parent.mkdir(parents=True, exist_ok=True)
    _rotate_shadow_eval_log(out)
    row = dict(event)
    row.setdefault("ts_jst", datetime.now(JST).isoformat())
    row.setdefault("governance_lock", {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": False,
    })
    with out.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _is_observe_pin_rule(rule: Dict[str, Any]) -> bool:
    rid = str(rule.get("rule_id") or "")
    rtype = str(rule.get("rule_type") or "")
    if bool(rule.get("shadow_lane_pin")):
        return True
    if rtype == "EXIT_HAZARD":
        return True
    if rid.startswith("ML_INVENTORY_HAZARD"):
        return True
    return False


class RuleHotReloader:
    """Low-overhead, fail-closed hot reloader for shadow rules."""

    def __init__(
        self,
        config_path: Path | str,
        check_interval_sec: float = 60.0,
        eval_log_path: Path | str | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.check_interval_sec = check_interval_sec
        self.eval_log_path = Path(eval_log_path) if eval_log_path else DEFAULT_SHADOW_EVAL_LOG
        self.last_check_ts: float = 0.0
        self.last_mtime: float = 0.0
        self.active_veto_rules: List[Dict[str, Any]] = []
        self.active_observe_rules: List[Dict[str, Any]] = []
        self.last_reload_success: bool = False
        self._load_rules()

    def maybe_reload(self, now_ts: Optional[float] = None) -> bool:
        """Check if rules need reloading. Disk I/O is skipped if interval not elapsed."""
        now = now_ts if now_ts is not None else time.time()
        if (now - self.last_check_ts) < self.check_interval_sec:
            return False

        self.last_check_ts = now
        try:
            if not self.config_path.exists():
                return False
            mtime = self.config_path.stat().st_mtime
            if mtime == self.last_mtime:
                return False
            return self._load_rules()
        except Exception:
            return False

    def _load_rules(self) -> bool:
        """Parse JSON and validate governance and evidence criteria (Fail-Closed)."""
        if not self.config_path.exists():
            return False

        try:
            mtime = self.config_path.stat().st_mtime
            with self.config_path.open("r", encoding="utf-8") as f:
                data = json.load(f)

            # Governance verification
            target_env = data.get("target_env")
            gov_lock = data.get("governance_lock", {})
            if target_env != "UNIFIED_DRYRUN_SHADOW":
                return False
            if gov_lock.get("LIVE") != "OFF" or gov_lock.get("AUTO_APPLY_LIVE") is not False:
                return False
            if gov_lock.get("WIRE") != "NO" or gov_lock.get("ENFORCE") != 0:
                return False

            raw_rules = data.get("active_rules", [])
            valid_veto_rules = []
            observe_rules = []

            for r in raw_rules:
                if not r.get("enabled", False):
                    continue

                rule_type = r.get("rule_type", "ENTRY_VETO")
                rule_id = r.get("rule_id", "UNKNOWN_RULE")
                is_pin = _is_observe_pin_rule(r)

                # Evidence checks (skipped for pinned EXIT_HAZARD / InventoryHazard observe)
                if not is_pin:
                    evidence = r.get("evidence", {})
                    oos_n = int(evidence.get("oos_n") or 0)
                    p_val = float(
                        evidence.get("p_value") if evidence.get("p_value") is not None else 1.0
                    )
                    net_delta = float(evidence.get("net_delta_bp") or 0.0)
                    if oos_n < 30 or p_val >= 0.05 or net_delta <= 0.0:
                        continue

                # Parse conditions list (AND composite logic) with single condition fallback
                raw_conds = r.get("conditions")
                parsed_conds = []
                if isinstance(raw_conds, list) and len(raw_conds) > 0:
                    for c in raw_conds:
                        if isinstance(c, dict):
                            feat = c.get("feature")
                            op = c.get("op")
                            thr = c.get("threshold")
                            if feat and op in OPS and thr is not None:
                                parsed_conds.append({
                                    "feature": feat,
                                    "op_fn": OPS[op],
                                    "threshold": float(thr),
                                    "op": op,
                                })
                if not parsed_conds:
                    condition = r.get("condition", {})
                    feature = condition.get("feature")
                    op_str = condition.get("op")
                    threshold = condition.get("threshold")
                    if feature and op_str in OPS and threshold is not None:
                        parsed_conds.append({
                            "feature": feature,
                            "op_fn": OPS[op_str],
                            "threshold": float(threshold),
                            "op": op_str,
                        })

                if not parsed_conds:
                    continue

                entry = {
                    "rule_id": rule_id,
                    "rule_type": rule_type,
                    "conditions": parsed_conds,
                    "shadow_lane_pin": bool(r.get("shadow_lane_pin")),
                    "enforce": int(r.get("enforce") or 0),
                    # Backward compatibility for single condition inspection
                    "feature": parsed_conds[0]["feature"],
                    "op_fn": parsed_conds[0]["op_fn"],
                    "threshold": parsed_conds[0]["threshold"],
                }
                if is_pin or rule_type == "EXIT_HAZARD":
                    observe_rules.append(entry)
                else:
                    valid_veto_rules.append(entry)

            # Commit new rules atomically
            self.active_veto_rules = valid_veto_rules
            self.active_observe_rules = observe_rules
            self.last_mtime = mtime
            self.last_reload_success = True

            append_shadow_eval_event(
                {
                    "event": "RULE_HOT_RELOAD",
                    "config_path": str(self.config_path),
                    "veto_n": len(valid_veto_rules),
                    "observe_n": len(observe_rules),
                    "rule_ids": [x["rule_id"] for x in valid_veto_rules + observe_rules],
                    "inventory_hazard_ids": [
                        x["rule_id"]
                        for x in observe_rules
                        if str(x["rule_id"]).startswith("ML_INVENTORY_HAZARD")
                    ],
                },
                path=self.eval_log_path,
            )
            return True

        except Exception:
            # Fail-closed: maintain previous valid state
            return False

    def evaluate_shadow_veto(self, features: Dict[str, float]) -> Tuple[bool, str]:
        """Ultra-fast hot-path evaluation (< 0.05ms) against active veto rules (AND logic)."""
        for r in self.active_veto_rules:
            conds = r.get("conditions", [])
            if not conds:
                continue
            all_match = True
            for c in conds:
                feat_val = features.get(c["feature"])
                if feat_val is None or not c["op_fn"](feat_val, c["threshold"]):
                    all_match = False
                    break
            if all_match:
                return True, r["rule_id"]
        return False, ""
