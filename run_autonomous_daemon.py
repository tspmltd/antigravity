import os
import sys
import json
import time
import asyncio
import argparse
from datetime import datetime
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from pipeline.orchestrator import AutonomousPipeline
from pipeline.experiment_schema import format_evolution_line
from antigravity.risk_guard.notifier import DiscordNotifier
from antigravity.risk_guard.git_sync import GitAutoSync

CYCLE_STATE_PATH = Path("logs/discovery_cycle_state.json")


def _load_cycle() -> int:
    try:
        if CYCLE_STATE_PATH.exists():
            data = json.loads(CYCLE_STATE_PATH.read_text(encoding="utf-8"))
            return int(data.get("cycle", 0))
    except Exception:
        pass
    return 0


def _save_cycle(cycle: int) -> None:
    try:
        CYCLE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CYCLE_STATE_PATH.write_text(
            json.dumps({"cycle": cycle, "updated": datetime.now().isoformat()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass



CANDIDATE_THEMES = [
    "Market Making (Inventory Skew & Micro Spread)",
    "Micro Trend Following (Order Flow Delta & Low Reverse Flow)",
    "Spread Capture MM (Cost-Aware Dynamic Spread)",
    "Grid Market Making (Bollinger Bandwidth Range)",
    "Trend Following (EMA Cross + 100SMA Filter)",
    "Volatility Breakout (Donchian Channel Turtle)",
    "Mean Reversion (RSI + Bollinger Oversold/Overbought)",
    "Momentum Spike (MACD + Volume Acceleration)",
]


async def discovery_loop(
    symbol: str = "FX_BTC_JPY",
    timeframe: str = "1m",
    interval_sec: float = 3600.0,
    config_path: str = "configs/pipeline_config.yaml"
):
    """
    バックグラウンドで定期的に自律探索パイプラインを回し、
    合格した新戦略を自動で生成・配置する常駐自律探索デーモン。
    """
    notifier = DiscordNotifier()
    # bitFlyer Lightning FX は取引手数料無料 (commission=0.0)、実勢スプレッド摩擦 (slippage_rate=0.0003 ≒ 3bp ≒ 約3,500円幅) を厳格に適用
    pipeline = AutonomousPipeline(config_path=config_path, commission_rate=0.0, slippage_rate=0.0003)
    git_sync = GitAutoSync(notifier=notifier)

    print("\n" + "=" * 70)
    print("      GapcorePJ 常駐型自律戦略探索デーモン (Autonomous Discovery Daemon)      ")
    print("=" * 70)
    print(f"探索市場    : {symbol} (bitFlyer Lightning FX)")
    print(f"基準時間足  : {timeframe}")
    print(f"探索間隔    : {interval_sec / 3600:.1f} 時間ごと")
    print(f"候補テーマ数: {len(CANDIDATE_THEMES)} 種類")
    print("-" * 70)

    notifier.send_message(
        f"🤖 **【常駐自律探索デーモン 起動】**\n"
        f"探索市場: `{symbol}` ({timeframe})\n"
        f"探索間隔: **{interval_sec / 3600:.1f} 時間ごと**\n"
        f"AIが定期的に最新相場で新戦略を自動開発・検証し、合格した戦略をポートフォリオへ自動追加します。",
        target="system"
    )

    # CSR-540: persist cycle across restarts (125–129 continuity)
    cycle = _load_cycle()
    if cycle < 129:
        # Last known completed cycle from pre-CSR540 daemon was 129
        cycle = 129
    theme_idx = 0

    while True:
        cycle += 1
        _save_cycle(cycle)
        print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🔄 [Cycle {cycle}] 新規戦略の自律探索サイクルを開始します...")

        # 探索するテーマをローテーション選択 (毎回2〜3テーマを探索)
        selected_themes = [
            CANDIDATE_THEMES[(theme_idx + i) % len(CANDIDATE_THEMES)]
            for i in range(3)
        ]
        theme_idx = (theme_idx + 3) % len(CANDIDATE_THEMES)

        print(f"[DiscoveryDaemon] 今回探索するテーマ:")
        for t in selected_themes:
            print(f"  • {t}")

        try:
            results = await pipeline.run_parallel_pipeline(
                themes=selected_themes,
                source="bitflyer",
                symbol=symbol,
                timeframe=timeframe,
                force_refresh=True,
                cycle=cycle,
            )

            approved = [r for r in results if r.get("final_status") == "APPROVED"]
            rejected = [r for r in results if r.get("final_status") != "APPROVED"]

            # CSR-540: Evolution uses experiment schema (Unknown / WR0 / +0円 禁止)
            summary_lines = []
            for r in results:
                exp = r.get("experiment")
                if isinstance(exp, dict) and exp.get("strategy_name"):
                    summary_lines.append(format_evolution_line(exp))
                else:
                    # Fallback should still never emit "Unknown"
                    name = r.get("strategy_name") or r.get("name") or r.get("strategy_id") or "UNNAMED"
                    status = r.get("final_status", "UNKNOWN")
                    metrics = r.get("metrics", {}) if isinstance(r.get("metrics"), dict) else {}
                    sr = float(metrics.get("sharpe_ratio", 0.0) or 0.0)
                    wr = float(metrics.get("win_rate_pct", metrics.get("win_rate", 0.0)) or 0.0)
                    if wr <= 1.0 and "win_rate_pct" not in metrics and "win_rate" in metrics:
                        wr *= 100.0
                    pnl = float(metrics.get("total_pnl_jpy", metrics.get("total_pnl", 0.0)) or 0.0)
                    badge = "✅ 合格 (採用)" if status == "APPROVED" else "🛡️ 不合格 (安全ブロック)"
                    summary_lines.append(
                        f"• **{name}**: {badge} | SR: `{sr:.2f}` | 勝率: `{wr:.1f}%` | 損益: `{pnl:+,.0f}円`"
                    )
            summary_text = "\n".join(summary_lines) if summary_lines else "検証対象なし"

            notifier.send_evolution_cycle_report(
                cycle=cycle,
                symbol=symbol,
                timeframe=timeframe,
                tested_themes=selected_themes,
                approved_count=len(approved),
                rejected_count=len(rejected),
                summary_text=summary_text,
                target="system",
            )

            if approved:
                print(f"\n[DiscoveryDaemon] 🏆 【新戦略発見！】{len(approved)} 件の戦略がガバナンスを突破しました！")
                print(f"                 稼働中のポートフォリオランナーへ自動追加されます。")
                # 未コミットの合格戦略を直ちにGitHubへ自動プッシュ
                try:
                    strat_names = ", ".join([r.get("name", "NewStrategy") for r in approved])
                    git_sync.sync_approved_strategies(strategy_name=strat_names)
                except Exception as ex:
                    print(f"[DiscoveryDaemon] GitAutoSync 例外 (スキップ): {ex}", flush=True)

                # 分析・重み更新サーバー (#approved-strategies) へ新戦略提案を送信
                try:
                    from antigravity.quant_pipeline.strategy_evolver import StrategyEvolver
                    StrategyEvolver().propose_latest_strategy()
                except Exception as ex_evo:
                    print(f"[DiscoveryDaemon] StrategyEvolver 通知例外: {ex_evo}", flush=True)
            else:
                print(f"\n[DiscoveryDaemon] 今回のサイクルでは新規承認戦略はありませんでした (安全ブロック)。")

        except Exception as e:
            print(f"[DiscoveryDaemon] ⚠️ 探索サイクル中にエラー発生: {e}")

        print(f"\n[DiscoveryDaemon] 💤 次回の探索サイクルまで {interval_sec / 3600:.1f} 時間待機します...")
        await asyncio.sleep(interval_sec)


def main():
    parser = argparse.ArgumentParser(description="常駐型 自律戦略探索デーモン")
    parser.add_argument("--symbol", default="FX_BTC_JPY", help="探索銘柄 (デフォルト: FX_BTC_JPY)")
    parser.add_argument("--timeframe", default="1m", help="時間足 (デフォルト: 1m - 高頻度・高サンプル)")
    parser.add_argument("--interval", type=float, default=3600.0, help="探索間隔秒 (デフォルト: 3600秒 = 1時間)")
    parser.add_argument("--config", default="configs/pipeline_config.yaml", help="設定ファイル")

    args = parser.parse_args()

    asyncio.run(discovery_loop(
        symbol=args.symbol,
        timeframe=args.timeframe,
        interval_sec=args.interval,
        config_path=args.config
    ))


if __name__ == "__main__":
    main()
