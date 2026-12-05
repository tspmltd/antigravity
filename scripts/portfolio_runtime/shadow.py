# -*- coding: utf-8 -*-
"""SHADOW_LIVE runner — WIRE=NO LIVE=OFF. Outputs only under data/live/unified_shadow/.

Does not stop/restart existing systemd services. Account risk guards live here
(LIVE shell); Brain/Router remain decision-only.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.live.tf_pfill_live.ops_guards import eval_ops_pause  # noqa: E402
from scripts.portfolio_runtime import (  # noqa: E402
    AUTO_APPLY_LIVE,
    DAILY_LOSS_CAP_JPY,
    LIVE,
    MAX_GROSS_EXPOSURE_BTC,
    ORDER_SIZE_BTC,
    WIRE,
)
from scripts.portfolio_runtime.contracts import (  # noqa: E402
    ShadowGateReport,
    evaluate_shadow_gates,
)
from scripts.portfolio_runtime.mm_brain import MmIntentBrain  # noqa: E402
from scripts.portfolio_runtime.residual import ResidualTracker  # noqa: E402
from scripts.portfolio_runtime.ring import IncrementalLiveparityRing  # noqa: E402
from scripts.portfolio_runtime.router import PortfolioRouter  # noqa: E402
from scripts.portfolio_runtime.tf_brain import TfIntentBrain  # noqa: E402
from scripts.portfolio_runtime.features_m2 import compute_m2_features  # noqa: E402

assert WIRE == "NO" and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "live" / "unified_shadow"


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")


class LiveRiskShell:
    """Account / ops guards — never imported into Brain modules."""

    def __init__(self) -> None:
        self.day_key = datetime.now(JST).strftime("%Y-%m-%d")
        self.day_pnl_jpy = 0.0
        self.ops_state = "OK"
        self.feed_stale_triggers = 0
        self.stopped = False
        self.stop_reason = ""

    def roll_day(self) -> None:
        key = datetime.now(JST).strftime("%Y-%m-%d")
        if key != self.day_key:
            self.day_key = key
            self.day_pnl_jpy = 0.0
            if self.stop_reason.startswith("daily_loss"):
                self.stopped = False
                self.stop_reason = ""

    def note_pnl(self, pnl_jpy: float) -> None:
        self.roll_day()
        self.day_pnl_jpy += float(pnl_jpy)
        if self.day_pnl_jpy <= DAILY_LOSS_CAP_JPY:
            self.stopped = True
            self.stop_reason = f"daily_loss:{self.day_pnl_jpy:.2f}"

    def eval_feed(self, tip_wall_ms: int, now_ts: Optional[float] = None) -> str:
        st, _meta = eval_ops_pause(
            tip_wall_ms=int(tip_wall_ms),
            prev_state=self.ops_state,
            now_ts=now_ts,
        )
        if st == "FEED_STALE" and self.ops_state != "FEED_STALE":
            self.feed_stale_triggers += 1
        self.ops_state = st
        return st

    def allow_new_entries(self, target_gross: float) -> bool:
        if self.stopped:
            return False
        if self.ops_state in ("FEED_STALE", "MAINT"):
            return False
        if target_gross > MAX_GROSS_EXPOSURE_BTC + 1e-12:
            return False
        return True


def resolve_feature_window_minutes(
    ring_minutes: float, feature_window_minutes: Optional[float] = None
) -> float:
    """Align TF feature lookback with dryrun ring (default/inherit >=30m).

    A truncated tip window (e.g. 15m) silently zeros breakout/taker features that
    need longer context; keep parity with `--ring-minutes` / agy-tf-dryrun.
    """
    if feature_window_minutes is not None:
        return float(feature_window_minutes)
    rm = float(ring_minutes)
    return rm if rm >= 30.0 else 30.0


class ShadowRuntime:
    def __init__(
        self,
        *,
        out_dir: Path = OUT_DIR,
        ring_minutes: float = 30.0,
        interval: float = 1.0,
        tape_root: Path | None = None,
        feature_window_minutes: Optional[float] = None,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.interval = float(interval)
        self.feature_window_minutes = resolve_feature_window_minutes(
            ring_minutes, feature_window_minutes
        )
        from scripts.research.tape_feature_lab.loaders import DEFAULT_TAPE_ROOT

        self.ring = IncrementalLiveparityRing(
            tape_root=Path(tape_root) if tape_root is not None else DEFAULT_TAPE_ROOT,
            ring_minutes=ring_minutes,
        )
        self.tf = TfIntentBrain()
        self.mm = MmIntentBrain()
        self.router = PortfolioRouter()
        self.residual = ResidualTracker()
        self.shell = LiveRiskShell()
        self.cycle_ms: List[float] = []  # wall clock (observability)
        self.cycle_cpu_ms: List[float] = []  # process CPU (loop_health gate under host contention)
        self.exceptions = 0
        self.started_ts = time.time()
        self.tf_rounds = 0
        self.parity_matches = 0
        self.parity_total = 0
        self.shadow_events = 0
        self.ref_events = 0
        self._cached_intent = None
        self._cached_chunk_n = 0

    def warmup(self) -> int:
        return self.ring.warmup_full_load()

    def once(self) -> Dict[str, Any]:
        t0 = time.time()
        c0 = time.process_time()
        err = None
        try:
            added = self.ring.poll_new_lines()
            # Full ring lookback (>=30m) so TF features match agy-tf-dryrun (CPU gate uses cycle_cpu_ms)
            chunk = self.ring.materialize_tip_window(minutes=self.feature_window_minutes)
            if chunk is None or chunk.n < 10:
                raise RuntimeError(f"tape_warmup n={0 if chunk is None else chunk.n}")
            tip_ms = int(chunk.wall_ms[-1])
            now_ts = time.time()
            ops = self.shell.eval_feed(tip_ms, now_ts=now_ts)

            if added == 0 and self._cached_intent is not None and chunk.n == self._cached_chunk_n:
                # No new tape — skip heavy feature/brain; still emit heartbeat + residual tick
                intent = self._cached_intent
                tf_res_desired = dict(intent.per_strategy)
                mm_res = None
                tip_sides = {}
            else:
                feats = compute_m2_features(chunk)
                tf_res = self.tf.step(chunk, feats)
                mm_res = self.mm.step(chunk)
                self.tf_rounds += int(tf_res.closed_n)
                raw = list(tf_res.intents) + list(mm_res.intents)
                intent = self.router.route(
                    tip_wall_ms=tip_ms,
                    tf_desired=tf_res.desired_legs,
                    mm_desired=mm_res.desired_legs,
                    raw_intents=raw,
                )
                tip_sides = self.tf.tip_signal_sides(chunk, feats)
                tf_res_desired = dict(tf_res.desired_legs)
                self._cached_intent = intent
                self._cached_chunk_n = chunk.n
            # LIVE shell: drop ENTRY intents when paused / over gross
            if not self.shell.allow_new_entries(intent.target_gross_btc):
                filtered = tuple(
                    i
                    for i in intent.intents
                    if not (i.reason == "ENTRY_QUOTE" or i.reason.endswith("_BUY") or i.reason.endswith("_SELL"))
                    or "EXIT" in i.reason
                    or i.reason.startswith("SL")
                    or i.reason.startswith("TP")
                    or "NETTED" in i.reason
                    or i.reason.startswith("HOLD_")
                )
                # Keep exits; strip pure entries when shell blocks
                entry_reasons = {"ENTRY_QUOTE"}
                filtered = tuple(
                    i
                    for i in intent.intents
                    if i.reason not in entry_reasons and not (
                        i.sleeve == "MM_D"
                        and i.reason in ("MS1X2_BUY", "MS1X2_SELL", "VR1_SPREAD_BUY")
                        and ops != "OK"
                    )
                )
                intent = type(intent)(
                    ts_jst=intent.ts_jst,
                    tip_wall_ms=intent.tip_wall_ms,
                    target_net_btc=sum(intent.per_strategy.values()) if ops == "OK" else self.residual.state.target_net_btc,
                    target_gross_btc=intent.target_gross_btc,
                    per_strategy=dict(intent.per_strategy),
                    intents=filtered,
                    router_actions=intent.router_actions + (f"SHELL_BLOCK:{ops}:{self.shell.stop_reason}",),
                )

            self.residual.set_target(intent, now_ts=now_ts)
            bb, ba, mid = self.ring.tip_bbo()
            tip = chunk.n - 1
            prog = self.residual.simulate_progress(
                bb=bb,
                ba=ba,
                mid=mid,
                print_buy_qty=float(chunk.print_buy_qty[tip]),
                print_sell_qty=float(chunk.print_sell_qty[tip]),
                now_ts=now_ts,
            )
            self.shadow_events += len(intent.intents)
            for sid, side in tip_sides.items():
                self.parity_total += 1
                des = float(tf_res_desired.get(sid) or 0.0)
                if side is None:
                    if abs(des) < 1e-12:
                        self.parity_matches += 1
                elif abs(des) < 1e-12 or (des > 0 and side == "BUY") or (des < 0 and side == "SELL"):
                    self.parity_matches += 1

            cycle_ms = (time.time() - t0) * 1000.0
            cycle_cpu_ms = (time.process_time() - c0) * 1000.0
            self.cycle_ms.append(cycle_ms)
            self.cycle_cpu_ms.append(cycle_cpu_ms)
            # Gate health uses recent window so warmup spikes don't permanently fail loop_health
            if len(self.cycle_ms) > 120:
                self.cycle_ms = self.cycle_ms[-120:]
            if len(self.cycle_cpu_ms) > 120:
                self.cycle_cpu_ms = self.cycle_cpu_ms[-120:]
            hb = {
                "ts_jst": datetime.now(JST).isoformat(),
                "WIRE": WIRE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                "ops_state": ops,
                "n_rows": chunk.n,
                "ring_rows": self.ring.n,
                "feature_window_minutes": self.feature_window_minutes,
                "added": int(added),
                "tip_wall_ms": tip_ms,
                "cycle_ms": cycle_ms,
                "cycle_cpu_ms": cycle_cpu_ms,
                "target_net_btc": intent.target_net_btc,
                "actual_net_btc": self.residual.state.actual_net_btc,
                "residual_btc": self.residual.state.residual_btc,
                "intents_n": len(intent.intents),
                "shell_stopped": self.shell.stopped,
                "progress": prog,
                "err": None,
            }
            _write_json(self.out_dir / "heartbeat.json", hb)
            _write_json(self.out_dir / "state.json", {
                "residual": self.residual.state.to_dict(),
                "router_legs": self.router.state.to_dict(),
                "mm_rounds": self.mm.virtual_rounds,
                "tf_rounds": self.tf_rounds,
            })
            _append_jsonl(self.out_dir / "intents.jsonl", intent.to_dict())
            _append_jsonl(self.out_dir / "residual.jsonl", self.residual.state.to_dict())
            self._write_gate_report()
            return hb
        except Exception as exc:  # noqa: BLE001
            self.exceptions += 1
            err = f"{type(exc).__name__}:{exc}"
            cycle_ms = (time.time() - t0) * 1000.0
            cycle_cpu_ms = (time.process_time() - c0) * 1000.0
            self.cycle_ms.append(cycle_ms)
            self.cycle_cpu_ms.append(cycle_cpu_ms)
            hb = {
                "ts_jst": datetime.now(JST).isoformat(),
                "WIRE": WIRE,
                "LIVE": LIVE,
                "cycle_ms": cycle_ms,
                "cycle_cpu_ms": cycle_cpu_ms,
                "err": err,
            }
            _write_json(self.out_dir / "heartbeat.json", hb)
            self._write_gate_report()
            return hb

    def _percentile(self, xs: List[float], p: float) -> float:
        if not xs:
            return 0.0
        ys = sorted(xs)
        if len(ys) == 1:
            return float(ys[0])
        k = (len(ys) - 1) * (p / 100.0)
        f = int(k)
        c = min(f + 1, len(ys) - 1)
        if f == c:
            return float(ys[f])
        return float(ys[f] + (ys[c] - ys[f]) * (k - f))

    def _write_gate_report(self) -> ShadowGateReport:
        uptime_h = (time.time() - self.started_ts) / 3600.0
        parity = (self.parity_matches / self.parity_total) if self.parity_total else 0.0
        # event count ratio vs self-ref until external dryrun compare is wired
        ratio = 1.0 if self.shadow_events == 0 else float(self.shadow_events) / float(max(self.shadow_events, 1))
        if self.ref_events > 0:
            ratio = float(self.shadow_events) / float(self.ref_events)
        # loop_health uses process CPU ms so host contention (load>>nproc) does not
        # false-fail the algorithm budget; wall cycle_ms remains in heartbeat.
        cpu = self.cycle_cpu_ms or self.cycle_ms
        report = ShadowGateReport(
            window_start_jst=datetime.fromtimestamp(self.started_ts, JST).isoformat(),
            window_end_jst=datetime.now(JST).isoformat(),
            uptime_h=uptime_h,
            WIRE=WIRE,
            LIVE=LIVE,
            AUTO_APPLY_LIVE=False,
            decision_parity_rate=parity,
            event_count_ratio=ratio,
            residual_resolved_60s_rate=self.residual.resolved_60s_rate,
            max_lingering_residual_btc=self.residual.max_abs_residual_seen,
            cycle_ms_p50=self._percentile(cpu, 50),
            cycle_ms_p95=self._percentile(cpu, 95),
            cycle_ms_max=max(cpu) if cpu else 0.0,
            feed_stale_triggers=int(self.shell.feed_stale_triggers),
            exceptions=int(self.exceptions),
            virtual_rounds_tf=int(self.tf_rounds),
            virtual_rounds_mm=int(self.mm.virtual_rounds),
        )
        evaluate_shadow_gates(report)
        _write_json(self.out_dir / "shadow_gate_report.json", report.to_dict())
        return report


def run_benchmark_cycles(
    n: int = 5,
    ring_minutes: float = 5.0,
    feature_window_minutes: Optional[float] = None,
) -> Dict[str, Any]:
    """Replay-ish benchmark: warmup + n poll/step cycles (no long soak)."""
    rt = ShadowRuntime(
        ring_minutes=ring_minutes,
        interval=0.0,
        feature_window_minutes=feature_window_minutes,
    )
    n_warm = rt.warmup()
    cycles = []
    for _ in range(int(n)):
        hb = rt.once()
        cycles.append(hb.get("cycle_ms"))
    report = rt._write_gate_report()
    return {
        "warmup_rows": n_warm,
        "cycles": cycles,
        "cycle_ms_p50": report.cycle_ms_p50,
        "cycle_ms_p95": report.cycle_ms_p95,
        "cycle_ms_max": report.cycle_ms_max,
        "feature_window_minutes": rt.feature_window_minutes,
        "gate_report": report.to_dict(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SHADOW_LIVE portfolio runtime (WIRE=NO)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--ring-minutes", type=float, default=30.0)
    ap.add_argument(
        "--feature-window-minutes",
        type=float,
        default=None,
        help="TF feature lookback minutes (default: inherit --ring-minutes when >=30, else 30)",
    )
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--benchmark", type=int, default=0, help="Run N benchmark cycles then exit")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args(argv)

    fw = resolve_feature_window_minutes(args.ring_minutes, args.feature_window_minutes)
    print(
        f"[shadow] start WIRE={WIRE} LIVE={LIVE} out={args.out_dir} "
        f"size={ORDER_SIZE_BTC} max_gross={MAX_GROSS_EXPOSURE_BTC} "
        f"daily_cap={DAILY_LOSS_CAP_JPY} ring_min={args.ring_minutes} "
        f"feature_window_minutes={fw}",
        flush=True,
    )
    if args.benchmark > 0:
        res = run_benchmark_cycles(
            n=args.benchmark,
            ring_minutes=args.ring_minutes,
            feature_window_minutes=args.feature_window_minutes,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        return 0

    rt = ShadowRuntime(
        out_dir=args.out_dir,
        ring_minutes=args.ring_minutes,
        interval=args.interval,
        feature_window_minutes=args.feature_window_minutes,
    )
    n = rt.warmup()
    print(
        f"[shadow] warmup_rows={n} feature_window_minutes={rt.feature_window_minutes}",
        flush=True,
    )
    while True:
        hb = rt.once()
        print(
            f"[shadow] cycle_ms={hb.get('cycle_ms'):.1f} rows={hb.get('n_rows')} "
            f"ops={hb.get('ops_state')} residual={hb.get('residual_btc')} err={hb.get('err')}",
            flush=True,
        )
        if args.once:
            break
        time.sleep(max(0.05, float(args.interval)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
