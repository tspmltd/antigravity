"""
antigravity/quant_pipeline/agents/strategy_improvement_agent.py
Strategy Improvement & Root Cause Attribution Agent (戦略改善・因果分析エンジン)

[主要仕様]
1. Read-only研究エージェント (パラメータ自動変更・LIVE配線は完全禁止)
2. portfolio_supervisor.py の監査結果から INVESTIGATE および QUARANTINE を抽出
3. 責務の分離:
   - INVESTIGATE: 原因分解 + CF検証 + 単一変更の SHADOW_CANDIDATE 提案可
   - QUARANTINE : 原因分解 + CF検証 + 診断結果のみ (自動復帰・PROMOTE提案は禁止)
4. DuckDBによる多変量損益分解:
   Realized PnL = Gross Spread - Adverse - Inventory/Holding - Exit Friction
5. エグジット改善の反事実 (Counterfactual) 評価 (@10s, @20s, @30s) の自動算出
6. Agent Operating Contract v1 準拠の構造化JSONを出力
"""

import os
import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field

import duckdb
from antigravity.quant_pipeline.agents.base_agent import (
    BaseResearchAgent,
    AgentReportPayload,
    EvidenceModel,
    CounterfactualAuditModel
)

logger = logging.getLogger(__name__)


# =====================================================================
# ガバナンス・アサーションガード (物理防御)
# =====================================================================
AUTO_APPLY: bool = False
WIRE: bool = False
ENFORCE: bool = False

assert AUTO_APPLY is False, "CRITICAL: AUTO_APPLY must be permanently False."
assert WIRE is False, "CRITICAL: WIRE must be permanently False."
assert ENFORCE is False, "CRITICAL: ENFORCE must be permanently False."


class CounterfactualItem(BaseModel):
    name: str = Field(..., description="反事実シナリオ名 (例: exit_30s, exit_10s)")
    actual_bp: float = Field(..., description="実測PnL (bp)")
    cf_bp: float = Field(..., description="反事実適用時PnL (bp)")
    delta_bp: float = Field(..., description="改善差分 (cf_bp - actual_bp)")
    sample_n: int = Field(..., description="対象トレード数 N")


class DiagnosisResult(BaseModel):
    primary_cause: str = Field(
        ..., description="INVENTORY_EXPOSURE | EXIT_FRICTION | ADVERSE_SELECTION | UNKNOWN")
    gross_spread_bp: float
    adverse_loss_bp: float
    inventory_holding_loss_bp: float
    exit_friction_bp: float
    evidence: List[str] = Field(default_factory=list)


class ImprovementProposal(BaseModel):
    type: str = Field(...,
                      description="SHADOW_CANDIDATE | DIAGNOSIS_ONLY | NONE")
    change_scope: str = Field(...,
                              description="EXIT_ONLY | ENTRY_FILTER_ONLY | NONE")
    auto_apply: bool = False
    wire: bool = False
    enforce: bool = False


class StrategyImprovementReport(BaseModel):
    strategy_id: str
    supervisor_status: str = Field(..., description="INVESTIGATE | QUARANTINE")
    diagnosis: DiagnosisResult
    counterfactuals: List[CounterfactualItem]
    proposal: ImprovementProposal
    recommended_action: str = Field(default="KEEP_FROZEN")


class StrategyImprovementAgent(BaseResearchAgent):
    """
    劣後・隔離戦略の根本原因（Root Cause）を完全恒等式で直交分解し、
    エグジット等の局所的改善案（SHADOW）を提示する研究エージェント。
    """

    def __init__(
        self,
        parquet_base_dir: str = "data/parquet",
        supervisor_audit_path: str = "data/audit/strategy_supervision_latest.json"
    ):
        super().__init__(
            agent_name="StrategyImprovementAgent",
            hypothesis_id="CSR-542-IMPROVEMENT"
        )
        self.parquet_base_dir = parquet_base_dir
        self.supervisor_audit_path = supervisor_audit_path

    def run_batch_research(
        self,
        duckdb_conn: Optional[duckdb.DuckDBPyConnection] = None,
        window_hours: int = 24
    ) -> AgentReportPayload:
        """
        Supervisorの監査結果を読み込み、対象戦略のPnL要因分解とCFシミュレーションを実行。
        """
        # 1. 監査結果のロードと対象戦略の抽出
        target_strategies = self._load_target_strategies()
        if not target_strategies:
            return self._build_empty_report("対象戦略なし (INVESTIGATE / QUARANTINE 該当なし)")

        conn = duckdb_conn or duckdb.connect(database=":memory:")
        exec_path = os.path.join(
            self.parquet_base_dir, "execution_log", "*", "*.parquet")

        improvement_reports: List[StrategyImprovementReport] = []

        for strat in target_strategies:
            strat_id = strat["strategy_id"]
            status = strat["status"]

            # 2. 因果分解クエリ (Gross, Adverse, Inventory, Exit)
# If the strategy is a VETO rule, we use CF PnL directly.
            is_veto = strat_id.startswith("VETOED_")

            if is_veto:
                # Query fusion_log and micro to analyze the veto rule
                decomp_query = f"""
                WITH decision_ledger AS (
                    SELECT
                        timestamp AS decision_ts,
                        CASE 
                            WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                            WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                            ELSE 'HOLD'
                        END AS decision_action,
                        CASE 
                            WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                            WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                            ELSE 'NOT_EXECUTED'
                        END AS execution_state
                    FROM read_parquet('{self.parquet_base_dir}/fusion_log/*/*.parquet')
                    WHERE timestamp >= extract('epoch' from NOW() - INTERVAL '{window_hours} hours') * 1000
                ),
                micro AS (
                    SELECT timestamp AS micro_ts, mid_price 
                    FROM read_parquet('{self.parquet_base_dir}/orderbook_micro/*/*.parquet')
                    WHERE date >= CURRENT_DATE - INTERVAL 2 DAY
                ),
                veto_entry AS (
                    SELECT 
                        d.*,
                        m.mid_price AS entry_price,
                        d.decision_ts + 30000 AS target_ts_30s
                    FROM decision_ledger d
                    ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
                    WHERE d.decision_action IN ('BUY', 'SELL') 
                      AND d.execution_state = '{strat_id}'
                ),
                veto_cf AS (
                    SELECT 
                        e.*,
                        CASE 
                            WHEN e.decision_action = 'BUY' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                            WHEN e.decision_action = 'SELL' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                        END AS saved_pnl_bp
                    FROM veto_entry e
                    ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
                )
                SELECT 
                    COUNT(*) AS n,
                    AVG(saved_pnl_bp) AS actual_avg_pnl,
                    SUM(saved_pnl_bp) AS actual_total_pnl,
                    0.0 AS avg_gross,
                    0.0 AS avg_adverse,
                    AVG(saved_pnl_bp) AS avg_inv_loss,
                    0.0 AS avg_exit_friction
                FROM veto_cf
                WHERE saved_pnl_bp IS NOT NULL
                """

                cf_query = f"""
                WITH decision_ledger AS (
                    SELECT
                        timestamp AS decision_ts,
                        CASE 
                            WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                            WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                            ELSE 'HOLD'
                        END AS decision_action,
                        CASE 
                            WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                            WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                            ELSE 'NOT_EXECUTED'
                        END AS execution_state
                    FROM read_parquet('{self.parquet_base_dir}/fusion_log/*/*.parquet')
                    WHERE timestamp >= extract('epoch' from NOW() - INTERVAL '{window_hours} hours') * 1000
                ),
                micro AS (
                    SELECT timestamp AS micro_ts, mid_price 
                    FROM read_parquet('{self.parquet_base_dir}/orderbook_micro/*/*.parquet')
                    WHERE date >= CURRENT_DATE - INTERVAL 2 DAY
                ),
                veto_entry AS (
                    SELECT 
                        d.*,
                        m.mid_price AS entry_price,
                        d.decision_ts + 10000 AS target_ts_10s,
                        d.decision_ts + 20000 AS target_ts_20s,
                        d.decision_ts + 30000 AS target_ts_30s
                    FROM decision_ledger d
                    ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
                    WHERE d.decision_action IN ('BUY', 'SELL') 
                      AND d.execution_state = '{strat_id}'
                ),
                veto_cf AS (
                    SELECT 
                        e.*,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m10.mid_price) / e.entry_price * 10000 ELSE (m10.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_10s,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m20.mid_price) / e.entry_price * 10000 ELSE (m20.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_20s,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m30.mid_price) / e.entry_price * 10000 ELSE (m30.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_30s
                    FROM veto_entry e
                    ASOF LEFT JOIN micro m10 ON m10.micro_ts >= e.target_ts_10s
                    ASOF LEFT JOIN micro m20 ON m20.micro_ts >= e.target_ts_20s
                    ASOF LEFT JOIN micro m30 ON m30.micro_ts >= e.target_ts_30s
                )
                SELECT 
                    COUNT(*) AS n,
                    AVG(cf_30s) AS actual_avg,
                    AVG(cf_10s) AS cf_10s_avg,
                    AVG(cf_20s) AS cf_20s_avg,
                    AVG(cf_30s) AS cf_30s_avg
                FROM veto_cf
                WHERE cf_30s IS NOT NULL
                """
            else:
                import glob
                if not glob.glob(exec_path):
                    logger.warning(f"No execution_log files found for {strat_id}")
                    continue
                decomp_query = f"""
                SELECT 
                    COUNT(*) AS n,
                    AVG(realized_pnl_bp) AS actual_avg_pnl,
                    SUM(realized_pnl_bp) AS actual_total_pnl,
                    AVG(COALESCE(gross_spread_bp, 1.5)) AS avg_gross,
                    AVG(COALESCE(ae_1s_bp, -1.0)) AS avg_adverse,
                    AVG(CASE WHEN hold_time_s >= 30 THEN realized_pnl_bp ELSE 0 END) AS avg_inv_loss,
                    AVG(CASE WHEN actual_exit_reason = 'HARD_STOP' THEN -5.0 ELSE 0 END) AS avg_exit_friction
                FROM '{exec_path}'
                WHERE strategy_id = '{strat_id}'
                  AND entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
                """

                cf_query = f"""
                SELECT 
                    COUNT(*) AS n,
                    AVG(realized_pnl_bp) AS actual_avg,
                    AVG(COALESCE(cf_pnl_10s_bp, realized_pnl_bp)) AS cf_10s_avg,
                    AVG(COALESCE(cf_pnl_20s_bp, realized_pnl_bp)) AS cf_20s_avg,
                    AVG(COALESCE(cf_pnl_30s_bp, realized_pnl_bp)) AS cf_30s_avg
                FROM '{exec_path}'
                WHERE strategy_id = '{strat_id}'
                  AND entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
                """

            # 3. 反事実 (Counterfactual) クエリ: @10s, @20s, @30s の仮想アンワインド差分
            cf_query = f"""
            SELECT 
                COUNT(*) AS n,
                AVG(realized_pnl_bp) AS actual_avg,
                AVG(COALESCE(cf_pnl_10s_bp, realized_pnl_bp)) AS cf_10s_avg,
                AVG(COALESCE(cf_pnl_20s_bp, realized_pnl_bp)) AS cf_20s_avg,
                AVG(COALESCE(cf_pnl_30s_bp, realized_pnl_bp)) AS cf_30s_avg
            FROM '{exec_path}'
            WHERE strategy_id = '{strat_id}'
              AND entry_ts >= NOW() - INTERVAL '{window_hours} hours'
              AND realized_pnl_bp IS NOT NULL
            """

            try:
                df_decomp = conn.execute(decomp_query).df()
                df_cf = conn.execute(cf_query).df()
            except Exception as e:
                logger.warning(f"Attribution failed for {strat_id}: {e}")
                continue

            if df_decomp.empty or df_decomp["n"].values[0] == 0:
                continue

            n_trades = int(df_decomp["n"].values[0])
            actual_total = float(df_decomp["actual_total_pnl"].values[0])
            actual_avg = float(df_decomp["actual_avg_pnl"].values[0])
            gross = float(df_decomp["avg_gross"].values[0])
            adverse = float(df_decomp["avg_adverse"].values[0])
            inv_loss = float(df_decomp["avg_inv_loss"].values[0])
            exit_fric = float(df_decomp["avg_exit_friction"].values[0])

            # 主因（Primary Cause）の特定
            if abs(inv_loss) > abs(adverse) and abs(inv_loss) > abs(exit_fric):
                primary = "INVENTORY_EXPOSURE"
            elif abs(exit_fric) > abs(adverse):
                primary = "EXIT_FRICTION"
            else:
                primary = "ADVERSE_SELECTION"

            diagnosis = DiagnosisResult(
                primary_cause=primary,
                gross_spread_bp=round(gross, 2),
                adverse_loss_bp=round(adverse, 2),
                inventory_holding_loss_bp=round(inv_loss, 2),
                exit_friction_bp=round(exit_fric, 2),
                evidence=[
                    f"24h累積損益: {actual_total:.1f}bp (N={n_trades})",
                    f"要因比較: 在庫滞留損={inv_loss:.2f}bp, エグジット摩擦={exit_fric:.2f}bp, 逆選択={adverse:.2f}bp"
                ]
            )

            # CFリストの作成
            cf_list: List[CounterfactualItem] = []
            if not df_cf.empty and df_cf["n"].values[0] > 0:
                for h_sec, col in [(10, "cf_10s_avg"), (20, "cf_20s_avg"), (30, "cf_30s_avg")]:
                    cf_val = float(df_cf[col].values[0])
                    delta = (cf_val - actual_avg) * n_trades
                    cf_list.append(CounterfactualItem(
                        name=f"exit_{h_sec}s",
                        actual_bp=round(actual_total, 2),
                        cf_bp=round(cf_val * n_trades, 2),
                        delta_bp=round(delta, 2),
                        sample_n=n_trades
                    ))

            # 4. 役割分離に基づく提案の生成
            # QUARANTINE: 診断のみ (自動復帰・SHADOW提案は禁止)
            if status == "QUARANTINE":
                proposal = ImprovementProposal(
                    type="DIAGNOSIS_ONLY",
                    change_scope="NONE",
                    auto_apply=False,
                    wire=False,
                    enforce=False
                )
            # INVESTIGATE: 改善効果が正であれば SHADOW_CANDIDATE 提案可
            else:
                best_cf = max(
                    cf_list, key=lambda x: x.delta_bp) if cf_list else None
                if best_cf and best_cf.delta_bp > 0:
                    proposal = ImprovementProposal(
                        type="SHADOW_CANDIDATE",
                        change_scope="EXIT_ONLY",
                        auto_apply=False,
                        wire=False,
                        enforce=False
                    )
                else:
                    proposal = ImprovementProposal(
                        type="NONE",
                        change_scope="NONE",
                        auto_apply=False,
                        wire=False,
                        enforce=False
                    )

            improvement_reports.append(StrategyImprovementReport(
                strategy_id=strat_id,
                supervisor_status=status,
                diagnosis=diagnosis,
                counterfactuals=cf_list,
                proposal=proposal,
                recommended_action="KEEP_FROZEN"
            ))

        # 診断結果のファイル永続化
        self._export_improvement_reports(improvement_reports)

        # 全体レポートのまとめ
        summary = (
            f"精査対象{len(improvement_reports)}件の要因分析完了: "
            f"SHADOW提案={sum(1 for r in improvement_reports if r.proposal.type == 'SHADOW_CANDIDATE')}, "
            f"隔離診断のみ={sum(1 for r in improvement_reports if r.proposal.type == 'DIAGNOSIS_ONLY')}。"
        )

        evidence = EvidenceModel(
            sample_size_n=len(improvement_reports),
            metric_name="analyzed_target_count",
            metric_value=float(len(improvement_reports)),
            p_value=None,
            in_sample=False
        )

        raw_payload = {
            "agent_name": self.agent_name,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "role_category": "HAZARD_AUDIT",
            "hypothesis_id": self.hypothesis_id,
            "finding_summary": summary,
            "evidence": evidence.model_dump(),
            "counterfactual": None,
            "recommended_action": "KEEP_FROZEN",
            "governance_flags": {
                "wire": "NO",
                "enforce": 0,
                "live": "OFF",
                "auto_apply": False
            }
        }

        return self.validate_and_parse_output(json.dumps(raw_payload))

    def _load_target_strategies(self) -> List[Dict[str, str]]:
        """Supervisorの最新監査ログから INVESTIGATE と QUARANTINE を抽出"""
        if not os.path.exists(self.supervisor_audit_path):
            return []
        try:
            with open(self.supervisor_audit_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return [
                {"strategy_id": item["strategy_id"], "status": item["status"]}
                for item in data
                if item.get("status") in {"INVESTIGATE", "QUARANTINE"}
            ]
        except Exception as e:
            logger.error(f"Failed to read supervisor audit file: {e}")
            return []

    def _export_improvement_reports(self, reports: List[StrategyImprovementReport]):
        """人間の研究者 (Council / Librarian) 向けに診断・提案結果を保存"""
        os.makedirs("data/audit", exist_ok=True)
        out_file = "data/audit/strategy_improvement_proposals.json"
        data = [r.model_dump() for r in reports]
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _build_empty_report(self, reason: str) -> AgentReportPayload:
        return AgentReportPayload(
            agent_name=self.agent_name,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            role_category="HAZARD_AUDIT",
            hypothesis_id=self.hypothesis_id,
            finding_summary=reason,
            evidence=EvidenceModel(
                sample_size_n=0,
                metric_name="none",
                metric_value=0.0,
                p_value=None,
                in_sample=False
            ),
            counterfactual=None,
            recommended_action="KEEP_FROZEN",
            governance_flags={
                "wire": "NO",
                "enforce": 0,
                "live": "OFF",
                "auto_apply": False
            }
        )
