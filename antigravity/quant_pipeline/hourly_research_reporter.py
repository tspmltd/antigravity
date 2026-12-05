import os
import sys
import time
import json
import logging
import signal
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List

from antigravity.quant_pipeline.supervisors.portfolio_supervisor import PortfolioSupervisor
from antigravity.quant_pipeline.agents.strategy_improvement_agent import StrategyImprovementAgent
from antigravity.quant_pipeline.council.research_review_board import ResearchReviewBoard
from antigravity.risk_guard.notifier import DiscordNotifier

logger = logging.getLogger("hourly_research_reporter")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

class HourlyResearchReporter:
    def __init__(self):
        self.notifier = DiscordNotifier()
        self.last_sent_hour = -1

    def run_research_cycle(self):
        logger.info("[ResearchReporter] 毎時研究サイクルを開始します...")
        try:
            supervisor = PortfolioSupervisor(parquet_base_dir="data/parquet")
            sup_report = supervisor.run_batch_research(window_hours=24)
            
            improver = StrategyImprovementAgent(
                parquet_base_dir="data/parquet",
                supervisor_audit_path="data/audit/strategy_supervision_latest.json"
            )
            imp_report = improver.run_batch_research(window_hours=24)
            
            board = ResearchReviewBoard(audit_dir="data/audit")
            summary = board.evaluate_agent_reports([imp_report])
            
            self._send_discord_report(sup_report, imp_report, summary)
            logger.info("[ResearchReporter] 毎時研究サイクル完了、Discordへ送信しました。")
        except Exception as e:
            logger.error(f"[ResearchReporter] 研究サイクル実行エラー: {e}")
            
    def _send_discord_report(self, sup_report, imp_report, summary):
        # Discord Embed 作成
        now_str = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S JST")
        
        fields = []
        
        # 1. Portfolio Supervisor 報告
        fields.append({
            "name": "📊 Portfolio Supervisor (戦略監査)", 
            "value": f"**サマリー**: {sup_report.finding_summary}\n*※各戦略を PROMOTE〜QUARANTINE 等に客観分類しました*",
            "inline": False
        })
        
        # 2. Strategy Improvement Agent 報告
        fields.append({
            "name": "🔬 Strategy Improvement Agent (要因分解)", 
            "value": f"**サマリー**: {imp_report.finding_summary}\n*※問題戦略に対する反事実(CF)検証と要因分解を実施しました*",
            "inline": False
        })
        
        # 3. Research Review Board 報告
        board_decisions = ""
        for d in summary.decisions:
            verdict_icon = "✅" if d.board_verdict == "SHADOW_APPROVED" else ("❌" if d.board_verdict == "REJECT" else "⏳")
            board_decisions += f"{verdict_icon} **{d.agent_name}**: `{d.board_verdict}`\n  └ 理由: {d.reason}\n"
            
        if not board_decisions:
            board_decisions = "⏳ 審査対象エビデンスなし (十分なデータ蓄積待ち)"
            
        fields.append({
            "name": "⚖️ Research Review Board (研究審査会 結論)", 
            "value": board_decisions,
            "inline": False
        })
        
        # 送信
        self.notifier.send_embed(
            title=f"🔬 [毎時報告] 自律研究組織 定期監査レポート",
            description=f"**実行時刻**: `{now_str}`\nData Lake (Parquet) 上の直近24hデータを対象に、戦略の要因分解と反事実審査を行いました。",
            fields=fields,
            color=0x2E86C1, # Blue
            target="report"
        )

    def run_forever(self):
        logger.info("=" * 60)
        logger.info("  🚀 毎時研究レポーター (Research Reporter) 稼働開始")
        logger.info("=" * 60)
        
        # 起動時に1回実行
        self.run_research_cycle()
        self.last_sent_hour = datetime.now(timezone(timedelta(hours=9))).hour
        
        while True:
            try:
                now = datetime.now(timezone(timedelta(hours=9)))
                if now.minute == 0 and now.hour != self.last_sent_hour:
                    self.run_research_cycle()
                    self.last_sent_hour = now.hour
            except Exception as e:
                logger.error(f"[ResearchReporter] メインループエラー: {e}")
                
            time.sleep(30)

if __name__ == "__main__":
    reporter = HourlyResearchReporter()
    reporter.run_forever()
