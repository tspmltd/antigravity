import os
import json
import duckdb
import shutil
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from datetime import datetime, timedelta, timezone
from pathlib import Path

from antigravity.quant_pipeline.supervisors.portfolio_supervisor import PortfolioSupervisor
from antigravity.quant_pipeline.agents.strategy_improvement_agent import StrategyImprovementAgent
from antigravity.quant_pipeline.council.research_review_board import ResearchReviewBoard

def setup_synthetic_parquet(base_dir: str):
    """Synthetic Execution Parquet を生成する"""
    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    part_dir = os.path.join(base_dir, "execution_log", f"date={date_str}")
    os.makedirs(part_dir, exist_ok=True)
    
    # DataFrame 作成
    records = []
    
    # Case B: Insufficient data (PEG_v3: N=29) - 負のPnLなのでQUARANTINE or INVESTIGATE
    for _ in range(29):
        records.append({
            "strategy_id": "PEG_v3",
            "entry_ts": now - timedelta(hours=1),
            "realized_pnl_bp": -6.0,
            "gross_spread_bp": 1.0,
            "ae_1s_bp": -1.0,
            "hold_time_s": 40.0,
            "actual_exit_reason": "HARD_STOP",
            "cf_pnl_10s_bp": -6.0,
            "cf_pnl_20s_bp": -6.0,
            "cf_pnl_30s_bp": -6.0
        })
        
    # Case C: Sufficient data (UMM_STRAT: N=100) - 負のPnLで改善CFあり
    for _ in range(100):
        records.append({
            "strategy_id": "UMM_STRAT",
            "entry_ts": now - timedelta(hours=1),
            "realized_pnl_bp": -1.0,
            "gross_spread_bp": 1.5,
            "ae_1s_bp": -0.5,
            "hold_time_s": 45.0, # 30秒以上なのでInv_lossが大きくなる
            "actual_exit_reason": "TIMEOUT",
            "cf_pnl_10s_bp": -0.5,
            "cf_pnl_20s_bp": -0.8,
            "cf_pnl_30s_bp": 0.5  # exit_30s が改善する設定
        })

    df = pd.DataFrame(records)
    table = pa.Table.from_pandas(df)
    pq.write_table(table, os.path.join(part_dir, "test_part.parquet"))

def run_synthetic_positive_path_test():
    print("=== P2-E2E-01: Synthetic Execution Parquet Positive Path ===")
    
    test_base = "data/tmp_test_parquet"
    test_audit = "data/tmp_audit"
    if os.path.exists(test_base):
        shutil.rmtree(test_base)
    if os.path.exists(test_audit):
        shutil.rmtree(test_audit)
        
    os.makedirs(test_audit, exist_ok=True)
    
    # 1. データのセットアップ
    setup_synthetic_parquet(test_base)
    print("[1] Synthetic Parquet Created")
    
    # 2. Supervisor 実行 (実Parquetを読み込む)
    supervisor = PortfolioSupervisor(parquet_base_dir=test_base)
    # パスオーバーライド (本来は引数かクラス変数)
    # PortfolioSupervisorのaudit保存先をハック
    supervisor._export_supervisor_audit = lambda evals: json.dump([e.model_dump() for e in evals], open(os.path.join(test_audit, "strategy_supervision_latest.json"), "w"))
    
    report = supervisor.run_batch_research(window_hours=24)
    print(f"Supervisor Report: {report.finding_summary}")
    
    # JSON確認
    with open(os.path.join(test_audit, "strategy_supervision_latest.json"), "r") as f:
        evals = json.load(f)
        for e in evals:
            print(f" - Supervisor Classified: {e['strategy_id']} -> {e['status']} (N={e['total_trades']})")
    
    # 3. Strategy Improvement Agent 実行
    print("[2] Strategy Improvement Agent 実行")
    improver = StrategyImprovementAgent(
        parquet_base_dir=test_base,
        supervisor_audit_path=os.path.join(test_audit, "strategy_supervision_latest.json")
    )
    # audit出力先をハック
    improver._export_improvement_reports = lambda reps: json.dump([r.model_dump() for r in reps], open(os.path.join(test_audit, "strategy_improvement_proposals.json"), "w"))
    
    imp_report = improver.run_batch_research(window_hours=24)
    print(f"Improvement Report: {imp_report.finding_summary}")
    
    # 生成されたEvidence確認
    with open(os.path.join(test_audit, "strategy_improvement_proposals.json"), "r") as f:
        proposals = json.load(f)
        for p in proposals:
            print(f" - Improvement Proposal for {p['strategy_id']}: {p['diagnosis']['primary_cause']}, Action: {p['proposal']['type']}")

    # 4. Research Review Board 実行
    print("[3] Research Review Board 実行")
    board = ResearchReviewBoard(audit_dir=test_audit)
    
    # Improvement Agentが出力したReportPayloadをそのまま渡す (Mockではなく本物)
    # ただし、StrategyImprovementAgent は Payloadを1つしか返さないので、モックの代わりに生成されたJSONから Payload を復元するか、
    # 簡易的に Imp_report 自体を渡す
    summary = board.evaluate_agent_reports([imp_report])
    for d in summary.decisions:
        print(f" - Board Decision for {d.agent_name}: {d.board_verdict} ({d.reason})")
        
    print("=== テスト完了 ===")
    
if __name__ == "__main__":
    run_synthetic_positive_path_test()
