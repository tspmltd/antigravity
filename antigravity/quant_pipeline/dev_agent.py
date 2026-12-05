# -*- coding: utf-8 -*-
"""
CSR-595c: DEV Agent (Direction Engine - Fact Only Architecture)
==============================================================
Role:
    客観的市場物理量（11次元ベクトル: Fact Only）から、
    未来の客観的市場結果 Ground Truth（予想リターンbp & UP/DOWN/NEUTRAL）を推論する方向性エンジン。

Rule:
    - 4Agentの判断結果 (BUY, SELL, VETO, Warning, FakeBO判定) は「100%完全排除」。
    - 事実 (Fact) のみを入力とし、未来の市場結果 Ground Truth を推論。
    - SEVA（純期待値 EV）と直交結合し、「DEV YES ∧ SEVA YES」の2重ゲート意思決定を実行。
"""

import os
import time
import json
from dataclasses import dataclass, asdict
from typing import Dict, Any, Optional, Tuple
from pathlib import Path

try:
    import lightgbm as lgb
    import numpy as np
    HAS_ML = True
except ImportError:
    HAS_ML = False
    np = None


# 【事実のみ (Fact Only 11特徴量)】
FEATURE_COLS = [
    "feat_spread_bp",            # スプレッド物理値
    "feat_depth_ratio",          # 買板総量 / 売板総量比
    "feat_imbalance",            # 最良板インバランス
    "feat_micro_dev",            # MicroPrice - MidPrice 乖離円
    "feat_trend_strength",       # 価格変動強度 (物理ボラティリティ)
    "feat_cancel_rate",          # キャンセル速度
    "feat_refill_rate",          # 板補充速度
    "feat_taker_aggressiveness", # 約定フロー成行比率
    "feat_tip_thin_bid",         # 最良Bid薄さ
    "feat_tip_thin_ask",         # 最良Ask薄さ
    "feat_pressure",             # 物理的板圧力
]


@dataclass
class DevVerdict:
    timestamp: float
    direction: str               # "UP", "DOWN", "NEUTRAL"
    predicted_return_bp: float   # 予想未来リターン (bp)
    confidence: float            # 0.0 ~ 1.0 (信頼度)
    p_up: float                  # UP確率
    p_down: float                # DOWN確率
    p_neutral: float             # NEUTRAL確率
    inference_time_ms: float
    features_snapshot: Optional[Dict[str, float]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DevAgent:
    """DEV Agent: Directional Prediction Engine using Fact-Only Ground Truth Models"""

    def __init__(
        self,
        reg_model_path: Optional[str] = None,
        cls_model_path: Optional[str] = None,
        min_return_bp_threshold: float = 1.0,
    ):
        base_dir = Path("/home/azureuser/antigravity/data/mm_research/dev_agent/models")
        self.reg_model_path = Path(reg_model_path) if reg_model_path else base_dir / "dev_agent_regressor.txt"
        self.cls_model_path = Path(cls_model_path) if cls_model_path else base_dir / "dev_agent_multiclass.txt"
        self.min_return_bp_threshold = float(min_return_bp_threshold)

        self.reg_booster: Optional[lgb.Booster] = None
        self.cls_booster: Optional[lgb.Booster] = None
        self.is_ready = False

        self.load_models()

    def load_models(self) -> bool:
        if not HAS_ML:
            return False
        loaded = True
        if self.reg_model_path.exists():
            try:
                self.reg_booster = lgb.Booster(model_file=str(self.reg_model_path))
            except Exception as e:
                print(f"[DevAgent] Warning: Regressor load failed: {e}")
                loaded = False
        if self.cls_model_path.exists():
            try:
                self.cls_booster = lgb.Booster(model_file=str(self.cls_model_path))
            except Exception as e:
                print(f"[DevAgent] Warning: Classifier load failed: {e}")

        self.is_ready = (self.reg_booster is not None or self.cls_booster is not None)
        return self.is_ready

    def predict(self, raw_features: Dict[str, Any]) -> DevVerdict:
        """11次元の客観的物理量から未来方向（UP / DOWN / NEUTRAL）と予想リターンを推論"""
        t0 = time.perf_counter()
        now = time.time()

        if not self.is_ready:
            return DevVerdict(
                timestamp=now,
                direction="NEUTRAL",
                predicted_return_bp=0.0,
                confidence=1.0,
                p_up=0.0,
                p_down=0.0,
                p_neutral=1.0,
                inference_time_ms=0.0,
            )

        # ベクトル構築 (Fact Only)
        vec = []
        feat_snap = {}
        for col in FEATURE_COLS:
            val = float(raw_features.get(col, 0.0))
            vec.append(val)
            feat_snap[col] = round(val, 4)

        X = np.array([vec], dtype=np.float32)

        # 1. 予想リターン (Regressor)
        pred_ret_bp = 0.0
        if self.reg_booster is not None:
            pred_ret_bp = float(self.reg_booster.predict(X)[0])

        # 2. クラス確率 (Classifier)
        p_neutral = 1.0
        p_up = 0.0
        p_down = 0.0
        conf = 0.0
        if self.cls_booster is not None:
            probs = self.cls_booster.predict(X)[0]
            p_neutral = float(probs[0])
            p_up = float(probs[1])
            p_down = float(probs[2])
            conf = float(np.max(probs))

        # 方向判定 (回帰リターンと確率の両面評価)
        if pred_ret_bp >= self.min_return_bp_threshold:
            direction = "UP"
        elif pred_ret_bp <= -self.min_return_bp_threshold:
            direction = "DOWN"
        else:
            direction = "NEUTRAL"

        inference_ms = (time.perf_counter() - t0) * 1000.0

        return DevVerdict(
            timestamp=now,
            direction=direction,
            predicted_return_bp=round(pred_ret_bp, 3),
            confidence=round(conf, 4),
            p_up=round(p_up, 4),
            p_down=round(p_down, 4),
            p_neutral=round(p_neutral, 4),
            inference_time_ms=round(inference_ms, 3),
            features_snapshot=feat_snap,
        )


def combine_dev_and_seva(
    dev_verdict: DevVerdict,
    seva_ranking: Any,  # SEVARankingVerdict
) -> Dict[str, Any]:
    """
    DEV Agent（方向）× SEVA（期待値）の直交結合意思決定
    
    「DEVがYESと言い、SEVAもYESと言ったとき」のみ執行。
    """
    ev_map = {s.strategy_name: s for s in seva_ranking.ranked_strategies}
    tf2bp = ev_map.get("TF2BP")
    sc_mm = ev_map.get("SpreadCaptureMM")

    decision = {
        "timestamp": dev_verdict.timestamp,
        "dev_direction": dev_verdict.direction,
        "dev_predicted_return_bp": dev_verdict.predicted_return_bp,
        "dev_confidence": dev_verdict.confidence,
        "action": "PASS",
        "target_strategy": None,
        "side": None,
        "expected_ev_bp": 0.0,
        "reason": "Default PASS"
    }

    # Case 1: トレンド UP 執行判定 (DEV YES ∧ SEVA YES)
    if dev_verdict.direction == "UP":
        if tf2bp and tf2bp.entry_allowed and tf2bp.ev_bp > 0:
            decision.update({
                "action": "EXECUTE",
                "target_strategy": "TF2BP",
                "side": "BUY",
                "expected_ev_bp": tf2bp.ev_bp,
                "reason": f"DEV UP (+{dev_verdict.predicted_return_bp:.2f}bp) ∧ SEVA TF2BP EV={tf2bp.ev_bp:+.2f}bp > 0"
            })
        else:
            ev_val = tf2bp.ev_bp if tf2bp else -999.0
            decision.update({
                "action": "PASS",
                "target_strategy": "TF2BP",
                "reason": f"DEV UP but SEVA TF2BP EV={ev_val:+.2f}bp <= 0 (Churn Blocked)"
            })

    # Case 2: トレンド DOWN 執行判定 (DEV YES ∧ SEVA YES)
    elif dev_verdict.direction == "DOWN":
        if tf2bp and tf2bp.entry_allowed and tf2bp.ev_bp > 0:
            decision.update({
                "action": "EXECUTE",
                "target_strategy": "TF2BP",
                "side": "SELL",
                "expected_ev_bp": tf2bp.ev_bp,
                "reason": f"DEV DOWN ({dev_verdict.predicted_return_bp:.2f}bp) ∧ SEVA TF2BP EV={tf2bp.ev_bp:+.2f}bp > 0"
            })
        else:
            ev_val = tf2bp.ev_bp if tf2bp else -999.0
            decision.update({
                "action": "PASS",
                "target_strategy": "TF2BP",
                "reason": f"DEV DOWN but SEVA TF2BP EV={ev_val:+.2f}bp <= 0 (Churn Blocked)"
            })

    # Case 3: 方向感なし (NEUTRAL) -> SpreadCaptureMM 執行判定
    else:
        if sc_mm and sc_mm.entry_allowed and sc_mm.ev_bp > 0:
            decision.update({
                "action": "EXECUTE",
                "target_strategy": "SpreadCaptureMM",
                "side": "TWO_WAY",
                "expected_ev_bp": sc_mm.ev_bp,
                "reason": f"DEV NEUTRAL ∧ SEVA SpreadCaptureMM EV={sc_mm.ev_bp:+.2f}bp > 0"
            })
        else:
            ev_val = sc_mm.ev_bp if sc_mm else -999.0
            decision.update({
                "action": "PASS",
                "target_strategy": "SpreadCaptureMM",
                "reason": f"DEV NEUTRAL and SpreadCaptureMM EV={ev_val:+.2f}bp <= 0 (Safe Idle)"
            })

    return decision
