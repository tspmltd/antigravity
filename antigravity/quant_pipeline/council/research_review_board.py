"""
antigravity/quant_pipeline/council/research_review_board.py
Research Review Board (旧4AGENT評議会: 自律研究ガバナンス審査会)

[役割]
1. リアルタイムの売買判定 (BUY/SELL) を完全排除
2. 各専門Agentから提出された AgentReportPayload (構造化エビデンス) を一括審査
3. 統計的有意性 (N >= 30, p < 0.05) と反事実改善幅 (cf_delta_bp > 0) を機械判定
4. 人間の承認 (Council / Librarian) 向けに総合プロモーション判定を下す
"""

import os
import json
import logging
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Union
from pydantic import BaseModel, Field

from antigravity.quant_pipeline.agents.adverse_veto_gate import AdverseVetoGate

logger = logging.getLogger(__name__)

AUTO_APPLY: bool = False
WIRE: bool = False
ENFORCE: bool = False
LIVE = "OFF"
AUTO_APPLY_LIVE = False
WIRE_STR = "NO"
ENFORCE_INT = 0

assert AUTO_APPLY is False, "CRITICAL: AUTO_APPLY must remain False."
assert WIRE is False, "CRITICAL: WIRE must remain False."
assert ENFORCE is False, "CRITICAL: ENFORCE must remain False."
assert (
    WIRE_STR == "NO"
    and ENFORCE_INT == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"


class BoardReviewDecision(BaseModel):
    agent_name: str
    hypothesis_id: str
    statistically_sound: bool
    economic_pass: bool
    board_verdict: str = Field(..., description="SHADOW_APPROVED | NEED_MORE_DATA | REJECT | KEEP_FROZEN")
    reason: str


class BoardReviewSummary(BaseModel):
    timestamp_utc: str
    total_reviewed: int
    approved_for_shadow: int
    decisions: List[BoardReviewDecision]
    governance_state: Dict[str, Any] = Field(
        default_factory=lambda: {
            "wire": "NO",
            "enforce": 0,
            "live": "OFF",
            "auto_apply": False
        }
    )


class ResearchReviewBoard:
    """
    自律研究組織の最高審査機関。
    """
    def __init__(self, audit_dir: str = "data/audit"):
        self.audit_dir = audit_dir
        self.adverse_veto_gate = AdverseVetoGate()

    def evaluate_adverse_shadow_slot(
        self,
        adverse_score: Optional[Union[float, int]],
        *,
        profile: str = "INVENTORY_MM",
        side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """【ADVERSE 専門防護】CSR-539 Risk Veto slot (SHADOW). Direction untouched."""
        assert (
            WIRE_STR == "NO"
            and ENFORCE_INT == 0
            and LIVE == "OFF"
            and AUTO_APPLY_LIVE is False
        ), "GOVERNANCE_VIOLATION"
        gate = self.adverse_veto_gate.evaluate(
            adverse_score, profile=profile, side=side
        )
        shadow_action = None
        if gate.get("veto"):
            shadow_action = "HOLD (VETOED_BY_ADVERSE_CSR539)"
        return {
            "slot": "AdverseResearch",
            "gate": gate,
            "shadow_action": shadow_action,
            "direction_modified": False,
        }

    def evaluate_agent_reports(self, reports: List[Any]) -> BoardReviewSummary:
        # Lazy import: base_agent payload may be unavailable in slim test envs
        try:
            from antigravity.quant_pipeline.agents.base_agent import AgentReportPayload  # noqa: F401
        except Exception:
            AgentReportPayload = None  # type: ignore

        decisions: List[BoardReviewDecision] = []
        approved_count = 0

        for r in reports:
            # 1. 統計的健全性の審査 (N数とp値)
            ev = r.evidence
            n_ok = ev.sample_size_n >= 30
            p_ok = (ev.p_value is not None and ev.p_value < 0.05) if ev.p_value is not None else (n_ok and not ev.in_sample)
            stat_sound = n_ok and p_ok

            # 2. 経済的有意性の審査 (反事実差分)
            cf = r.counterfactual
            econ_pass = (cf is not None and cf.cf_delta_bp > 0 and cf.hazard_reduced) if cf else False

            # 3. 総合判定
            if r.recommended_action == "PROPOSE_SHADOW" and stat_sound and econ_pass:
                verdict = "SHADOW_APPROVED"
                reason = f"有意なエビデンス確認 (N={ev.sample_size_n}, Δ={cf.cf_delta_bp:.1f}bp, Hazard軽減)"
                approved_count += 1
            elif not n_ok:
                verdict = "NEED_MORE_DATA"
                reason = f"標本数不足 (N={ev.sample_size_n} < 30)"
            elif not econ_pass:
                verdict = "REJECT"
                reason = "反事実検証における経済的改善（Net EV）未達"
            else:
                verdict = "KEEP_FROZEN"
                reason = "提案アクション維持基準内"

            decisions.append(BoardReviewDecision(
                agent_name=r.agent_name,
                hypothesis_id=r.hypothesis_id,
                statistically_sound=stat_sound,
                economic_pass=econ_pass,
                board_verdict=verdict,
                reason=reason
            ))

        summary = BoardReviewSummary(
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            total_reviewed=len(reports),
            approved_for_shadow=approved_count,
            decisions=decisions
        )

        self._export_summary(summary)
        return summary

    def _export_summary(self, summary: BoardReviewSummary):
        os.makedirs(self.audit_dir, exist_ok=True)
        out_file = os.path.join(self.audit_dir, "council_review_board_latest.json")
        with open(out_file, "w", encoding="utf-8") as f:
            f.write(summary.model_dump_json(indent=2))
