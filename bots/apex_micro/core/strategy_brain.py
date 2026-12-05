"""Strategy brain: Phase3 MM + Phase5 MakerTP + Phase7 ProfitLock.

LIVE entry remains gated by rules.entry_enabled (false until black-ink PASS).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _cmp(op: str, left: float, right: float) -> bool:
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    if op == "==":
        return abs(left - right) < 1e-12
    raise ValueError(f"unsupported op: {op}")


@dataclass
class BrainDecision:
    action: str
    # QUOTE | HOLD_FLAT | VETO_BLOCK | EXIT_SKEW | HARD_EXIT | NOOP | PULL
    # | TAKER_ENTER | MAKER_TP | SL_EXIT | TIMEOUT_EXIT
    # | PROFIT_LOCK_EXIT | STAGNANT_CUT | HOLD_POS
    reason: str
    side: Optional[str] = None
    quote_bid: bool = False
    quote_ask: bool = False
    size_btc: float = 0.0
    exit_px_hint: Optional[float] = None
    meta: Optional[Dict[str, Any]] = None


class StrategyBrain:
    def __init__(self, rules_path: Path, force_entry_eval: bool = False):
        self.rules_path = Path(rules_path)
        self.force_entry_eval = bool(force_entry_eval)
        self.rules: Dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        self.rules = json.loads(self.rules_path.read_text(encoding="utf-8"))

    def apply_tune(self, overrides: Dict[str, Any]) -> None:
        if "spread_min_bp" in overrides:
            self.rules["spread_min_bp"] = float(overrides["spread_min_bp"])
        tox = self.rules.setdefault("toxicity_veto", {})
        if "bid_decay_veto" in overrides:
            for r in tox.get("bid_side_any") or []:
                if r.get("feature") == "bid_depth_decay_1s":
                    r["value"] = float(overrides["bid_decay_veto"])
            for r in tox.get("ask_side_any") or []:
                if r.get("feature") == "ask_depth_decay_1s":
                    r["value"] = float(overrides["bid_decay_veto"])
        if "wobi_vel_veto" in overrides:
            for r in tox.get("bid_side_any") or []:
                if r.get("feature") == "wobi_velocity_1s" and r.get("op") == "<=":
                    r["value"] = float(overrides["wobi_vel_veto"])
            for r in tox.get("ask_side_any") or []:
                if r.get("feature") == "wobi_velocity_1s" and r.get("op") == ">=":
                    r["value"] = abs(float(overrides["wobi_vel_veto"]))
        inv = self.rules.setdefault("inventory", {})
        if "skew_after_ms" in overrides:
            inv["skew_after_ms"] = int(overrides["skew_after_ms"])
        if "hard_stop_bp" in overrides:
            inv["hard_stop_bp"] = float(overrides["hard_stop_bp"])
            self.rules.setdefault("hard_exit", {})["hard_stop_bp"] = float(overrides["hard_stop_bp"])
        ex = self.rules.setdefault("exit", {})
        for k in ("arm_bp", "trail_bp", "stagnant_ms", "stagnant_pnl_bp", "max_hold_ms", "sl_bp"):
            if k in overrides:
                ex[k] = overrides[k]

    def _any(self, feats: Dict[str, float], rules: List[Dict[str, Any]]) -> bool:
        for r in rules or []:
            v = float(feats.get(r["feature"], 0.0))
            if _cmp(r["op"], v, float(r["value"])):
                return True
        return False

    def side_toxic(self, feats: Dict[str, float], side: str) -> Tuple[bool, str]:
        tox = self.rules.get("toxicity_veto") or {}
        if not tox.get("enabled", True):
            return False, ""
        side_u = side.upper()
        key = "bid_side_any" if side_u == "BUY" else "ask_side_any"
        rules = tox.get(key) or []
        if self._any(feats, rules):
            return True, f"toxic_{side_u}"
        return False, ""

    def _strategy_kind(self) -> str:
        strat = str(self.rules.get("strategy") or "")
        ex_style = str((self.rules.get("exit") or {}).get("style", ""))
        ent_style = str((self.rules.get("execution") or {}).get("entry", ""))
        if (
            "MakerOffset" in strat
            or "TrailTP15" in strat
            or ex_style == "TRAIL_TP15"
            or ent_style == "MAKER_OFFSET"
        ):
            return "phase8"
        if "ProfitLock" in strat or "CSR521" in strat or ex_style == "PROFIT_LOCK":
            return "phase7"
        if "MomentumOnset" in strat or "AsymMakerTP" in strat:
            return "phase5"
        return "phase3"

    def decide(
        self,
        feats: Dict[str, float],
        in_position: bool,
        unrealized_bp: float = 0.0,
        hold_ms: int = 0,
        bid: float = 0.0,
        ask: float = 0.0,
        mid: float = 0.0,
        inventory_side: str = "",
        entry_px: float = 0.0,
        mfe_bp: float = 0.0,
        lock_armed: bool = False,
        enter_working: bool = False,
        enter_age_ms: int = 0,
    ) -> BrainDecision:
        kind = self._strategy_kind()
        if kind == "phase8":
            return self._decide_phase8(
                feats,
                in_position,
                unrealized_bp=unrealized_bp,
                hold_ms=hold_ms,
                bid=bid,
                ask=ask,
                mid=mid,
                inventory_side=inventory_side,
                entry_px=entry_px,
                mfe_bp=mfe_bp,
                trail_armed=lock_armed,
                enter_working=enter_working,
                enter_age_ms=enter_age_ms,
            )
        if kind == "phase7":
            return self._decide_phase7(
                feats,
                in_position,
                unrealized_bp=unrealized_bp,
                hold_ms=hold_ms,
                bid=bid,
                ask=ask,
                inventory_side=inventory_side,
                mfe_bp=mfe_bp,
                lock_armed=lock_armed,
            )
        if kind == "phase5":
            return self._decide_phase5(
                feats,
                in_position,
                unrealized_bp=unrealized_bp,
                hold_ms=hold_ms,
                bid=bid,
                ask=ask,
                mid=mid,
                inventory_side=inventory_side,
                entry_px=entry_px,
            )
        return self._decide_phase3_mm(
            feats,
            in_position,
            unrealized_bp=unrealized_bp,
            hold_ms=hold_ms,
            bid=bid,
            ask=ask,
            mid=mid,
            inventory_side=inventory_side,
        )

    def _decide_phase8(
        self,
        feats: Dict[str, float],
        in_position: bool,
        *,
        unrealized_bp: float,
        hold_ms: int,
        bid: float,
        ask: float,
        mid: float,
        inventory_side: str,
        entry_px: float,
        mfe_bp: float,
        trail_armed: bool,
        enter_working: bool,
        enter_age_ms: int,
    ) -> BrainDecision:
        """Maker Offset entry (3s pull) + Trail/TP15 exit. No AgingGuard."""
        from bots.apex_micro.core.execution_fsm import ExecutionFSM

        entry_on = bool(self.rules.get("entry_enabled", False))
        if self.force_entry_eval:
            entry_on = True

        ent = self.rules.get("entry") or {}
        ex = self.rules.get("exit") or {}
        exe = self.rules.get("execution") or {}
        size = float(ent.get("size_btc", self.rules.get("size_btc", 0.001)))
        offset = float(exe.get("maker_offset_ratio", ent.get("maker_offset_ratio", 0.97)))
        maker_timeout_ms = int(exe.get("maker_timeout_ms", 3000))
        arm_bp = float(ex.get("trail_arm_bp", 4.0))
        drop_bp = float(ex.get("trail_drop_bp", 1.5))
        tp_bp = float(ex.get("tp_bp", 15.0))
        sl_bp = float(ex.get("sl_bp", -4.5))
        max_hold_ms = int(ex.get("max_hold_ms", 300_000))
        side_u = (inventory_side or "").upper()

        # Stale entry pull — mandatory 3.0s
        if enter_working and not in_position:
            if enter_age_ms >= maker_timeout_ms:
                return BrainDecision(
                    action="PULL",
                    reason="stale_maker_3s",
                    meta={"enter_age_ms": enter_age_ms, "maker_timeout_ms": maker_timeout_ms},
                )
            return BrainDecision(action="HOLD_FLAT", reason="await_maker_fill")

        if in_position:
            mfe = max(float(mfe_bp), float(unrealized_bp))
            armed = bool(trail_armed) or (mfe >= arm_bp)
            exit_hint = bid if side_u == "BUY" else ask

            if unrealized_bp <= sl_bp:
                return BrainDecision(
                    action="SL_EXIT",
                    reason=f"hard_sl_bp={sl_bp}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={"kind": "SL", "unrealized_bp": unrealized_bp, "mfe_bp": mfe},
                )
            # Maker TP +15bp
            ep = float(entry_px) if entry_px > 0 else 0.0
            if side_u == "BUY" and ep > 0:
                tp_px = ep * (1.0 + tp_bp / 10000.0)
                if mid >= tp_px or unrealized_bp >= tp_bp:
                    return BrainDecision(
                        action="MAKER_TP",
                        reason=f"tp_bp={tp_bp}",
                        side="SELL",
                        size_btc=size,
                        exit_px_hint=max(float(ask), tp_px) if ask > 0 else tp_px,
                        meta={"kind": "TP", "tp_bp": tp_bp, "mfe_bp": mfe},
                    )
            elif side_u == "SELL" and ep > 0:
                tp_px = ep * (1.0 - tp_bp / 10000.0)
                if mid <= tp_px or unrealized_bp >= tp_bp:
                    return BrainDecision(
                        action="MAKER_TP",
                        reason=f"tp_bp={tp_bp}",
                        side="BUY",
                        size_btc=size,
                        exit_px_hint=min(float(bid), tp_px) if bid > 0 else tp_px,
                        meta={"kind": "TP", "tp_bp": tp_bp, "mfe_bp": mfe},
                    )
            if armed and unrealized_bp <= (mfe - drop_bp):
                return BrainDecision(
                    action="TRAIL_EXIT",
                    reason=f"trail mfe={mfe:.2f} drop={drop_bp}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={"kind": "TRAIL", "mfe_bp": mfe, "trail_drop_bp": drop_bp, "trail_armed": True},
                )
            if hold_ms >= max_hold_ms:
                return BrainDecision(
                    action="TIMEOUT_EXIT",
                    reason=f"max_hold_ms={max_hold_ms}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={"kind": "TIMEOUT", "hold_ms": hold_ms},
                )
            return BrainDecision(
                action="HOLD_POS",
                reason="trail_tp15_manage",
                side=side_u,
                size_btc=size,
                meta={"mfe_bp": mfe, "trail_armed": armed, "hold_ms": hold_ms, "unrealized_bp": unrealized_bp},
            )

        if not entry_on:
            return BrainDecision(
                action="HOLD_FLAT",
                reason=str(self.rules.get("entry_enabled_reason") or "entry_disabled"),
            )

        spread_max = float(ent.get("spread_max_bp", 3.0))
        wobi_abs_min = float(ent.get("wobi_abs_min", 0.35))
        h8 = ent.get("h8") or {}

        spread = float(feats.get("spread_bp", 0.0))
        if spread > spread_max or spread <= 0:
            return BrainDecision(action="HOLD_FLAT", reason=f"spread_guard={spread}")
        if float(feats.get("fake_cancel_only", 0.0)) > 0.5:
            return BrainDecision(action="HOLD_FLAT", reason="cancel_spike_no_taker")

        wobi = float(feats.get("wobi_l1", 0.0))
        taker = float(feats.get("taker_aggressiveness", 0.0))
        if wobi >= wobi_abs_min:
            # Long: board bid pressure + real taker demand
            if taker <= 0:
                return BrainDecision(action="HOLD_FLAT", reason="taker_not_aligned_buy")
            side = "BUY"
        elif wobi <= -wobi_abs_min:
            # Short: ask-side board pressure (taker field is buy-leaning; do not require taker>0)
            side = "SELL"
        else:
            return BrainDecision(action="HOLD_FLAT", reason="wobi_abs_low")

        if bool(h8.get("enabled", False)):
            score_min = h8.get("h8_score_min")
            if score_min is not None and float(feats.get("h8_score", 0.0)) < float(score_min):
                return BrainDecision(action="HOLD_FLAT", reason="h8_score_below_q")

        if mid <= 0 or bid <= 0 or ask <= 0:
            return BrainDecision(action="HOLD_FLAT", reason="bad_book")
        limit_px = ExecutionFSM.maker_offset_px(side, bid, ask, mid, offset)
        return BrainDecision(
            action="MAKER_ENTER",
            reason="wobi_taker_maker_offset",
            side=side,
            size_btc=size,
            exit_px_hint=limit_px,
            meta={
                "limit_px": limit_px,
                "maker_offset_ratio": offset,
                "maker_timeout_ms": maker_timeout_ms,
                "spread_bp": spread,
                "wobi_l1": wobi,
            },
        )

    def _decide_phase7(
        self,
        feats: Dict[str, float],
        in_position: bool,
        *,
        unrealized_bp: float,
        hold_ms: int,
        bid: float,
        ask: float,
        inventory_side: str,
        mfe_bp: float,
        lock_armed: bool,
    ) -> BrainDecision:
        """Profit Lock + L2/L3 stagnant-loser cut (no fixed Maker TP wait)."""
        entry_on = bool(self.rules.get("entry_enabled", False))
        if self.force_entry_eval:
            entry_on = True

        ent = self.rules.get("entry") or {}
        ex = self.rules.get("exit") or {}
        size = float(ent.get("size_btc", self.rules.get("size_btc", 0.001)))
        arm_bp = float(ex.get("arm_bp", 1.5))
        trail_bp = float(ex.get("trail_bp", 0.6))
        stagnant_ms = int(ex.get("stagnant_ms", 15000))
        stagnant_pnl = float(ex.get("stagnant_pnl_bp", -0.5))
        max_hold_ms = int(ex.get("max_hold_ms", 30000))
        sl_bp = float(ex.get("sl_bp", -3.5))
        side_u = (inventory_side or str(ent.get("side", "BUY"))).upper()
        exit_hint = bid if side_u == "BUY" else ask

        if in_position:
            mfe = max(float(mfe_bp), float(unrealized_bp))
            armed = bool(lock_armed) or (mfe >= arm_bp)

            if unrealized_bp <= sl_bp:
                return BrainDecision(
                    action="SL_EXIT",
                    reason=f"hard_sl_bp={sl_bp}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={"kind": "SL", "unrealized_bp": unrealized_bp, "mfe_bp": mfe},
                )
            if armed and unrealized_bp <= (mfe - trail_bp):
                return BrainDecision(
                    action="PROFIT_LOCK_EXIT",
                    reason=f"profit_lock mfe={mfe:.2f} trail={trail_bp}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={
                        "kind": "PROFIT_LOCK",
                        "mfe_bp": mfe,
                        "trail_bp": trail_bp,
                        "unrealized_bp": unrealized_bp,
                        "lock_armed": True,
                    },
                )
            # CSR-521: only cut stagnant LOSERS — never blanket time-stop winners
            if hold_ms >= stagnant_ms and unrealized_bp < stagnant_pnl:
                return BrainDecision(
                    action="STAGNANT_CUT",
                    reason=f"stagnant_loser hold_ms={hold_ms} pnl={unrealized_bp:.2f}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={
                        "kind": "STAGNANT",
                        "hold_ms": hold_ms,
                        "unrealized_bp": unrealized_bp,
                        "stagnant_ms": stagnant_ms,
                    },
                )
            if hold_ms >= max_hold_ms:
                return BrainDecision(
                    action="TIMEOUT_EXIT",
                    reason=f"max_hold_ms={max_hold_ms}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=exit_hint,
                    meta={"kind": "TIMEOUT", "hold_ms": hold_ms, "unrealized_bp": unrealized_bp},
                )
            return BrainDecision(
                action="HOLD_POS",
                reason="profit_lock_manage",
                side=side_u,
                size_btc=size,
                meta={
                    "mfe_bp": mfe,
                    "lock_armed": armed,
                    "hold_ms": hold_ms,
                    "unrealized_bp": unrealized_bp,
                },
            )

        if not entry_on:
            return BrainDecision(
                action="HOLD_FLAT",
                reason=str(self.rules.get("entry_enabled_reason") or "entry_disabled"),
            )

        spread_max = float(ent.get("spread_max_bp", 1.20))
        mom_min = float(ent.get("mom_5_10_bp_min", ent.get("mom_5_15_bp_min", 1.5)))
        ret60_abs_max = float(ent.get("ret_60s_bp_abs_max", 4.5))
        h8 = ent.get("h8") or {}

        spread = float(feats.get("spread_bp", 0.0))
        if spread > spread_max:
            return BrainDecision(action="HOLD_FLAT", reason=f"spread>{spread_max}")
        if float(feats.get("fake_cancel_only", 0.0)) > 0.5:
            return BrainDecision(action="HOLD_FLAT", reason="cancel_spike_no_taker")

        mom = float(feats.get("mom_5_10_bp", feats.get("mom_5_15_bp", 0.0)))
        ret5 = float(feats.get("ret_5s_bp", 0.0))
        ret60_abs = float(feats.get("ret_60s_bp_abs", abs(float(feats.get("ret_60s_bp", 0.0)))))
        if mom < mom_min:
            return BrainDecision(action="HOLD_FLAT", reason=f"mom<{mom_min}")
        if ret5 <= 0:
            return BrainDecision(action="HOLD_FLAT", reason="ret_5s_not_aligned")
        if ret60_abs >= ret60_abs_max:
            return BrainDecision(action="HOLD_FLAT", reason="ret60_stretched")

        if bool(h8.get("enabled", False)):
            # Soft H8: real-demand score top-quartile (train-fit threshold in rules)
            score_min = h8.get("h8_score_min")
            if score_min is not None and float(feats.get("h8_score", 0.0)) < float(score_min):
                return BrainDecision(action="HOLD_FLAT", reason="h8_score_below_q")

        side = str(ent.get("side", "BUY")).upper()
        return BrainDecision(
            action="TAKER_ENTER",
            reason="fresh_mom_low_adverse",
            side=side,
            size_btc=size,
            meta={"spread_bp": spread, "mom_5_10_bp": mom, "ret_60s_bp_abs": ret60_abs},
        )

    def _decide_phase5(
        self,
        feats: Dict[str, float],
        in_position: bool,
        *,
        unrealized_bp: float,
        hold_ms: int,
        bid: float,
        ask: float,
        mid: float,
        inventory_side: str,
        entry_px: float,
    ) -> BrainDecision:
        entry_on = bool(self.rules.get("entry_enabled", False))
        if self.force_entry_eval:
            entry_on = True

        ent = self.rules.get("entry") or {}
        ex = self.rules.get("exit") or {}
        size = float(ent.get("size_btc", self.rules.get("size_btc", 0.001)))
        sl_bp = float(ex.get("sl_bp", -4.0))
        tp_bp = float(ex.get("tp_bp", 2.2))
        timeout_ms = int(ex.get("timeout_ms", 25000))
        side_u = (inventory_side or str(ent.get("side", "BUY"))).upper()

        if in_position:
            if unrealized_bp <= sl_bp:
                return BrainDecision(
                    action="SL_EXIT",
                    reason=f"hard_sl_bp={sl_bp}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=bid if side_u == "BUY" else ask,
                    meta={"kind": "SL", "unrealized_bp": unrealized_bp, "sl_bp": sl_bp},
                )
            if hold_ms >= timeout_ms:
                return BrainDecision(
                    action="TIMEOUT_EXIT",
                    reason=f"timeout_ms={timeout_ms}",
                    side=side_u,
                    size_btc=size,
                    exit_px_hint=bid if side_u == "BUY" else ask,
                    meta={"kind": "TIMEOUT", "hold_ms": hold_ms},
                )
            ep = float(entry_px) if entry_px > 0 else 0.0
            if side_u == "BUY":
                floor = ep * (1.0 + tp_bp / 10000.0) if ep > 0 else 0.0
                maker_px = max(float(ask), floor) if ask > 0 else floor
                return BrainDecision(
                    action="MAKER_TP",
                    reason="passive_maker_tp_sell",
                    side="SELL",
                    size_btc=size,
                    exit_px_hint=maker_px if maker_px > 0 else None,
                    meta={"tp_bp": tp_bp, "hold_ms": hold_ms, "unrealized_bp": unrealized_bp},
                )
            ceil = ep * (1.0 - tp_bp / 10000.0) if ep > 0 else 0.0
            maker_px = min(float(bid), ceil) if bid > 0 and ceil > 0 else (float(bid) if bid > 0 else ceil)
            return BrainDecision(
                action="MAKER_TP",
                reason="passive_maker_tp_buy",
                side="BUY",
                size_btc=size,
                exit_px_hint=maker_px if maker_px > 0 else None,
                meta={"tp_bp": tp_bp, "hold_ms": hold_ms, "unrealized_bp": unrealized_bp},
            )

        if not entry_on:
            return BrainDecision(
                action="HOLD_FLAT",
                reason=str(self.rules.get("entry_enabled_reason") or "entry_disabled"),
            )

        spread_max = float(ent.get("spread_max_bp", self.rules.get("spread_max_bp", 1.15)))
        mom_min = float(ent.get("mom_5_15_bp_min", 1.5))
        ret60_abs_max = float(ent.get("ret_60s_bp_abs_max", 6.0))
        h8 = ent.get("h8") or {}

        spread = float(feats.get("spread_bp", 0.0))
        if spread > spread_max:
            return BrainDecision(action="HOLD_FLAT", reason=f"spread>{spread_max}")

        mom = float(feats.get("mom_5_15_bp", 0.0))
        ret5 = float(feats.get("ret_5s_bp", 0.0))
        ret60_abs = float(feats.get("ret_60s_bp_abs", abs(float(feats.get("ret_60s_bp", 0.0)))))
        if mom < mom_min:
            return BrainDecision(action="HOLD_FLAT", reason=f"mom<{mom_min}")
        if ret5 <= 0:
            return BrainDecision(action="HOLD_FLAT", reason="ret_5s_not_aligned")
        if ret60_abs >= ret60_abs_max:
            return BrainDecision(action="HOLD_FLAT", reason="ret60_stretched")

        if bool(h8.get("exclude_fake_cancel_only", True)) and float(feats.get("fake_cancel_only", 0.0)) > 0.5:
            return BrainDecision(action="HOLD_FLAT", reason="cancel_spike_no_taker")
        if float(feats.get("taker_aggressiveness", 0.0)) <= float(h8.get("taker_aggressiveness_gt", 0.0)):
            return BrainDecision(action="HOLD_FLAT", reason="h8_no_taker")
        if float(feats.get("wobi_l1", 0.0)) <= float(h8.get("wobi_l1_gt", 0.10)):
            return BrainDecision(action="HOLD_FLAT", reason="h8_wobi")
        if float(feats.get("log_depth_ratio_l5", 0.0)) <= float(h8.get("log_depth_ratio_l5_gt", 0.0)):
            return BrainDecision(action="HOLD_FLAT", reason="h8_depth")
        if bool(h8.get("require_h9_moderate", False)):
            vol = float(feats.get("vol_10s_bp", 0.0))
            if not (1.5 <= vol <= 6.0):
                return BrainDecision(action="HOLD_FLAT", reason="h9_vol_regime")

        side = str(ent.get("side", "BUY")).upper()
        return BrainDecision(
            action="TAKER_ENTER",
            reason="mom_onset_x_h8",
            side=side,
            size_btc=size,
            meta={"spread_bp": spread, "mom_5_15_bp": mom, "ret_5s_bp": ret5, "ret_60s_bp_abs": ret60_abs},
        )

    def _decide_phase3_mm(
        self,
        feats: Dict[str, float],
        in_position: bool,
        *,
        unrealized_bp: float,
        hold_ms: int,
        bid: float,
        ask: float,
        mid: float,
        inventory_side: str,
    ) -> BrainDecision:
        entry_on = bool(self.rules.get("entry_enabled", False))
        if self.force_entry_eval:
            entry_on = True

        spread = float(feats.get("spread_bp", 0.0))
        spread_min = float(self.rules.get("spread_min_bp", 1.25))
        spread_max = float(self.rules.get("spread_max_bp", 3.5))
        size = float(self.rules.get("size_btc", 0.001))
        inv = self.rules.get("inventory") or {}
        hard_bp = float(inv.get("hard_stop_bp", (self.rules.get("hard_exit") or {}).get("hard_stop_bp", -1.8)))
        skew_after = int(inv.get("skew_after_ms", 5000))
        skew_step = float(inv.get("skew_step_bp", 0.25))
        skew_iv = int(inv.get("skew_interval_ms", 1000))
        max_hold = int(inv.get("max_hold_ms", 20000))

        if in_position:
            if unrealized_bp <= hard_bp:
                return BrainDecision(
                    action="HARD_EXIT",
                    reason=f"hard_stop_bp={hard_bp}",
                    side=inventory_side,
                    meta={"kind": "HARD", "unrealized_bp": unrealized_bp},
                )
            side_u = (inventory_side or "").upper()
            if side_u == "BUY":
                base_px = ask
                if hold_ms >= skew_after and mid > 0 and ask > 0:
                    steps = max(0, (hold_ms - skew_after) // max(1, skew_iv))
                    skewed = ask * (1.0 - steps * skew_step / 10000.0)
                    exit_px = max(mid, skewed)
                else:
                    exit_px = base_px
            elif side_u == "SELL":
                base_px = bid
                if hold_ms >= skew_after and mid > 0 and bid > 0:
                    steps = max(0, (hold_ms - skew_after) // max(1, skew_iv))
                    skewed = bid * (1.0 + steps * skew_step / 10000.0)
                    exit_px = min(mid, skewed)
                else:
                    exit_px = base_px
            else:
                exit_px = mid
            if hold_ms >= max_hold:
                return BrainDecision(
                    action="HARD_EXIT",
                    reason=f"max_hold_ms={max_hold}",
                    side=inventory_side,
                    exit_px_hint=bid if side_u == "BUY" else ask,
                    meta={"kind": "HARD_TIMEOUT"},
                )
            return BrainDecision(
                action="EXIT_SKEW",
                reason="spread_capture_opp_touch" + ("|skew" if hold_ms >= skew_after else ""),
                side=("SELL" if side_u == "BUY" else "BUY"),
                exit_px_hint=float(exit_px) if exit_px else None,
                size_btc=size,
                meta={"hold_ms": hold_ms, "unrealized_bp": unrealized_bp},
            )

        if not entry_on:
            return BrainDecision(
                action="HOLD_FLAT",
                reason=str(self.rules.get("entry_enabled_reason") or "entry_disabled"),
            )

        if spread < spread_min:
            return BrainDecision(action="HOLD_FLAT", reason=f"spread<{spread_min}")
        if spread > spread_max:
            return BrainDecision(action="HOLD_FLAT", reason=f"spread>{spread_max}")

        bid_tox, bid_why = self.side_toxic(feats, "BUY")
        ask_tox, ask_why = self.side_toxic(feats, "SELL")
        quote_bid = not bid_tox
        quote_ask = not ask_tox
        if not quote_bid and not quote_ask:
            return BrainDecision(
                action="VETO_BLOCK",
                reason=f"both_sides_toxic:{bid_why}|{ask_why}",
                meta={"bid_tox": bid_tox, "ask_tox": ask_tox},
            )
        side = "BOTH"
        if quote_bid and not quote_ask:
            side = "BUY"
        elif quote_ask and not quote_bid:
            side = "SELL"
        return BrainDecision(
            action="QUOTE",
            reason="spread_open_mm" + (f"|veto_bid" if bid_tox else "") + (f"|veto_ask" if ask_tox else ""),
            side=side,
            quote_bid=quote_bid,
            quote_ask=quote_ask,
            size_btc=size,
            meta={"spread_bp": spread, "bid_tox": bid_tox, "ask_tox": ask_tox},
        )
