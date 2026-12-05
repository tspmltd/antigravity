"""CSR-532 P3/P4 PREPARE — FusionDecisionLogV2 + CounterfactualLog（未配線）。

IMPORTANT:
  - 現行 fusion_log / dryrun / UMM P0 経路には接続しない
  - live_writer 既定 False · ENABLE_FUSION_V2=1 かつ P0完了フラグ時のみ将来接続
  - Counterfactual は fusion レコードへネストせず別テーブル
  - 例示 PnL を書かない（NULL_PENDING / INVALID / VALID）
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from typing import Any, Dict, Optional

from .schema import (
    CounterfactualLog,
    EXECUTION_GATE_REASONS,
    FusionDecisionLogV2,
)


def new_decision_id(ts_ms: Optional[int] = None) -> str:
    t = int(ts_ms or time.time() * 1000)
    return f"dec_{t}_{uuid.uuid4().hex[:10]}"


def new_signal_id(ts_ms: Optional[int] = None) -> str:
    t = int(ts_ms or time.time() * 1000)
    return f"sig_{t}_{uuid.uuid4().hex[:8]}"


def parameter_hash(payload: Dict[str, Any]) -> str:
    raw = repr(sorted(payload.items())).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def gate_reason(
    *,
    execution_allowed: bool,
    veto: bool,
    decision_action: str,
    live_enabled: bool = False,
    wire: bool = False,
    observe: bool = True,
) -> str:
    if veto:
        return "HARD_VETO"
    if observe or not live_enabled:
        return "OBSERVE_MODE" if observe else "LIVE_DISABLED"
    if not wire:
        return "WIRE_DISABLED"
    if decision_action == "exit":
        # caller may override to NO_POSITION_TO_EXIT
        return "ALLOWED" if execution_allowed else "NO_POSITION_TO_EXIT"
    if decision_action == "hold":
        return "LOW_CONFIDENCE"
    if execution_allowed:
        return "ALLOWED"
    return "OBSERVE_MODE"


def build_fusion_v2_row(
    *,
    trend_direction: str,
    trend_strength: float,
    trend_regime: str,
    candidate_action: str,
    candidate_confidence: float,
    micro_state: str,
    pressure_side: str,
    pressure_score: float,
    veto: bool,
    veto_reason: str,
    adverse_score: float,
    decision_action: str,
    decision_confidence: float,
    execution_allowed: bool = False,
    execution_gate_reason: str = "OBSERVE_MODE",
    final_action: str = "hold",
    strategy_id: str = "fusion_council",
    strategy_version: str = "csr532_prepare",
    params: Optional[Dict[str, Any]] = None,
    ts_ms: Optional[int] = None,
    fake_breakout_flag: bool = False,
    latency_risk_flag: bool = False,
    size_multiplier: float = 0.0,
) -> FusionDecisionLogV2:
    if execution_gate_reason not in EXECUTION_GATE_REASONS:
        execution_gate_reason = "OBSERVE_MODE"
    ts = int(ts_ms or time.time() * 1000)
    ph = parameter_hash(params or {"observe": True, "enforce": 0})
    return FusionDecisionLogV2(
        timestamp=ts,
        decision_id=new_decision_id(ts),
        signal_id=new_signal_id(ts),
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        parameter_hash=ph,
        trend_direction=trend_direction,
        trend_strength=float(trend_strength),
        trend_regime=trend_regime,
        candidate_action=candidate_action,
        candidate_confidence=float(candidate_confidence),
        micro_state=micro_state,
        pressure_side=pressure_side,
        pressure_score=float(pressure_score),
        veto=bool(veto),
        veto_reason=veto_reason or "NONE",
        adverse_score=float(adverse_score),
        decision_action=decision_action,
        decision_confidence=float(decision_confidence),
        execution_allowed=bool(execution_allowed),
        execution_gate_reason=execution_gate_reason,
        final_action=final_action,
        realized_pnl_bp=None,
        fake_breakout_flag=fake_breakout_flag,
        latency_risk_flag=latency_risk_flag,
        size_multiplier=float(size_multiplier),
        live_writer=False,
    )


def build_cf_pending(
    decision_id: str,
    *,
    event: str,
    candidate_action: str,
    entry_ref_price: float,
    veto_reason: str = "",
    trend_strength: float = 0.0,
    ts_ms: Optional[int] = None,
) -> CounterfactualLog:
    """CF 行を NULL_PENDING で作成（例示PnLなし）。"""
    return CounterfactualLog(
        decision_id=decision_id,
        timestamp=int(ts_ms or time.time() * 1000),
        event=event,
        candidate_action=candidate_action,
        entry_ref_price=float(entry_ref_price),
        veto_reason=veto_reason,
        trend_strength=float(trend_strength),
        cf_status="NULL_PENDING",
        verdict=None,
    )


def finalize_cf_from_market(
    row: CounterfactualLog,
    *,
    pnl_1s: Optional[float],
    pnl_3s: Optional[float],
    pnl_10s: Optional[float],
    pnl_30s: Optional[float],
    mae: Optional[float],
    mfe: Optional[float],
    market_ok: bool,
) -> CounterfactualLog:
    """市場計算結果だけを埋める。先に SAVED と決めない。"""
    if not market_ok:
        row.cf_status = "INVALID"
        row.verdict = None
        return row
    row.cf_pnl_1s_bp = pnl_1s
    row.cf_pnl_3s_bp = pnl_3s
    row.cf_pnl_10s_bp = pnl_10s
    row.cf_pnl_30s_bp = pnl_30s
    row.cf_mae_bp = mae
    row.cf_mfe_bp = mfe
    if pnl_30s is None and pnl_1s is None and pnl_3s is None:
        row.cf_status = "NULL_PENDING"
        row.verdict = None
    else:
        row.cf_status = "VALID"
        row.verdict = CounterfactualLog.verdict_from_pnl30(pnl_30s)
    return row


def v2_cutover_enabled() -> bool:
    """環境フラグ + P0完了マーカー。どちらも必須（誤切替防止）。"""
    if os.environ.get("ENABLE_FUSION_V2", "0") != "1":
        return False
    marker = "/home/azureuser/antigravity/data/mm_research/daily/CSR521_P0_COMPLETE.flag"
    return os.path.isfile(marker)
