#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""antigravity/quant_pipeline/agents/base_agent.py

Python 基底契約・自律ループ＆偽証遮断モジュール。
Research Agent 群が継承する基底クラス。
「物理ファイルと実データの再計算証拠がない報告」および「次期仮説を伴わない単発終了」を
Python の型・アサーションレベルで物理的に弾きます。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator


# ==============================================================================
# 1. ガバナンス定数（Agy Platform 絶対規律）
# ==============================================================================
GOVERNANCE_LOCK = {
    "WIRE": "NO",
    "ENFORCE": 0,
    "LIVE": "OFF",
    "AUTO_APPLY": "OFF",
}

FORBIDDEN_LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


# ==============================================================================
# 2. エビデンス＆反実仮想スキーマ（偽証・未実行報告の物理遮断）
# ==============================================================================
class ExecutionArtifactProof(BaseModel):
    """実際にコマンドを実行し、実データを集計した物理的証拠"""
    command_executed: str = Field(..., min_length=5, description="実行したCLIコマンド")
    stdout_sha256: str = Field(..., min_length=64, max_length=64, description="標準出力のSHA256ハッシュ")
    artifact_path: str = Field(..., description="生成されたParquet/JSONのパス")
    artifact_row_count: int = Field(..., ge=1, description="生成ファイルの実際の行数")

    @field_validator("artifact_path")
    @classmethod
    def check_artifact_exists(cls, v: str) -> str:
        p = Path(v)
        if not p.exists() or p.stat().st_size == 0:
            raise ValueError(f"[FABRICATION_BLOCKED] 成果物ファイルが存在しないか空です: {v}")
        return v


class NextHypothesisItem(BaseModel):
    """1回の結論で停止させないための次期仮説定義"""
    hypothesis_id: str
    target_weakness: str = Field(..., description="今回の検証で露呈した弱点・疑問点")
    proposed_formula_or_filter: str = Field(..., description="次に検証する数式またはDuckDBフィルタ条件")
    expected_impact_bp: float


class AgentResearchContract(BaseModel):
    """Agy Research Agent 共通出力契約（Contract v2: Anti-Fabrication & Continuous Loop）"""
    agent_name: str
    timestamp_jst: str
    governance: Dict[str, Any] = Field(default_factory=lambda: GOVERNANCE_LOCK.copy())

    # 役割制限：直接の売買発注（BUY/SELL）は物理禁止
    role_type: Literal["HYPOTHESIS_GEN", "VETO_PROPOSAL", "COUNTERFACTUAL_AUDIT", "PORTFOLIO_SUPERVISION"]

    # 特徴量リーク検査対象
    features_used: List[str] = Field(..., min_length=1)

    # 統計・経済エビデンス（CSR-521 / CSR-538 準拠）
    oos_sample_size_n: int = Field(..., ge=0)
    spearman_rank_ic: Optional[float] = None
    p_value: float = Field(..., ge=0.0, le=1.0)
    good_skip_bp: float = Field(..., description="回避できた損失 (+bp)")
    bad_skip_bp: float = Field(..., description="失った機会利益 (-bpとして計上前の正値)")
    net_delta_bp: float = Field(..., description="Net Δbp = Good Skip - Bad Skip")
    verdict: Literal["PASS", "FAIL", "NEED_MORE_DATA"]

    # 物理的実行証拠（必須）
    proof: ExecutionArtifactProof

    # 自律継続ループ強制：最低2件の次期仮説がないと出力自体がエラーになる
    next_hypotheses: List[NextHypothesisItem] = Field(..., min_length=2)

    @model_validator(mode="after")
    def enforce_scientific_integrity(self) -> "AgentResearchContract":
        # 1. ガバナンスロック検証
        if self.governance != GOVERNANCE_LOCK:
            raise ValueError(f"[GOVERNANCE_VIOLATION] 安全ロックが改変されています: {self.governance}")

        # 2. 未来情報（Look-ahead Bias）リーク検証
        for feat in self.features_used:
            if any(feat.lower().startswith(prefix) for prefix in FORBIDDEN_LEAK_PREFIXES):
                raise ValueError(f"[LOOKAHEAD_LEAK_DETECTED] 特徴量に未来・事後カラムが含まれています: {feat}")

        # 3. 標本数ゲート（N < 30 での PASS 偽証を遮断）
        if self.oos_sample_size_n < 30 and self.verdict == "PASS":
            raise ValueError(f"[SAMPLE_SIZE_VIOLATION] OOS標本数 N={self.oos_sample_size_n} (<30) でのPASS判定は禁止です。")

        # 4. 経済性（Net Δbp）整合性検証
        expected_net = round(self.good_skip_bp - self.bad_skip_bp, 4)
        if abs(self.net_delta_bp - expected_net) > 0.05:
            raise ValueError(
                f"[MATH_FABRICATION] Net Δbp ({self.net_delta_bp}) が Good({self.good_skip_bp}) - Bad({self.bad_skip_bp}) と一致しません。"
            )
        if self.verdict == "PASS" and (self.net_delta_bp <= 0 or self.p_value >= 0.05):
            raise ValueError(
                f"[FALSE_PASS_BLOCKED] Net Δbp={self.net_delta_bp}, p={self.p_value} の状態でPASS判定は出せません。"
            )

        return self


# ==============================================================================
# 3. 追記専用（Append-Only）監査台帳ロガー＆自律ループランナー
# ==============================================================================
class BaseAgyResearchAgent:
    DEFAULT_ROOT = Path(__file__).resolve().parents[3]
    LEDGER_PATH = Path(
        os.environ.get(
            "AGY_AUDIT_LEDGER_PATH",
            str(DEFAULT_ROOT / "data" / "audit" / "experiment_ledger.jsonl"),
        )
    )

    def __init__(self, agent_name: str):
        self.agent_name = agent_name
        self.LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def compute_stdout_hash(stdout_text: str) -> str:
        return hashlib.sha256(stdout_text.encode("utf-8")).hexdigest()

    def commit_result_to_ledger(self, contract: AgentResearchContract) -> None:
        """PASSもFAILも隠蔽・削除不可の追記専用台帳へ強制記録する"""
        record = contract.model_dump()
        with open(self.LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
