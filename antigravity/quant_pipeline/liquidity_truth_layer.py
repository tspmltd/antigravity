"""
Liquidity Truth Layer (Rebound Survivor Shield v1)
==================================================
「含み損だから切る」ではなく「流動性が死んだから切る」へのパラダイムシフト。
全エージェントの前段で「板は生きているか？」を判定する共通コンポーネント。

Tier 1: Rebound Survivor Shield / Fake Breakout Veto Bypass
Tier 2: Liquidity Truth Detector (板の生死判定)
Tier 3: Fusion Engine 統合基盤
"""

from typing import Dict, Any, Optional
from dataclasses import dataclass


@dataclass
class LiquidityTruthVerdict:
    survivor_core: bool
    cluster_type: str  # "A1_FLASH_DIP", "A2_HEAVY_CUSHION", "A3_BLEED_SURVIVOR", "DEAD_LIQUIDITY", "EVAPORATED", "NORMAL"
    should_block_exit: bool
    should_bypass_veto: bool
    is_evaporated: bool
    is_dead_liquidity: bool
    metrics: Dict[str, Any]


class LiquidityTruthLayer:
    """
    Evaluates orderbook microstructure absorption capacity per tick.
    Universal component shared across Sentinel (Exit), 4AGENT (Entry Veto), and Fusion Engine.
    """

    def __init__(
        self,
        cushion_core_min: float = 21.0,
        adverse_taker_max: float = 0.20,
        penetration_max: float = 3.0,
        sma30_min: float = -0.08,
        heavy_cushion_min: float = 25.0,
        heavy_pen_max: float = 1.0,
        evaporated_cushion_max: float = 1.0,
    ):
        self.cushion_core_min = cushion_core_min
        self.adverse_taker_max = adverse_taker_max
        self.penetration_max = penetration_max
        self.sma30_min = sma30_min
        self.heavy_cushion_min = heavy_cushion_min
        self.heavy_pen_max = heavy_pen_max
        self.evaporated_cushion_max = evaporated_cushion_max

    def evaluate(
        self,
        cushion_btc: float,
        adverse_taker_btc: float,
        penetration: float,
        sma30: float,
        bleed_duration_sec: float = 0.0,
        mae_bp: float = 0.0,
        bid_depth_1: float = 1.0,
    ) -> LiquidityTruthVerdict:
        """
        Stage 1: 生存判定 (survivor_core)
        Stage 2: クラスタ別判定 (A1 Flash Dip, A2 Heavy Cushion, A3 Bleed Survivor)
        Fail-safe: Evaporated Book & Dead Liquidity
        """
        # 1. 極限蒸発判定 (Trade #58 fix: 0.01 BTC)
        is_evaporated = (cushion_btc <= self.evaporated_cushion_max) or (bid_depth_1 < 0.05) or (penetration >= 10.0)

        # 2. Stage 1: 生存コア判定 (survivor_core)
        # Trade #3, #24, #34, #68, #82, #162, #190 の共通物理条件
        survivor_core = (
            (cushion_btc >= self.cushion_core_min)
            and (adverse_taker_btc < self.adverse_taker_max)
            and (penetration < self.penetration_max)
            and (sma30 > self.sma30_min)
            and not is_evaporated
        )

        # 3. Stage 2: クラスタ別判定
        cluster_type = "NORMAL"
        if is_evaporated:
            cluster_type = "EVAPORATED"
        elif not survivor_core:
            cluster_type = "DEAD_LIQUIDITY"
        else:
            # A1: Flash Dip Rebound (急落 ➔ 3〜5秒で反発)
            if mae_bp <= -20.0 and bleed_duration_sec <= 5.0:
                cluster_type = "A1_FLASH_DIP"
            # A2: Heavy Cushion Shield (クッション巨大 ➔ 売り枯渇)
            elif (
                cushion_btc >= self.heavy_cushion_min
                and adverse_taker_btc < self.adverse_taker_max
                and penetration < self.heavy_pen_max
            ):
                cluster_type = "A2_HEAVY_CUSHION"
            # A3: Bleed Survivor (押され続けるが死なない ➔ 10〜30秒耐性)
            elif 10.0 <= bleed_duration_sec <= 30.0:
                cluster_type = "A3_BLEED_SURVIVOR"
            else:
                cluster_type = "SURVIVOR_HEALTHY"

        # 4. Action Directives
        # Exit側: 流動性が生きている (survivor_core) なら含み損でもブロック (HOLD)
        # Entry側: Fake Breakout Veto が出ても survivor_core ならバイパスして発注承認
        should_block_exit = survivor_core and not is_evaporated
        should_bypass_veto = survivor_core and not is_evaporated

        metrics = {
            "cushion_btc": round(cushion_btc, 2),
            "adverse_taker_btc": round(adverse_taker_btc, 4),
            "penetration": round(penetration, 2),
            "sma30": round(sma30, 4),
            "bleed_duration_sec": round(bleed_duration_sec, 1),
            "mae_bp": round(mae_bp, 2),
            "cluster_type": cluster_type,
        }

        return LiquidityTruthVerdict(
            survivor_core=survivor_core,
            cluster_type=cluster_type,
            should_block_exit=should_block_exit,
            should_bypass_veto=should_bypass_veto,
            is_evaporated=is_evaporated,
            is_dead_liquidity=not survivor_core,
            metrics=metrics,
        )
