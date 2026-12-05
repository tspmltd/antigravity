"""
News Agent Adapter (マクロニュース・外部急変センチネル接続アダプター)
================================================================
Head of Agent 統括インターフェース

【接続対象】
1. sekai_kabuka_realtime_sentinel : 世界30市場 (S&P, 日経, ナスダック, VIX, 為替, 原油, 金)
2. tdnet_sentinel                 : 適時開示速報 (TOB, 業績上方/下方修正, 増資, 債務超過等)
3. edinet_sentinel                : 有価証券報告書・大量保有報告書 (5%ルール)
4. pts_sentinel                   : 夜間PTS急変・PTSストップ高/安

【機能】
- マクロ急変（株価急落、VIX急騰、大型TOB/不祥事開示）を検知し、暗号資産HFT戦略への衝撃波を事前防護
- Head of Agent 統括レポートへ最新マクロ環境ブリーフィングを提供
"""

import os
import json
import time
from typing import Dict, Any, Optional
from datetime import datetime, timezone, timedelta

from antigravity.quant_pipeline.market_shock_sentinel import MarketShockSentinel, MarketShockState

JST = timezone(timedelta(hours=9))
BASE_DIR = "/home/azureuser/antigravity"
SHOCK_FILE = os.path.join(BASE_DIR, "data", "market_shock_state.json")
TDNET_STATE_FILE = os.path.join(BASE_DIR, "data", "tdnet_processed_disclosures.json")


class NewsAgentAdapter:
    def __init__(self):
        self.sentinel = MarketShockSentinel(state_file=SHOCK_FILE)

    def get_macro_shock(self) -> MarketShockState:
        """現在の有効なマクロショック状態を取得"""
        return self.sentinel.get_current_shock()

    def get_governance_brief(self) -> Dict[str, Any]:
        """Head of Agent 向けマクロ環境・ニュース統括要約"""
        shock = self.get_macro_shock()
        now_ts = time.time()

        # 最近の開示データ
        recent_disclosures = []
        if os.path.exists(TDNET_STATE_FILE):
            try:
                with open(TDNET_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        recent_disclosures = data[-3:]
                    elif isinstance(data, dict):
                        recent_disclosures = list(data.values())[-3:]
            except Exception:
                pass

        return {
            "timestamp": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "shock_active": shock.shock_active,
            "shock_level": shock.shock_level,
            "event_name": shock.event_name,
            "recommended_action": shock.recommended_action,
            "time_remaining_sec": max(0, int(shock.expires_at - now_ts)) if shock.shock_active else 0,
            "defense_guideline": (
                "🚨 本番発注即時完全遮断 (HALT_LIVE)" if shock.shock_level == "critical"
                else ("⚠️ 指値サイズ50%半減 & 確信度閾値引き上げ (REDUCE_SIZE_50)" if shock.shock_level == "warning"
                else "🟢 マクロ環境正常 (NORMAL)")
            ),
            "recent_major_events": recent_disclosures,
        }
