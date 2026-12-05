"""
Fake Breakout Veto 2.0 (FBV v2) Research Module
===============================================
課題:
FBV v1 は「cancel単独 (cancel_rate >= 0.55 & taker < 0.15)」で判定していたため、
板の更新速度が速い時間帯 (cancel_spike_no_taker 38-40%) において、
健全な流動性補充 (Refill) や順方向の注文流 (OFI > 0) を Fake Breakout と誤判定し、
93回中85回もエントリを誤って遮断 (VETO) していた (Δ = -8.61bp の機会損失)。

FBV v2 改善設計:
cancel 単独ではなく、4大ミクロ特徴量を統合した多次元判定へ進化:
  FBV v2 = cancel_spike AND ofi_adverse AND cvd_adverse AND refill_weak

【判定ロジック】
1. cancel_spike : cancel_rate >= 0.50 (キャンセル急増)
2. ofi_adverse  : Order Flow Imbalance が逆行 (ofi < -0.05)
3. cvd_adverse  : Cumulative Volume Delta が逆行売り優勢 (cvd < 0.0)
4. refill_weak  : 板の補充が不在・脆弱 (refill_rate < 0.20)

※ cancel が高くても refill >= 0.25 かつ ofi > 0 であれば、
   単なるメイカーの活発な指値置換・流動性供給とみなし「VETO を解除 (BYPASS)」する。
"""

import time
from typing import Dict, Any, Tuple, Optional
from collections import deque


class FakeBreakoutVetoV2:
    def __init__(self, window_sec: float = 30.0):
        self.window_sec = window_sec
        self._tick_history: deque = deque(maxlen=300)
        self.stats = {
            "ticks_processed": 0,
            "v1_hits": 0,
            "v2_hits": 0,
            "v1_vetoes": 0,
            "v2_vetoes": 0,
            "false_veto_rescued": 0,  # v1なら見送りだがv2で救出されたトレード数
        }

    def on_tick(self, snap, now: Optional[float] = None) -> Dict[str, Any]:
        t = now or time.time()
        self.stats["ticks_processed"] += 1

        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        refill = float(getattr(snap, "refill_rate", 0.0) or 0.0)
        agg = float(getattr(snap, "taker_aggressiveness", 0.0) or 0.0)
        imbalance = float(getattr(snap, "imbalance", 0.0) or 0.0)
        micro_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)

        # 出来高デルタ (CVD proxy)
        taker_buy = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        taker_sell = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        cvd_delta = taker_buy - taker_sell

        # 過去データから OFI (Order Flow Imbalance) を推定
        prev_bid_d = self._tick_history[-1]["bid_d"] if self._tick_history else 0.0
        prev_ask_d = self._tick_history[-1]["ask_d"] if self._tick_history else 0.0
        bid_d = float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0)
        ask_d = float(getattr(snap, "total_ask_depth", 0.0) or snap.ask_depth_1 or 0.0)

        delta_bid = bid_d - prev_bid_d
        delta_ask = ask_d - prev_ask_d
        ofi = (delta_bid - delta_ask) / (bid_d + ask_d + 1e-6)

        self._tick_history.append({
            "t": t, "cancel": cancel, "refill": refill,
            "bid_d": bid_d, "ask_d": ask_d, "cvd": cvd_delta, "ofi": ofi
        })

        # --- FBV v1 (旧: cancel 単独) ---
        is_fake_bo_v1 = bool(cancel >= 0.55 and agg < 0.15)
        if is_fake_bo_v1:
            self.stats["v1_hits"] += 1

        # --- FBV v2 (新: cancel + OFI + CVD + refill) ---
        cancel_spike = (cancel >= 0.50)
        ofi_adverse = (ofi < -0.05)
        cvd_adverse = (cvd_delta < 0.0)
        refill_weak = (refill < 0.20)

        # 4条件が揃って初めて「真の Fake Breakout」と判定
        is_fake_bo_v2 = bool(cancel_spike and ofi_adverse and cvd_adverse and refill_weak)
        if is_fake_bo_v2:
            self.stats["v2_hits"] += 1

        # v1がVETO判定したが、v2では流動性補充・OFI健全のため救出
        rescued = bool(is_fake_bo_v1 and not is_fake_bo_v2)
        if rescued:
            self.stats["false_veto_rescued"] += 1

        return {
            "timestamp": t,
            "cancel_rate": round(cancel, 3),
            "refill_rate": round(refill, 3),
            "ofi": round(ofi, 4),
            "cvd_delta": round(cvd_delta, 4),
            "is_fake_bo_v1": is_fake_bo_v1,
            "is_fake_bo_v2": is_fake_bo_v2,
            "veto_v1": is_fake_bo_v1,
            "veto_v2": is_fake_bo_v2,
            "rescued_by_v2": rescued,
            "reason": (
                "TRUE_FAKE_BO" if is_fake_bo_v2
                else ("HEALTHY_REFILL_CHURN" if (cancel_spike and not refill_weak)
                else ("OFI_POSITIVE_PASS" if (cancel_spike and not ofi_adverse)
                else "NORMAL"))
            )
        }
