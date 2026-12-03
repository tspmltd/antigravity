#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Promotion Gate v2 — Honest exec × 5-Fold WF × 3×3 plateau × absolute profit × multiple testing.

Shared by audit_agent_work.py, unified_critic_sentinel.py, autonomous_247_loop.py.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))

# v2 cutover: records at/after this ts (or audit_schema_version>=2) enter Gate e.
V2_CUTOVER_TS_JST = datetime(2026, 12, 3, 0, 0, 0, tzinfo=JST)

ALLOWED_EXEC_MODELS = frozenset({
    "HONEST_MAKER",
    "HYBRID_TAKER_MAKER",
    "HONEST_TAKER",
})

FORBIDDEN_SWEET_EXEC = frozenset({
    "mid_markout",
    "touch_instant_fill",
    "MID_MARKOUT",
    "TOUCH_INSTANT_FILL",
})

VERDICT_VERIFIED_PASS_V2 = "VERIFIED_PASS_V2"
LEGACY_PRE_HONEST = "LEGACY_PRE_HONEST"


def _as_float(v: Any, default: float = float("nan")) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _as_int(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


def _parse_ts(entry: Dict[str, Any]) -> Optional[datetime]:
    raw = (
        entry.get("timestamp_jst")
        or entry.get("ts_jst")
        or entry.get("created_at_jst")
        or entry.get("timestamp")
    )
    if raw is None:
        return None
    try:
        s = str(raw).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def is_v2_scope(entry: Dict[str, Any]) -> bool:
    """True when audit_schema_version>=2 or record timestamp >= V2 cutover."""
    schema = entry.get("audit_schema_version")
    try:
        if int(schema) >= 2:
            return True
    except (TypeError, ValueError):
        pass
    ts = _parse_ts(entry)
    if ts is not None and ts >= V2_CUTOVER_TS_JST:
        return True
    return False


def is_pass_verdict(entry: Dict[str, Any]) -> bool:
    v = str(entry.get("verdict") or entry.get("status") or "").upper()
    return v in {"PASS", VERDICT_VERIFIED_PASS_V2}


def _exec_model(entry: Dict[str, Any]) -> str:
    return str(
        entry.get("exec_model")
        or entry.get("execution_model")
        or entry.get("fill_model")
        or ""
    ).strip()


def _oos_n(entry: Dict[str, Any]) -> int:
    return _as_int(
        entry.get("oos_n")
        or entry.get("n_oos")
        or entry.get("oos_sample_size_n")
        or 0
    )


def _train_pf(entry: Dict[str, Any]) -> float:
    return _as_float(
        entry.get("train_pf")
        if entry.get("train_pf") is not None
        else entry.get("PF_train")
    )


def _oos_pf(entry: Dict[str, Any]) -> float:
    return _as_float(
        entry.get("oos_pf")
        if entry.get("oos_pf") is not None
        else entry.get("PF")
        if entry.get("PF") is not None
        else entry.get("pf")
    )


def _oos_net_bp(entry: Dict[str, Any]) -> float:
    return _as_float(
        entry.get("oos_net_bp")
        if entry.get("oos_net_bp") is not None
        else entry.get("net_delta_bp")
        if entry.get("net_delta_bp") is not None
        else entry.get("net_bp")
    )


def _wf_folds(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    folds = entry.get("wf_folds")
    if isinstance(folds, list):
        return [f for f in folds if isinstance(f, dict)]
    return []


def _wf_profitable_count(folds: Sequence[Dict[str, Any]]) -> int:
    n = 0
    for f in folds:
        pf = _as_float(f.get("pf") if f.get("pf") is not None else f.get("PF"))
        if pf == pf and pf > 1.0:  # not NaN
            n += 1
    return n


def _adjusted_p_ok(entry: Dict[str, Any]) -> Tuple[bool, str]:
    trials = _as_int(entry.get("trials_tested"), default=-1)
    if trials < 1:
        return False, "trials_tested_missing_or_lt_1"
    adj = entry.get("adjusted_p_value")
    if adj is not None:
        adj_f = _as_float(adj)
        if adj_f == adj_f and adj_f < 0.05:
            return True, f"adjusted_p_value={adj_f}"
        return False, f"adjusted_p_value={adj_f}>=0.05"
    p = _as_float(entry.get("p_value"), default=1.0)
    if p != p:
        p = 1.0
    bonf = p * float(trials)
    if bonf < 0.05:
        return True, f"p*trials={bonf}"
    return False, f"p*trials={bonf}>=0.05"


def evaluate_v2_gates(entry: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Return (ok, failure_reasons). All six economic realism checks must pass."""
    reasons: List[str] = []

    em = _exec_model(entry)
    if em not in ALLOWED_EXEC_MODELS:
        reasons.append(f"exec_model={em or 'MISSING'} not in {sorted(ALLOWED_EXEC_MODELS)}")
    if em in FORBIDDEN_SWEET_EXEC or em.lower() in {x.lower() for x in FORBIDDEN_SWEET_EXEC}:
        reasons.append(f"forbidden_sweet_exec={em}")

    train_pf = _train_pf(entry)
    oos_pf = _oos_pf(entry)
    oos_n = _oos_n(entry)
    if not (train_pf == train_pf and train_pf >= 1.15):
        reasons.append(f"train_pf={train_pf} < 1.15")
    if not (oos_pf == oos_pf and oos_pf >= 1.20):
        reasons.append(f"oos_pf={oos_pf} < 1.20")
    if oos_n < 30:
        reasons.append(f"oos_n={oos_n} < 30")

    folds = _wf_folds(entry)
    if len(folds) < 5:
        reasons.append(f"wf_folds_len={len(folds)} < 5")
    else:
        ok_folds = _wf_profitable_count(folds)
        if ok_folds < 4:
            reasons.append(f"wf_profitable={ok_folds}/5 < 4")

    plateau = entry.get("plateau_3x3_pass")
    if plateau is not True:
        reasons.append(f"plateau_3x3_pass={plateau}")

    oos_net = _oos_net_bp(entry)
    if not (oos_net == oos_net and oos_net > 0.0):
        reasons.append(f"oos_net_bp={oos_net} <= 0")

    if "control_pf" in entry and entry.get("control_pf") is not None:
        control_pf = _as_float(entry.get("control_pf"))
        if oos_pf == oos_pf and control_pf == control_pf:
            if not (oos_pf > control_pf):
                reasons.append(f"oos_pf={oos_pf} <= control_pf={control_pf}")

    adj_ok, adj_detail = _adjusted_p_ok(entry)
    if not adj_ok:
        reasons.append(adj_detail)

    return (len(reasons) == 0), reasons


def classify_ledger_pass(entry: Dict[str, Any]) -> str:
    """Return VERIFIED_PASS_V2 | REJECTED_BY_CRITIC | LEGACY_PRE_HONEST | NOT_PASS."""
    if not is_pass_verdict(entry):
        return "NOT_PASS"
    v = str(entry.get("verdict") or "").upper()
    if v == VERDICT_VERIFIED_PASS_V2:
        ok, _ = evaluate_v2_gates(entry)
        return VERDICT_VERIFIED_PASS_V2 if ok else "REJECTED_BY_CRITIC"
    if not is_v2_scope(entry):
        return LEGACY_PRE_HONEST
    ok, _ = evaluate_v2_gates(entry)
    return VERDICT_VERIFIED_PASS_V2 if ok else "REJECTED_BY_CRITIC"


def make_valid_v2_pass_record(**overrides: Any) -> Dict[str, Any]:
    """Factory for tests: a record that satisfies all v2 gates."""
    base: Dict[str, Any] = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "hypothesis_id": "V2_VALID_RULE",
        "exec_model": "HONEST_MAKER",
        "train_pf": 1.20,
        "oos_pf": 1.30,
        "oos_n": 40,
        "oos_net_bp": 12.5,
        "net_delta_bp": 12.5,
        "plateau_3x3_pass": True,
        "trials_tested": 10,
        "p_value": 0.001,
        "adjusted_p_value": 0.01,
        "wf_folds": [{"pf": 1.1}, {"pf": 1.2}, {"pf": 1.05}, {"pf": 1.3}, {"pf": 0.9}],
        "leave_top3_net_bp": 5.0,
        "PF": 1.30,
        "stdout_sha256": "deadbeefcafebabe",
        "ts_jst": "2026-12-03T12:00:00+09:00",
        "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
        "conditions": [{"feature": "spread_bp", "op": ">=", "threshold": 2.0}],
    }
    base.update(overrides)
    return base
