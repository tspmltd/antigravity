#!/usr/bin/env python3
"""
Send Liquidity Absorption Sentinel Research Results to Discord
"""

import os
import sys

BASE_DIR = "/home/azureuser/antigravity"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier

def main():
    notifier = QuantDiscordNotifier()
    report = {
        "title": "False Hold リードタイム解析 & 常駐 OBSERVE 稼働報告",
        "verdict": "OBSERVE_DEPLOYED",
        "total_trades": 209,
        "disasters_saved": "6/6 (100% 全救出)",
        "total_saved_bp": "+162.3 bp Saved",
    }
    ok = notifier.post_sentinel_report(report)
    print(f"Discord Notification Sent: {ok}")

if __name__ == "__main__":
    main()
