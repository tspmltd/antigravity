#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF2B_WOBI5 Dry-Run — tight LIVE-fit gate on the TF2B series (WIRE=NO).

Not MM. Notifications go to the TF2B_WOBI paper webhook + dryrun multicast.
Gate: spread<=2.0bp, wobi>=0.20, ofi>0. Depletion is not a bypass.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier  # noqa: E402
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    TF2BWobi3DryRun,
    _iso,
    _log,
)
from antigravity.quant_pipeline.tf2b_discord import TF2B_DISCORD_WEBHOOK_URL  # noqa: E402

OUT_DIR = AG / "data" / "mm_research" / "tf2b_wobi5_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class TF2BWobi5DryRun(TF2BWobi3DryRun):
    """Single-lane TF2B_WOBI5 paper. Same trailing stack, tight entry."""

    ENTRY_POLICY = "wobi5"
    LANE_NAME = "TF2B_WOBI5"
    STATE_FILE = AG / "data" / "dryrun_tf2b_wobi5_state.json"
    PID_FILE = AG / "data" / "dryrun_tf2b_wobi5.pid"
    LEDGER_FILE = OUT_DIR / "paired_ledger.jsonl"
    AUDIT_FILE = OUT_DIR / "audit_events.jsonl"
    REPORT_MINUTE = 11

    def _tick_pair(self, snap: Any, now: float) -> None:
        m = self._extract_metrics(snap, now)
        depth_bids, depth_asks = self._read_latest_depth()
        common = self._tf2bp_common(snap, m, now)
        self._tick_wobi3_maker(snap, now, m, depth_bids, depth_asks, common)

    def _generate_quant_comment(self, m: Dict[str, Any]) -> str:
        w5 = m["TF2B_WOBI5"]
        ext_holds = self.stats["wobi3_extended_holds"]
        tp2_hits = self.stats["wobi3_extended_tp_hits"]
        trailed = self.stats["wobi3_trailing_exits"]
        return (
            f"直近1h: TF2B_WOBI5 は {w5['stats_1h']['pnl_bp']:+.2f} bp"
            f"（勝率 {w5['stats_1h']['win_rate_pct']:.1f}%、EV {w5['stats_1h']['ev_bp']:+.2f} bp）。"
            f"ゲートは wobi≥0.20 かつ ofi>0（スプレッド≤2.0bp）。fill=BOARD_IMITATION。"
            f"EXTEND_HOLD 累計 {ext_holds} 件（TP2: {tp2_hits} / trail: {trailed}）。"
        )

    def metrics(self) -> Dict[str, Any]:
        w5 = self._lane_block("TF2B_WOBI5", self.wobi3, self.hist_wobi3)
        clusters_tot = self.stats["clusters_wobi3"]
        pass_rate = round(self.stats["clusters_allowed_wobi3"] / clusters_tot, 4) if clusters_tot > 0 else 0.0
        m_dict = {
            "ts_jst": _iso(),
            "model": "TF2B_WOBI5",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "series": "TF2B",
            "fill": "BOARD_IMITATION",
            "board": {
                "posts": self.board_posts,
                "cancels": self.board_cancels,
                "fills": self.board_fills,
                "working": self.quote_side,
                "px": self.quote_px,
            },
            "entry_policy": self.entry_policy,
            "stack": "TF2B_WOBI5 tight LIVE-fit gate + wall-anchor + public_maker_fill",
            "TF2B_WOBI5": w5,
            "trailing_stats": {
                "extended_holds": self.stats["wobi3_extended_holds"],
                "extended_tp_hits": self.stats["wobi3_extended_tp_hits"],
                "trailing_exits": self.stats["wobi3_trailing_exits"],
                "fast_harvests": self.stats["wobi3_fast_harvests"],
                "adverse_cuts": self.stats["wobi3_adverse_cuts"],
                "clusters_total": clusters_tot,
                "cluster_pass_rate": pass_rate,
            },
            "latest_verdict": self._last_wobi3_verdict,
        }
        m_dict["comment"] = self._generate_quant_comment(m_dict)
        return m_dict

    def discord_payload(self, kind: str = "hourly") -> Dict[str, Any]:
        m = self.metrics()
        w5 = m["TF2B_WOBI5"]
        ts_stat = m["trailing_stats"]
        title_map = {
            "start": "🚀 [START] TF2B_WOBI5 (タイトゲート・全指値) DryRun 開始",
            "hourly": f"⏱️ [HOURLY #{int(m['elapsed_hours'])}] TF2B_WOBI5 定期進捗レポート",
            "final": "🏁 [FINAL] TF2B_WOBI5 DryRun 停止レポート",
        }
        title = title_map.get(kind, f"📊 [REPORT] TF2B_WOBI5 {kind}")
        color = 0x2ECC71 if float(w5["pnl_bp"]) >= 0 else 0xE67E22
        fields = [
            {
                "name": "⏱️ 直近 1時間 (TF2B_WOBI5)",
                "value": (
                    f"• **PnL**: **`{w5['stats_1h']['pnl_bp']:+.2f} bp`** ({w5['stats_1h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w5['stats_1h']['win_rate_pct']:.1f}%` "
                    f"({w5['stats_1h']['win_trades']}/{w5['stats_1h']['total_trades']}) | "
                    f"EV: **`{w5['stats_1h']['ev_bp']:+.2f}bp`**"
                ),
                "inline": False,
            },
            {
                "name": "📊 24時間 累積",
                "value": (
                    f"• **PnL**: **`{w5['stats_24h']['pnl_bp']:+.2f} bp`** ({w5['stats_24h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w5['stats_24h']['win_rate_pct']:.1f}%` "
                    f"({w5['stats_24h']['win_trades']}/{w5['stats_24h']['total_trades']}) | "
                    f"EV: **`{w5['stats_24h']['ev_bp']:+.2f}bp`** | MaxDD: `{w5['stats_24h']['max_dd_bp']:.1f}bp`"
                ),
                "inline": False,
            },
            {
                "name": "🎯 ゲート / トレイリング",
                "value": (
                    f"• ゲート: `wobi≥0.20` · `ofi>0` · `spread≤2.0bp` · depletion bypass なし\n"
                    f"• EXTEND_HOLD: `{ts_stat['extended_holds']}` · TP2: `{ts_stat['extended_tp_hits']}` · "
                    f"Trail: `{ts_stat['trailing_exits']}` · Harvest: `{ts_stat['fast_harvests']}` · "
                    f"Cut: `{ts_stat['adverse_cuts']}`\n"
                    f"• 局面通過率: `{ts_stat['cluster_pass_rate']*100:.1f}%` ({ts_stat['clusters_total']} 局面)"
                ),
                "inline": False,
            },
            {
                "name": "💡 定量分析コメント",
                "value": f"> {m['comment']}",
                "inline": False,
            },
        ]
        return {
            "username": "TF2B_WOBI5 Reporter",
            "embeds": [
                {
                    "title": title,
                    "description": (
                        "**TF2B_WOBI5** · TFシリーズ紙レーン · WIRE=NO\n"
                        "LIVE適合タイトゲート（wobi≥0.20 かつ ofi>0）＋ 全指値マイクロストラクチャー。"
                    ),
                    "color": color,
                    "fields": fields,
                    "footer": {"text": f"Antigravity Quants · TF2B_WOBI5 · {m['ts_jst']}"},
                }
            ],
        }

    def send_discord_report(self, kind: str = "hourly") -> None:
        payload = self.discord_payload(kind)
        try:
            req = urllib.request.Request(
                TF2B_DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(f"[DISCORD] TF2B {kind} report sent (HTTP {resp.status})")
        except Exception as exc:
            _log(f"[DISCORD] Warning: Failed to send TF2B report: {exc}")
        try:
            QuantDiscordNotifier().post_dryrun_multicast(payload)
        except Exception as exc:
            _log(f"[DISCORD] Multicast warning: {exc}")

    def run(self) -> int:
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        return super().run()


def main() -> int:
    parser = argparse.ArgumentParser(description="TF2B_WOBI5 DryRun (WIRE=NO · TF series)")
    parser.add_argument("--interval", type=float, default=1.0, help="Tick interval in seconds")
    parser.add_argument("--report-interval", type=float, default=3600.0, help="Discord report interval in seconds")
    parser.add_argument("--source", type=str, default="shared_feeder", help="Market source (shared_feeder/live)")
    args = parser.parse_args()

    runner = TF2BWobi5DryRun(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )

    def _sig_handler(signum, _frame):
        _log(f"Received signal {signum}, exiting gracefully...")
        runner.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
