# -*- coding: utf-8 -*-
"""Unified 100ms event-driven runtime — SHADOW / DRYRUN / LIVE.

Package defaults remain WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False.
LIVE mode arms only when process env has WIRE=YES LIVE=ON GO=ACTIVE
(and ENABLE_REAL_TRADING=true for real order posts).
"""
from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.portfolio_runtime import (  # noqa: E402
    AUTO_APPLY_LIVE as PKG_AUTO_APPLY_LIVE,
    LIVE as PKG_LIVE,
    MM_STRATEGIES,
    ORDER_SIZE_BTC,
    TF_M2_STRATEGIES,
    WIRE as PKG_WIRE,
)
from scripts.portfolio_runtime.contracts import (  # noqa: E402
    OrderIntentMeta,
    ShadowGateReport,
    TargetPositionIntent,
    evaluate_shadow_gates,
)
from scripts.portfolio_runtime.a1_e2_brain import (  # noqa: E402
    E2ExitStateMachine,
    PositionEvLut,
    a1_net_target,
)
from scripts.portfolio_runtime.features_incremental import IncrementalM2Features  # noqa: E402
from scripts.portfolio_runtime.gapcore_uds_client import (  # noqa: E402
    DEFAULT_UDS as GAPCORE_UDS_DEFAULT,
    GapcoreUdsClient,
    _assert_no_private_api,
)
from scripts.portfolio_runtime.ipc_client import DEFAULT_SHADOW_SOCK, FeederIpcClient  # noqa: E402
from scripts.portfolio_runtime.inflight_ledger import TargetDwellGuard  # noqa: E402
from scripts.portfolio_runtime.live_risk import (  # noqa: E402
    DAILY_LOSS_CAP_JPY,
    FEED_STALE_MS,
    LiveRiskShell,
    MAX_CONSEC_API_ERRORS,
    MAX_GROSS_BTC,
    UNIT_BTC,
)
from scripts.portfolio_runtime.live_venue import AsyncVenueWorker  # noqa: E402
from scripts.portfolio_runtime.residual import ResidualTracker  # noqa: E402
from scripts.portfolio_runtime.lane_b_maker import (  # noqa: E402
    AUTO_APPLY_LIVE_LANE_B,
    ENABLE_LEGACY_LANE_B,
    ENABLE_REAL_TRADING as LANE_B_ENABLE_REAL_TRADING,
    LANE_B_STRATEGIES,
    LaneBMakerEngine,
    SID_P1,
    SID_P2,
)
from scripts.portfolio_runtime.router import PortfolioRouter  # noqa: E402
from scripts.portfolio_runtime.tf_brain import TfTipStateMachine  # noqa: E402
from scripts.research.tf_dryrun.strategies import specs_by_id  # noqa: E402

assert AUTO_APPLY_LIVE_LANE_B is False
assert LANE_B_ENABLE_REAL_TRADING is False
assert ENABLE_LEGACY_LANE_B is False
assert LANE_B_STRATEGIES == (SID_P1, SID_P2)

# Split-Brain quarantine: BitFlyerAdapter must never be constructed on live path.
_BITFLYER_ADAPTER_QUARANTINED = True
EXECUTOR_GAPCORE_UDS = "gapcore_uds"

# Package-level defaults (shadow/dryrun import safety)
assert PKG_WIRE == "NO" and PKG_LIVE == "OFF" and PKG_AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
OUT_SHADOW = ROOT / "data" / "live" / "unified_shadow"
OUT_LIVE = ROOT / "data" / "live" / "runtime100_live"
DEFAULT_LIVE_SOCK = "/tmp/agy_feeder_live.sock"

# Module aliases used by tests / heartbeats in non-live modes
WIRE = PKG_WIRE
LIVE = PKG_LIVE
AUTO_APPLY_LIVE = PKG_AUTO_APPLY_LIVE


def _env_bool_false(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("true", "1", "yes", "on")


def live_arm_env() -> Dict[str, str]:
    return {
        "WIRE": os.environ.get("WIRE", PKG_WIRE).strip().upper(),
        "LIVE": os.environ.get("LIVE", PKG_LIVE).strip().upper(),
        "GO": os.environ.get("GO", "").strip().upper(),
        "AUTO_APPLY_LIVE": os.environ.get("AUTO_APPLY_LIVE", "False").strip(),
        "ENABLE_REAL_TRADING": os.environ.get("ENABLE_REAL_TRADING", "false").strip().lower(),
    }


def parse_auto_apply_live(raw: str) -> bool:
    return str(raw).strip().lower() in ("true", "1", "yes", "on")


def refuse_live_arm(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Arm requires WIRE=YES LIVE=ON GO=ACTIVE. AUTO_APPLY_LIVE may be True|False."""
    e = env or live_arm_env()
    if e["WIRE"] != "YES":
        return f"LIVE refused: WIRE={e['WIRE']} need YES"
    if e["LIVE"] != "ON":
        return f"LIVE refused: LIVE={e['LIVE']} need ON"
    if e["GO"] != "ACTIVE":
        return f"LIVE refused: GO={e['GO'] or 'MISSING'} need ACTIVE"
    aal = e["AUTO_APPLY_LIVE"].strip().lower()
    if aal not in ("true", "false", "1", "0", "yes", "no", "on", "off", ""):
        return f"LIVE refused: AUTO_APPLY_LIVE={e['AUTO_APPLY_LIVE']} invalid"
    return None


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")


class PaperAdapter:
    def __init__(self) -> None:
        self.actual_net = 0.0

    def apply(self, intent: TargetPositionIntent, *, bb: float, ba: float) -> float:
        self.actual_net = float(intent.target_net_btc)
        if abs(self.actual_net) < 1e-6:
            self.actual_net = 0.0
        return self.actual_net


class ShadowAdapter:
    """Realistic BBO fill progression toward target (no exchange)."""

    def __init__(self, frac: float = 0.5) -> None:
        self.actual_net = 0.0
        self.frac = float(frac)

    def apply(
        self,
        intent: TargetPositionIntent,
        *,
        bb: float,
        ba: float,
        print_buy: float,
        print_sell: float,
    ) -> float:
        target = float(intent.target_net_btc)
        need = target - self.actual_net
        if abs(need) < 1e-6:
            self.actual_net = 0.0 if abs(target) < 1e-6 else target
            return self.actual_net
        step = min(abs(need), ORDER_SIZE_BTC) * self.frac
        if need > 0 and print_sell <= 0 and not (bb > 0 and ba > bb):
            step *= 0.25
        if need < 0 and print_buy <= 0 and not (bb > 0 and ba > bb):
            step *= 0.25
        delta = step if need > 0 else -step
        if abs(delta) > abs(need):
            delta = need
        self.actual_net += delta
        if abs(self.actual_net) < 1e-6:
            self.actual_net = 0.0
        return self.actual_net


class Runtime100:
    def __init__(
        self,
        *,
        mode: str = "shadow",
        sock: str = DEFAULT_SHADOW_SOCK,
        out_dir: Optional[Path] = None,
        poll_ms: float = 50.0,
        bf_client: Any = None,
    ) -> None:
        self.mode = str(mode).lower()
        if self.mode not in ("shadow", "dryrun", "live"):
            raise ValueError(mode)

        self.poll_ms = float(poll_ms)
        self.live_env = live_arm_env()
        self.wire = PKG_WIRE
        self.live = PKG_LIVE
        self.auto_apply_live = False
        self.armed = False
        self.bf_client = bf_client
        self.live_adapter = None  # quarantined — never BitFlyerAdapter
        self.gapcore: Optional[GapcoreUdsClient] = None
        self.e2: Optional[E2ExitStateMachine] = None
        self._lut: Optional[PositionEvLut] = None
        self.executor = os.environ.get("RUNTIME100_EXECUTOR", EXECUTOR_GAPCORE_UDS).strip()
        self.risk = LiveRiskShell()
        self._stale_cancel_done = False
        self.entry_veto_n = 0
        self.lut_ok_n = 0
        self.lut_fallback_n = 0
        self._last_e2_reason = ""

        if self.mode == "live":
            reason = refuse_live_arm(self.live_env)
            if reason:
                raise RuntimeError(reason)
            # Split-Brain lock: no private keys, no BitFlyerAdapter, UDS-only executor.
            if self.executor != EXECUTOR_GAPCORE_UDS:
                raise RuntimeError(
                    f"LIVE refused: RUNTIME100_EXECUTOR={self.executor} "
                    f"(only {EXECUTOR_GAPCORE_UDS} allowed; BitFlyerAdapter quarantined)"
                )
            if not _BITFLYER_ADAPTER_QUARANTINED:
                raise RuntimeError("LIVE refused: BitFlyerAdapter quarantine disabled")
            if self.bf_client is not None:
                raise RuntimeError("LIVE refused: bf_client must be None (no Private API)")
            _assert_no_private_api()
            self.wire = "YES"
            self.live = "ON"
            self.auto_apply_live = parse_auto_apply_live(
                self.live_env.get("AUTO_APPLY_LIVE", "False")
            )
            self.out_dir = Path(out_dir or OUT_LIVE)
            sock = sock if sock != DEFAULT_SHADOW_SOCK else DEFAULT_LIVE_SOCK
            self.venue = AsyncVenueWorker(enabled=False)  # no REST venue poll
            uds = os.environ.get("GAPCORE_TF_UDS", GAPCORE_UDS_DEFAULT)
            self.gapcore = GapcoreUdsClient(uds, assert_no_keys=True)
            self.gapcore.connect(timeout=3.0)
            from scripts.portfolio_runtime.a1_e2_brain import (
                ensure_microstructure_thresholds_loaded,
            )

            micro = ensure_microstructure_thresholds_loaded()
            print(f"[runtime100] microstructure_thresholds={micro}", flush=True)
            # TF path: X3 single-owner exits — MM LUT detached (Lane B only)
            lut_path_raw = os.environ.get(
                "DISTILLED_POLICY_LUT_PATH",
                str(ROOT / "data" / "config" / "distilled_policy_lut.json"),
            )
            lut_path = Path(lut_path_raw)
            self._lut = PositionEvLut(path=lut_path)  # retained for MM/Lane-B tooling
            print(
                f"[runtime100] tf_exits=X3_no_mm_lut lut_path={lut_path} "
                f"exists={lut_path.exists()} mm_lut_source={self._lut.last_source} "
                f"err={self._lut.last_error or '-'}",
                flush=True,
            )
            self.e2 = E2ExitStateMachine(use_mm_exits=False)
            self.armed = True
            self.risk.arm(True)
            self._enable_real = False  # Python never posts venue orders
        else:
            # Shadow/dryrun keep package-level safe-off
            assert PKG_WIRE == "NO" and PKG_LIVE == "OFF"
            self.out_dir = Path(out_dir or OUT_SHADOW)
            self.venue = AsyncVenueWorker(enabled=False)

        self.client = FeederIpcClient(sock)
        self.feats = IncrementalM2Features()
        self.warmup_rows = 0
        if self.mode == "live":
            # Seed 900s / 15m tip windows from tape before first order apply
            # Use a wide ring: production tape writer may lag IPC by >30m
            self.warmup_rows = self.feats.warm_from_tape(ring_minutes=180.0)
            print(
                f"[runtime100] feature_warmup_rows={self.warmup_rows} "
                f"span_s={self.feats.feature_span_s():.1f} "
                f"AUTO_APPLY_LIVE={self.auto_apply_live} "
                f"executor={self.executor} uds={getattr(self.gapcore, 'uds_path', '')}",
                flush=True,
            )
        # Lane A: TF only — MM excluded from delta/net target
        self.router = PortfolioRouter(mm_delta_enabled=False)
        self.tf_sm = TfTipStateMachine()
        # Lane B: P1+P2 M1 independent slots (shadow fills; AUTO_APPLY_LIVE locked False)
        # Legacy Model-D / D2 disabled — ENABLE_LEGACY_LANE_B=False
        self.lane_b = LaneBMakerEngine()
        assert self.lane_b.router.strategies == (SID_P1, SID_P2)
        self.residual = ResidualTracker(fill_frac_per_cycle=0.5)
        self.dwell = TargetDwellGuard()
        self.paper = PaperAdapter()
        self.shadow = ShadowAdapter()
        self.specs = specs_by_id()
        self.cycle_ms: List[float] = []
        self.cycle_cpu_ms: List[float] = []
        self.feat_ms: List[float] = []
        self.started_ts = time.time()
        self.frames = 0
        self.exceptions = 0
        self.parity_matches = 0
        self.parity_total = 0
        self.tf_rounds = 0
        self.mm_rounds = 0
        self.dwell_blocks = 0
        self._legs: Dict[str, float] = {
            s: 0.0 for s in list(TF_M2_STRATEGIES) + list(MM_STRATEGIES)
        }
        self._last_exec: Dict[str, Any] = {}
        self._prev_target = 0.0
        self._target_flip_sub5s = 0
        self._lane_a_target_before_lb = 0.0

    def close(self) -> None:
        if self.gapcore is not None:
            try:
                self.gapcore.close()
            except Exception:
                pass
        self.venue.stop()
        self.client.close()

    def _on_live_trade(self, trade: Dict[str, Any]) -> None:
        self._last_exec = dict(trade)
        _append_jsonl(self.out_dir / "trades.jsonl", trade)

    def _gapcore_actual_btc(self) -> float:
        assert self.gapcore is not None
        return float(self.gapcore.last.actual) * UNIT_BTC

    def _apply_live(
        self,
        intent: TargetPositionIntent,
        *,
        tip: Optional[Dict[str, float]] = None,
        mid: float = 0.0,
        signal_ts: float = 0.0,
        tf_desired: Optional[Dict[str, float]] = None,
    ) -> float:
        """A1+E2 Warm Path → gapcore UDS only (never BitFlyer REST)."""
        assert self.gapcore is not None and self.e2 is not None
        tip = tip or {}
        g = self.gapcore.last
        actual_lots = int(g.actual)
        actual_btc = float(actual_lots) * UNIT_BTC

        self.risk.roll_day()
        with self.risk.lock:
            self.risk.state.day_pnl_jpy = float(g.realized_day_pnl_jpy or g.open_pl_jpy or 0.0)
            if self.risk.state.day_pnl_jpy <= DAILY_LOSS_CAP_JPY:
                self.risk.state.stopped = True
                self.risk.state.armed = False
                self.risk.state.stop_reason = (
                    f"daily_loss:{self.risk.state.day_pnl_jpy:.2f}"
                )

        stale = self.risk.eval_feed_stale()
        if stale:
            if not self._stale_cancel_done:
                self.gapcore.send_intent(
                    0, reason="FEED_STALE_FLAT", urgency="CROSS_LIMIT"
                )
                self._stale_cancel_done = True
                self.risk.arm(False)
            return self._gapcore_actual_btc()
        self._stale_cancel_done = False
        if not self.risk.state.stopped and self.armed:
            self.risk.arm(True)

        # A1 entry net from TF desired legs (not raw continuous net)
        legs = tf_desired or {
            getattr(it, "strategy_id", ""): (
                UNIT_BTC
                if str(getattr(it, "side", "")).upper() == "BUY"
                else -UNIT_BTC
            )
            for it in (intent.intents or [])
            if str(getattr(it, "reason", "")).startswith("ENTRY")
            or str(getattr(it, "order_style", "")) in ("TAKER_DELTA", "ENTRY_QUOTE")
        }
        if not legs and abs(float(intent.target_net_btc)) >= UNIT_BTC * 0.5:
            # Fallback: sign of router target
            legs = {"TF_NET": float(intent.target_net_btc)}
        entry_t, entry_reason = a1_net_target(legs)

        # Unrealized bp from Go avg entry vs mid
        unreal_bp = 0.0
        if actual_lots != 0 and g.avg_entry_px > 0 and mid > 0:
            if actual_lots > 0:
                unreal_bp = (mid - g.avg_entry_px) / g.avg_entry_px * 1e4
            else:
                unreal_bp = (g.avg_entry_px - mid) / g.avg_entry_px * 1e4

        force_flat = (
            self.risk.state.stopped
            or not self.risk.state.armed
            or not self.auto_apply_live
        )
        # X3 cross-strategy: opposing OVERHEAT while holding trend/breakout
        oh = float((tip or {}).get("overheat_stall_rev") or 0.0)
        opposing_oh = False
        if actual_lots != 0 and oh != 0.0:
            attr = str(entry_reason or "") + str(getattr(self.e2, "entry_attr", "") or "")
            trendish = (
                "BREAKOUT" in attr
                or "TAKER_TREND" in attr
                or "TF_BREAKOUT" in attr
                or "TF_TAKER" in attr
            )
            # Also apply when attr unknown but tip still shows trend features active
            tip_trend = abs(float((tip or {}).get("breakout_flow_900s") or 0.0)) > 0 or abs(
                float((tip or {}).get("taker_trend_10s_vr20_imb85_long") or 0.0)
            ) > 0
            if trendish or tip_trend or "ENTRY_A1" in attr:
                if actual_lots > 0 and oh < 0:
                    opposing_oh = True
                elif actual_lots < 0 and oh > 0:
                    opposing_oh = True
        d = self.e2.step(
            actual_lots=0 if force_flat and actual_lots == 0 else actual_lots,
            entry_target=0 if force_flat else entry_t,
            entry_reason=entry_reason,
            unrealized_bp=unreal_bp,
            tip=tip,
            now_ts=signal_ts or time.time(),
            hold_sec=float(g.oldest_fill_age_s or 0.0) if actual_lots != 0 else 0.0,
            opposing_overheat=opposing_oh,
        )
        if force_flat and actual_lots != 0:
            d = self.e2.step(
                actual_lots=actual_lots,
                entry_target=0,
                entry_reason="FORCE_FLAT",
                unrealized_bp=unreal_bp,
                tip=tip,
                cont_ev_bp=-1.0,
                now_ts=signal_ts or time.time(),
                hold_sec=float(g.oldest_fill_age_s or 0.0),
            )

        if str(d.reason).startswith("ENTRY_VETO"):
            self.entry_veto_n += 1
        if d.lut_ok:
            self.lut_ok_n += 1
        else:
            self.lut_fallback_n += 1
        self._last_e2_reason = d.reason

        # Heartbeat / intent to Go
        if d.target == actual_lots and d.phase.value == "EV_HOLD" and actual_lots != 0:
            self.gapcore.heartbeat()
        else:
            limit_ticks = int(round(mid)) if mid > 0 else 0
            snap = self.gapcore.send_intent(
                int(d.target),
                reason=d.reason,
                urgency=d.urgency,
                limit_price_ticks=limit_ticks,
            )
            self._last_exec = {
                "ts": time.time(),
                "side": "BUY" if d.target > actual_lots else (
                    "SELL" if d.target < actual_lots else "FLAT"
                ),
                "target": d.target,
                "reason": d.reason,
                "urgency": d.urgency,
                "gapcore": {
                    "actual": snap.actual,
                    "pending": snap.pending,
                    "rejected": snap.rejected,
                    "reject_reason": snap.reject_reason,
                },
            }
            _append_jsonl(self.out_dir / "trades.jsonl", self._last_exec)
        return self._gapcore_actual_btc()

    def once(self) -> Dict[str, Any]:
        t0 = time.time()
        c0 = time.process_time()
        try:
            fr = self.client.drain(max_n=32)
            if fr is None:
                fr = self.client.recv(timeout_ms=self.poll_ms)
            if fr is None:
                if self.mode == "live":
                    stale = self.risk.eval_feed_stale()
                    if stale and self.gapcore and not self._stale_cancel_done:
                        self.gapcore.send_intent(
                            0, reason="FEED_STALE_FLAT", urgency="CROSS_LIMIT"
                        )
                        self._stale_cancel_done = True
                        self.risk.arm(False)
                cycle_ms = (time.time() - t0) * 1000.0
                cycle_cpu = (time.process_time() - c0) * 1000.0
                self.cycle_ms.append(cycle_ms)
                self.cycle_cpu_ms.append(cycle_cpu)
                hb = {
                    "ts_jst": datetime.now(JST).isoformat(),
                    "WIRE": self.wire,
                    "LIVE": self.live,
                    "GO": self.live_env.get("GO", ""),
                    "AUTO_APPLY_LIVE": self.auto_apply_live,
                    "mode": self.mode,
                    "armed": self.risk.state.armed if self.mode == "live" else False,
                    "idle": True,
                    "cycle_ms": cycle_ms,
                    "cycle_cpu_ms": cycle_cpu,
                    "err": None,
                }
                if self.mode == "live":
                    g = self.gapcore.last if self.gapcore else None
                    hb.update(
                        {
                            "collateral_jpy": 0.0,
                            "actual_net_btc": (
                                float(g.actual) * UNIT_BTC if g else 0.0
                            ),
                            "ipc_gaps": self.client.gaps,
                            "feed_stale": self.risk.state.feed_stale,
                            "risk": self.risk.snapshot(),
                            "executor": self.executor,
                            "entry_veto_n": self.entry_veto_n,
                            "lut_ok_n": self.lut_ok_n,
                            "lut_fallback_n": self.lut_fallback_n,
                            "lut_status": (
                                self._lut.last_source if self._lut else "uninitialized"
                            ),
                        }
                    )
                    self._write_live_state(hb)
                return hb

            self.frames += 1
            if self.mode == "live":
                self.risk.note_frame(int(fr.wall_ms))
            tip = self.feats.on_tick(fr)
            self.feat_ms.append(self.feats.last_on_tick_ms)
            signal_ts = float(fr.wall_ms) / 1000.0
            # Tip edges → TfSingleOwnerSM (X3); facade is tf_sm
            brain = self.tf_sm.step(
                tip, signal_ts=signal_ts, mid=float(fr.mid), bb=float(fr.bb), ba=float(fr.ba)
            )
            tf_des = {s: float(brain.desired_legs.get(s) or 0.0) for s in TF_M2_STRATEGIES}
            mm_des = {s: 0.0 for s in MM_STRATEGIES}
            raw = [it for it in brain.intents if it.sleeve == "TF_M2"]
            regime = self.tf_sm.regime()
            tf_paused = bool(regime.get("r1_pause_mm"))

            intent = self.router.route(
                tip_wall_ms=int(fr.wall_ms),
                tf_desired=tf_des,
                mm_desired=mm_des,
                raw_intents=raw,
            )
            now_ts = time.time()
            # Lane B post-only maker (isolated inventory; never mutates Lane A target)
            # R1: pause MM entries while any TF leg is active
            lane_a_target = float(intent.target_net_btc)
            self._lane_a_target_before_lb = lane_a_target
            lb = self.lane_b.step(
                tip,
                now=signal_ts,
                bb=float(fr.bb),
                ba=float(fr.ba),
                mid=float(fr.mid),
                print_buy=float(fr.print_buy_qty),
                print_sell=float(fr.print_sell_qty),
                tf_paused=tf_paused,
            )
            # Hard isolation: Lane A target unchanged by Lane B net
            assert abs(float(intent.target_net_btc) - lane_a_target) < 1e-12
            # Shadow/dryrun: always log Lane B activity including FILL_EXIT-only bars
            # (exits must not be dropped when no new quote intent is emitted).
            if self.mode != "live" and (
                lb.intents or lb.exits or lb.entries or lb.trades or lb.actions
            ):
                _append_jsonl(
                    self.out_dir / "lane_b_intents.jsonl",
                    {
                        "ts_jst": datetime.now(JST).isoformat(),
                        "tip_wall_ms": int(fr.wall_ms),
                        "lane_a_target_net_btc": lane_a_target,
                        "lane_b_net_btc": lb.metrics.lane_b_net_btc,
                        "intents": [i.to_dict() for i in lb.intents],
                        "actions": list(lb.actions),
                        "exits": list(lb.exits),
                        "entries": list(lb.entries),
                        "micro": self.lane_b.micro_telemetry(),
                        "trades": [
                            {
                                "strategy_id": t.strategy_id,
                                "side": t.side,
                                "entry_px": t.entry_px,
                                "exit_px": t.exit_px,
                                "hold_sec": t.hold_s,
                                "exit_reason": t.exit_kind,
                                "pnl_bp": t.net_bp,
                                "maker_exit": t.maker_exit,
                            }
                            for t in lb.trades
                        ],
                        "metrics": lb.metrics.to_dict(),
                    },
                )
                for en in lb.entries:
                    _append_jsonl(
                        self.out_dir / "lane_b_events.jsonl",
                        {
                            "ts_jst": datetime.now(JST).isoformat(),
                            "tip_wall_ms": int(fr.wall_ms),
                            **en,
                        },
                    )
                for ex in lb.exits:
                    # Unconditional per-exit shadow event (even if intents empty)
                    _append_jsonl(
                        self.out_dir / "lane_b_events.jsonl",
                        {
                            "ts_jst": datetime.now(JST).isoformat(),
                            "tip_wall_ms": int(fr.wall_ms),
                            **ex,
                        },
                    )
            if lb.metrics.lane_b_entries or lb.metrics.lane_b_maker_exits:
                self.mm_rounds = int(
                    lb.metrics.lane_b_entries + lb.metrics.lane_b_maker_exits
                )
            desired = float(intent.target_net_btc)
            # Safety-net dwell (should rarely fire once state machine holds)
            held, dwell_reason = self.dwell.apply(desired, now=now_ts)
            # Use guard's de-duplicated block count (not per-tick spam)
            self.dwell_blocks = int(self.dwell.blocks)
            if abs(held - self._prev_target) > UNIT_BTC * 0.5:
                if (now_ts - getattr(self, "_prev_target_ts", 0.0)) < 1.0:
                    self._target_flip_sub5s += 1
                self._prev_target = held
                self._prev_target_ts = now_ts
            intent = replace(intent, target_net_btc=held)

            # LIVE: A1 clamps to ±1 lot; UDS executor owns venue (no REST actual)
            if self.mode == "live":
                feats_ready = (
                    self.warmup_rows > 0 or self.feats.feature_span_s() >= 900.0
                )
                uds_ready = self.gapcore is not None
                apply_ok = bool(self.auto_apply_live) and feats_ready and uds_ready
                desired_live = float(intent.target_net_btc) if apply_ok else 0.0
                actual0 = self._gapcore_actual_btc()
                intent = replace(
                    intent,
                    target_net_btc=self.risk.clamp_target_net(desired_live, actual0),
                )

            self.residual.set_target(intent, now_ts=now_ts)

            if self.mode == "live":
                actual = self._apply_live(
                    intent,
                    tip=tip,
                    mid=float(fr.mid),
                    signal_ts=signal_ts,
                    tf_desired=tf_des,
                )
            elif self.mode == "dryrun":
                actual = self.paper.apply(intent, bb=fr.bb, ba=fr.ba)
            else:
                actual = self.shadow.apply(
                    intent,
                    bb=fr.bb,
                    ba=fr.ba,
                    print_buy=fr.print_buy_qty,
                    print_sell=fr.print_sell_qty,
                )
            self.residual.set_actual(actual, now_ts=time.time())
            if self.mode != "live":
                self.residual.simulate_progress(
                    bb=fr.bb,
                    ba=fr.ba,
                    mid=fr.mid,
                    print_buy_qty=fr.print_buy_qty,
                    print_sell_qty=fr.print_sell_qty,
                    now_ts=time.time(),
                )

            # Parity: open leg desired agrees with state machine (tip pulse is entry-only)
            for sid in TF_M2_STRATEGIES:
                self.parity_total += 1
                des = float(brain.desired_legs.get(sid) or 0.0)
                has = any(
                    i.strategy_id == sid
                    and i.reason in ("ENTRY_QUOTE", "HOLD", "HOLD_EXIT_QUOTE")
                    for i in intent.intents
                )
                if (abs(des) < 1e-12 and not has) or (abs(des) > 0 and has):
                    self.parity_matches += 1

            if abs(intent.target_net_btc) > 0:
                self.tf_rounds += 1

            cycle_ms = (time.time() - t0) * 1000.0
            cycle_cpu = (time.process_time() - c0) * 1000.0
            self.cycle_ms.append(cycle_ms)
            self.cycle_cpu_ms.append(cycle_cpu)
            if len(self.cycle_ms) > 500:
                self.cycle_ms = self.cycle_ms[-500:]
                self.cycle_cpu_ms = self.cycle_cpu_ms[-500:]

            hb: Dict[str, Any] = {
                "ts_jst": datetime.now(JST).isoformat(),
                "WIRE": self.wire,
                "LIVE": self.live,
                "GO": self.live_env.get("GO", "") if self.mode == "live" else "",
                "AUTO_APPLY_LIVE": self.auto_apply_live,
                "mode": self.mode,
                "armed": bool(self.risk.state.armed) if self.mode == "live" else False,
                "seq": fr.seq,
                "tip_wall_ms": fr.wall_ms,
                "cycle_ms": cycle_ms,
                "cycle_cpu_ms": cycle_cpu,
                "feat_ms": self.feats.last_on_tick_ms,
                "target_net_btc": intent.target_net_btc,
                "actual_net_btc": self.residual.state.actual_net_btc,
                "residual_btc": self.residual.state.residual_btc,
                "intents_n": len(intent.intents),
                "frames": self.frames,
                "ipc_gaps": self.client.gaps,
                "dwell_blocks": self.dwell_blocks,
                "target_flip_sub1s": self._target_flip_sub5s,
                "mm_delta_enabled": False,
                "tf_hold": self.tf_sm.hold_stats(),
                "lane_a_target_net_btc": self._lane_a_target_before_lb,
                "lane_b": self.lane_b.metrics.to_dict(),
                "lane_b_quotes": self.lane_b.metrics.lane_b_quotes,
                "lane_b_taker_orders": self.lane_b.metrics.lane_b_taker_orders,
                "lane_b_net_btc": self.lane_b.metrics.lane_b_net_btc,
                "lane_b_net_pnl_bp": self.lane_b.metrics.lane_b_net_pnl_bp,
                "err": None,
            }
            if self.mode == "live":
                g = self.gapcore.last if self.gapcore else None
                hb.update(
                    {
                        "collateral_jpy": 0.0,
                        "open_pl_jpy": float(g.open_pl_jpy) if g else 0.0,
                        "venue_poll_n": 0,
                        "venue_err": None,
                        "executor": self.executor,
                        "gapcore_actual": int(g.actual) if g else 0,
                        "gapcore_pending": int(g.pending) if g else 0,
                        "e2_reason": self._last_e2_reason,
                        "entry_veto_n": self.entry_veto_n,
                        "lut_ok_n": self.lut_ok_n,
                        "lut_fallback_n": self.lut_fallback_n,
                        "lut_status": (
                            self._lut.last_source if self._lut else "uninitialized"
                        ),
                        "micro": {
                            "cancel_spike_no_taker": tip.get("cancel_spike_no_taker"),
                            "book_replenish_ratio": tip.get("book_replenish_ratio"),
                            "queue_depletion_rate_bid": tip.get("queue_depletion_rate_bid"),
                            "queue_depletion_rate_ask": tip.get("queue_depletion_rate_ask"),
                        },
                        "feed_stale": self.risk.state.feed_stale,
                        "in_flight": self.risk.state.in_flight,
                        "last_exec": self._last_exec or None,
                        "risk": self.risk.snapshot(),
                        "unit_btc": UNIT_BTC,
                        "max_gross_btc": MAX_GROSS_BTC,
                        "daily_loss_cap_jpy": DAILY_LOSS_CAP_JPY,
                        "feed_stale_ms": FEED_STALE_MS,
                        "max_api_errors": MAX_CONSEC_API_ERRORS,
                    }
                )
                self._write_live_state(hb)
            _write_json(self.out_dir / "heartbeat.json", hb)
            _write_json(self.out_dir / "runtime100_heartbeat.json", hb)
            if intent.intents:
                _append_jsonl(self.out_dir / "intents.jsonl", intent.to_dict())
                _append_jsonl(self.out_dir / "runtime100_intents.jsonl", intent.to_dict())
            if self.mode != "live":
                self._write_gate()
            return hb
        except Exception as exc:  # noqa: BLE001
            self.exceptions += 1
            err = f"{type(exc).__name__}:{exc}"
            cycle_ms = (time.time() - t0) * 1000.0
            cycle_cpu = (time.process_time() - c0) * 1000.0
            self.cycle_ms.append(cycle_ms)
            self.cycle_cpu_ms.append(cycle_cpu)
            hb = {
                "ts_jst": datetime.now(JST).isoformat(),
                "WIRE": self.wire,
                "LIVE": self.live,
                "GO": self.live_env.get("GO", "") if self.mode == "live" else "",
                "mode": self.mode,
                "armed": bool(self.risk.state.armed) if self.mode == "live" else False,
                "cycle_ms": cycle_ms,
                "cycle_cpu_ms": cycle_cpu,
                "err": err,
            }
            _write_json(self.out_dir / "heartbeat.json", hb)
            _write_json(self.out_dir / "runtime100_heartbeat.json", hb)
            if self.mode == "live":
                self._write_live_state(hb)
            return hb

    def _write_live_state(self, hb: Dict[str, Any]) -> None:
        g = self.gapcore.last if self.gapcore else None
        state = {
            "ts_jst": datetime.now(JST).isoformat(),
            "WIRE": self.wire,
            "LIVE": self.live,
            "GO": self.live_env.get("GO", ""),
            "AUTO_APPLY_LIVE": bool(self.auto_apply_live),
            "armed": bool(self.risk.state.armed),
            "mode": "live",
            "executor": self.executor,
            "warmup_rows": self.warmup_rows,
            "collateral_jpy": 0.0,
            "open_pl_jpy": float(g.open_pl_jpy) if g else 0.0,
            "actual_net_btc": float(g.actual) * UNIT_BTC if g else 0.0,
            "target_net_btc": hb.get("target_net_btc"),
            "cycle_ms": hb.get("cycle_ms"),
            "cycle_cpu_ms": hb.get("cycle_cpu_ms"),
            "ipc_gaps": self.client.gaps,
            "frames": self.frames,
            "err": hb.get("err"),
            "risk": self.risk.snapshot(),
            "unit_btc": UNIT_BTC,
            "max_gross_btc": MAX_GROSS_BTC,
            "daily_loss_cap_jpy": DAILY_LOSS_CAP_JPY,
            "feed_stale_ms": FEED_STALE_MS,
            "max_api_errors": MAX_CONSEC_API_ERRORS,
        }
        _write_json(self.out_dir / "state.json", state)
        _write_json(self.out_dir / "heartbeat.json", {**hb, **{k: state[k] for k in (
            "WIRE", "LIVE", "GO", "armed", "collateral_jpy", "actual_net_btc"
        ) if k in state}})

    def _pct(self, xs: List[float], p: float) -> float:
        if not xs:
            return 0.0
        ys = sorted(xs)
        k = (len(ys) - 1) * (p / 100.0)
        f = int(k)
        c = min(f + 1, len(ys) - 1)
        if f == c:
            return float(ys[f])
        return float(ys[f] + (ys[c] - ys[f]) * (k - f))

    def _write_gate(self) -> ShadowGateReport:
        parity = (self.parity_matches / self.parity_total) if self.parity_total else 1.0
        report = ShadowGateReport(
            window_start_jst=datetime.fromtimestamp(self.started_ts, JST).isoformat(),
            window_end_jst=datetime.now(JST).isoformat(),
            uptime_h=(time.time() - self.started_ts) / 3600.0,
            WIRE=self.wire,
            LIVE=self.live,
            AUTO_APPLY_LIVE=False,
            decision_parity_rate=parity,
            event_count_ratio=1.0,
            residual_resolved_60s_rate=self.residual.resolved_60s_rate,
            max_lingering_residual_btc=self.residual.max_abs_residual_seen,
            cycle_ms_p50=self._pct(self.cycle_cpu_ms, 50),
            cycle_ms_p95=self._pct(self.cycle_cpu_ms, 95),
            cycle_ms_max=max(self.cycle_cpu_ms) if self.cycle_cpu_ms else 0.0,
            feed_stale_triggers=0,
            exceptions=self.exceptions,
            virtual_rounds_tf=self.tf_rounds,
            virtual_rounds_mm=self.mm_rounds,
        )
        evaluate_shadow_gates(report)
        payload = report.to_dict()
        _write_json(self.out_dir / "shadow_gate_report.json", payload)
        _write_json(self.out_dir / "runtime100_gate.json", payload)
        return report


def run_benchmark(cycles: int = 200, sock: str = DEFAULT_SHADOW_SOCK) -> Dict[str, Any]:
    rt = Runtime100(mode="shadow", sock=sock)
    try:
        walls = []
        cpus = []
        feats = []
        for _ in range(int(cycles)):
            hb = rt.once()
            if not hb.get("idle"):
                walls.append(float(hb.get("cycle_ms") or 0.0))
                cpus.append(float(hb.get("cycle_cpu_ms") or 0.0))
                feats.append(float(hb.get("feat_ms") or 0.0))
        gate = rt._write_gate()

        def pct(xs, p):
            if not xs:
                return None
            ys = sorted(xs)
            return ys[min(len(ys) - 1, int(p / 100.0 * (len(ys) - 1)))]

        return {
            "WIRE": WIRE,
            "LIVE": LIVE,
            "frames": rt.frames,
            "cycles": cycles,
            "active_cycles": len(walls),
            "cycle_ms_p50": pct(walls, 50),
            "cycle_ms_p95": pct(walls, 95),
            "cycle_cpu_ms_p50": pct(cpus, 50),
            "cycle_cpu_ms_p95": pct(cpus, 95),
            "feat_ms_p95": pct(feats, 95),
            "decision_parity_rate": gate.decision_parity_rate,
            "residual_resolved_60s_rate": gate.residual_resolved_60s_rate,
            "ipc_gaps": rt.client.gaps,
        }
    finally:
        rt.close()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="runtime100 SHADOW/DRYRUN/LIVE")
    ap.add_argument("--mode", default="shadow", choices=["shadow", "dryrun", "live"])
    ap.add_argument("--sock", default="")
    ap.add_argument("--poll-ms", type=float, default=50.0)
    ap.add_argument("--benchmark", type=int, default=0)
    ap.add_argument("--cycles", type=int, default=0, help="Run N cycles then exit (0=forever)")
    ap.add_argument("--out-dir", type=Path, default=None)
    args = ap.parse_args(argv)

    sock = args.sock or (
        DEFAULT_LIVE_SOCK if args.mode == "live" else DEFAULT_SHADOW_SOCK
    )
    out = args.out_dir or (OUT_LIVE if args.mode == "live" else OUT_SHADOW)
    env = live_arm_env()
    if args.mode == "live":
        # Split-Brain: scrub before any further dotenv / venue imports can rehydrate keys.
        from scripts.portfolio_runtime.gapcore_uds_client import scrub_private_api_env

        removed = scrub_private_api_env()
        print(
            f"[runtime100] private_api_scrubbed={removed or ['none']}",
            flush=True,
        )
        _assert_no_private_api(scrub=True)
    print(
        f"[runtime100] start mode={args.mode} WIRE={env['WIRE'] if args.mode=='live' else WIRE} "
        f"LIVE={env['LIVE'] if args.mode=='live' else LIVE} GO={env.get('GO','')} "
        f"AUTO_APPLY_LIVE={env['AUTO_APPLY_LIVE'] if args.mode=='live' else AUTO_APPLY_LIVE} "
        f"sock={sock}",
        flush=True,
    )
    if args.benchmark > 0:
        res = run_benchmark(cycles=args.benchmark, sock=sock)
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        return 0

    rt = Runtime100(mode=args.mode, sock=sock, out_dir=out, poll_ms=args.poll_ms)
    n = 0
    try:
        while True:
            hb = rt.once()
            n += 1
            if n == 1 or n % 20 == 0 or hb.get("err"):
                print(
                    f"[runtime100] n={n} cycle_ms={hb.get('cycle_ms'):.2f} "
                    f"cpu={hb.get('cycle_cpu_ms'):.2f} idle={hb.get('idle')} "
                    f"armed={hb.get('armed')} err={hb.get('err')}",
                    flush=True,
                )
            if args.cycles and n >= int(args.cycles):
                break
    finally:
        rt.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
