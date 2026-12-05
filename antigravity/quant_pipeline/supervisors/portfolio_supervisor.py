"""
antigravity/quant_pipeline/supervisors/portfolio_supervisor.py
Portfolio Governance Supervisor (戦略客観分類・監査エンジン)

[主要仕様]
1. 執行権限・パラメータ自動変更の完全排除 (診断・評価専任)
2. 過去24hの全約定台帳 (execution_log) をDuckDBでバッチ集計
3. PROMOTE / KEEP / INVESTIGATE / QUARANTINE / INSUFFICIENT_DATA の5段階客観分類
4. Agent Operating Contract v1 準拠の構造化JSON (AgentReportPayload) 出力
"""

import glob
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


class StrategyEvaluation(BaseModel):
    """個別戦略の24時間客観監査レコード"""
    strategy_id: str
    status: str = Field(
        ..., description="PROMOTE | KEEP | INVESTIGATE | QUARANTINE | INSUFFICIENT_DATA")
    total_trades: int
    win_rate: float
    pnl_24h_bp: float
    max_loss_single_bp: float
    audit_reason: str


class PortfolioSupervisor(BaseResearchAgent):
    """
    ポートフォリオ全体の健全性を監視し、全戦略を5段階で客観診断する評価エージェント。
    """

    def __init__(self, parquet_base_dir: str = "data/parquet"):
        super().__init__(
            agent_name="PortfolioSupervisor",
            hypothesis_id="CSR-540-SUPERVISOR"
        )
        self.parquet_base_dir = parquet_base_dir

    def run_batch_research(
        self,
        duckdb_conn: Optional[duckdb.DuckDBPyConnection] = None,
        window_hours: int = 24
    ) -> AgentReportPayload:
        """
        過去24時間の全戦略の損益・取引数・勝率を集計し、5段階ステータス分類を確定する。
        """
        conn = duckdb_conn or duckdb.connect(database=":memory:")
        exec_path = os.path.join(
            self.parquet_base_dir, "execution_log", "*", "*.parquet")

        exec_files = glob.glob(exec_path)

        if exec_files:
            exec_sql = f"""
            execution_stats AS (
                SELECT
                    strategy_id,
                    realized_pnl_bp
                FROM read_parquet('{exec_path}')
                WHERE entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
            ),"""
            union_sql = "SELECT strategy_id, realized_pnl_bp FROM execution_stats UNION ALL SELECT strategy_id, realized_pnl_bp FROM veto_cf WHERE realized_pnl_bp IS NOT NULL"
        else:
            exec_sql = ""
            union_sql = "SELECT strategy_id, realized_pnl_bp FROM veto_cf WHERE realized_pnl_bp IS NOT NULL"

        query = f"""
        WITH decision_ledger AS (
            SELECT
                timestamp AS decision_ts,
                date,
                CASE
                    WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                    WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                    ELSE 'HOLD'
                END AS decision_action,
                CASE
                    WHEN action IN ('BUY', 'SELL') THEN 'EXECUTED'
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
              AND d.execution_state LIKE 'VETOED_%'
        ),
        veto_cf AS (
            SELECT
                e.execution_state AS strategy_id,
                CASE
                    WHEN e.decision_action = 'BUY' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                    WHEN e.decision_action = 'SELL' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                END AS realized_pnl_bp
            FROM veto_entry e
            ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
        ),
        {exec_sql}
        combined AS (
            {union_sql}
        )
        SELECT
            strategy_id,
            COUNT(*) AS total_trades,
            AVG(CASE WHEN realized_pnl_bp > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
            SUM(realized_pnl_bp) AS pnl_24h_bp,
            MIN(realized_pnl_bp) AS max_loss_single_bp
        FROM combined
        GROUP BY strategy_id
        """

        try:
            df = conn.execute(query).df()
        except Exception as e:
            logger.warning(f"DuckDB portfolio aggregation failed: {e}")
            return self._build_fallback_report()

        if df.empty:
            return self._build_fallback_report()

        evaluations: List[StrategyEvaluation] = []
        counts = {
            "PROMOTE": 0,
            "KEEP": 0,
            "INVESTIGATE": 0,
            "QUARANTINE": 0,
            "INSUFFICIENT_DATA": 0
        }

        for _, row in df.iterrows():
            strat_id = str(row["strategy_id"])
            n_trades = int(row["total_trades"])
            win_rate = float(row["win_rate"])
            pnl_bp = float(row["pnl_24h_bp"])
            max_loss = float(row["max_loss_single_bp"])

            # ---------------------------------------------------------
            # 5段階 客観ガバナンスルール
            # ---------------------------------------------------------
            # 1. 標本不足判定
            if n_trades < 10:
                status = "INSUFFICIENT_DATA"
                reason = f"標本数不足 (N={n_trades} < 10)"

            # 2. 重度テール被弾・即時隔離 (QUARANTINE)
            elif pnl_bp < -100.0 or max_loss < -30.0:
                status = "QUARANTINE"
                reason = f"壊滅的ドローダウン/テール被弾 (PnL:{pnl_bp:.1f}bp, 単発最大損失:{max_loss:.1f}bp)"

            # 3. 構造的劣後・要精査 (INVESTIGATE)
            elif pnl_bp < -30.0 or (n_trades >= 20 and win_rate < 0.35):
                status = "INVESTIGATE"
                reason = f"構造的損失または低勝率 (PnL:{pnl_bp:.1f}bp, 勝率:{win_rate*100:.1f}%)"

            # 4. 安定優位・ロット拡大候補 (PROMOTE)
            elif pnl_bp > 40.0 and win_rate >= 0.55 and n_trades >= 30:
                status = "PROMOTE"
                reason = f"安定超過利潤 (PnL:+{pnl_bp:.1f}bp, 勝率:{win_rate*100:.1f}%, N={n_trades})"

            # 5. 基準内維持 (KEEP)
            else:
                status = "KEEP"
                reason = "ベースライン許容圏内 (観測継続)"

            counts[status] += 1
            evaluations.append(
                StrategyEvaluation(
                    strategy_id=strat_id,
                    status=status,
                    total_trades=n_trades,
                    win_rate=round(win_rate, 3),
                    pnl_24h_bp=round(pnl_bp, 2),
                    max_loss_single_bp=round(max_loss, 2),
                    audit_reason=reason
                )
            )

        total_tracked = len(evaluations)
        summary = (
            f"全{total_tracked}戦略診断完了: "
            f"PROMOTE={counts['PROMOTE']}, KEEP={counts['KEEP']}, "
            f"INVESTIGATE={counts['INVESTIGATE']}, QUARANTINE={counts['QUARANTINE']}, "
            f"INSUFFICIENT_DATA={counts['INSUFFICIENT_DATA']}。"
        )

        evidence = EvidenceModel(
            sample_size_n=total_tracked,
            metric_name="investigate_and_quarantine_count",
            metric_value=float(counts["INVESTIGATE"] + counts["QUARANTINE"]),
            p_value=None,
            in_sample=False
        )

        # 監査証跡の永続化
        self._export_supervisor_audit(evaluations)

        raw_payload = {
            "agent_name": self.agent_name,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "role_category": "PORTFOLIO_SUPERVISOR",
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

    def _export_supervisor_audit(self, evaluations: List[StrategyEvaluation]):
        os.makedirs("data/audit", exist_ok=True)
        audit_file = "data/audit/strategy_supervision_latest.json"
        data = [e.model_dump() for e in evaluations]
        with open(audit_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _build_fallback_report(self) -> AgentReportPayload:
        return AgentReportPayload(
            agent_name=self.agent_name,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            role_category="PORTFOLIO_SUPERVISOR",
            hypothesis_id=self.hypothesis_id,
            finding_summary="ログ不足またはParquet未配置のため評価保留。安全境界(FROZEN)を維持。",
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
