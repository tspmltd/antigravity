#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS1_S2_EXIT_LEAD — S2 entry + EXIT_LEAD_LONG_V2O3 shadow CF (WIRE=NO).

Baseline EXIT stays EV_HOLD/EV_GONE (real paper orders).
Shadow: while long, V2O3 fire records would-have exit at best bid; no venue order.
Economic_PASS=NO · does not touch Unified / LIVE.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.ms1_exit_lead import (  # noqa: E402
    DEFAULT_FEATURES_PATH,
    SLIP_TAKER_BP,
    ExitLeadLongV2O3,
    help_bp,
    help_bp_slip,
    shadow_long_exit_bp,
    summarize_cf,
)
from antigravity.quant_pipeline.run_dryrun_ms1_entry_s123 import (  # noqa: E402
    MS1S2DryRun,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    calculate_optimal_order_price,
    _append,
    _iso,
    _log,
)

OUT = AG / "data" / "mm_research" / "ms1_s2_exit_lead"
OUT.mkdir(parents=True, exist_ok=True)


class MS1S2ExitLeadDryRun(MS1S2DryRun):
    LANE_NAME = "MS1_S2_EXIT_LEAD"
    ENTRY_SET = "S2"
    ENTRY_POLICY = "ms1_entry_s2_exit_lead_shadow"
    STATE_FILE = AG / "data" / "dryrun_ms1_s2_exit_lead_state.json"
    PID_FILE = AG / "data" / "dryrun_ms1_s2_exit_lead.pid"
    LEDGER_FILE = OUT / "paired_ledger.jsonl"
    AUDIT_FILE = OUT / "audit_events.jsonl"
    SHADOW_FILE = OUT / "shadow_cf.jsonl"
    SCORECARD_FILE = OUT / "cf_scorecard.json"
    STOP_FILE = AG / "data" / "MS1_S2_EXIT_LEAD_DRYRUN_STOP.flag"

    def __init__(self, **kwargs: Any) -> None:
        features_path = Path(
            kwargs.pop("features_path", None) or DEFAULT_FEATURES_PATH
        )
        super().__init__(**kwargs)
        self.lead = ExitLeadLongV2O3.from_json(features_path)
        self.features_path = features_path
        self._open_shadow: Optional[Dict[str, Any]] = None
        self._cf_closed: List[Dict[str, Any]] = []
        self._scorecard_every = 10
        OUT.mkdir(parents=True, exist_ok=True)
        Path(self.LEDGER_FILE).parent.mkdir(parents=True, exist_ok=True)
        _log(
            f"[{self.LANE_NAME}] S2 entry + EXIT_LEAD_LONG_V2O3 shadow CF · "
            f"WIRE=NO · Economic_PASS=NO · features={features_path}"
        )
        _log(f"[{self.LANE_NAME}] V2O3={self.lead.spec.as_dict()}")

    def _levels_to_maps(
        self, depth_bids: List, depth_asks: List
    ) -> None:
        self.lead.update_from_levels(time.time(), depth_bids, depth_asks)

    def _maybe_shadow_fire(
        self,
        now: float,
        m: Dict[str, Any],
        bid: float,
        mid: float,
    ) -> None:
        if not self.wobi3.position_side:
            return
        if self._open_shadow is not None:
            return  # one shadow cut per trade
        fired, why, scores = self.lead.try_fire(now)
        if not fired:
            return
        entry = float(self.wobi3.entry_price or 0.0)
        exit_px = float(bid) if bid > 0 else float(mid)
        sh_bp = shadow_long_exit_bp(entry, exit_px)
        rec = {
            "event": "SHADOW_FIRE",
            "ts": now,
            "ts_iso": _iso(),
            "lane": self.LANE_NAME,
            "spec": self.lead.spec.name,
            "reason": why,
            "scores": scores,
            "entry_px": entry,
            "shadow_exit_px": exit_px,
            "shadow_pnl_bp": round(sh_bp, 4),
            "mid": mid,
            "bid": bid,
            "wobi": float(m.get("wobi") or 0.0),
            "ofi": float(m.get("recent_ofi") or 0.0),
            "closed": False,
            "slip_taker_bp": SLIP_TAKER_BP,
        }
        self._open_shadow = rec
        _append(self.SHADOW_FILE, rec)
        _append(
            self.AUDIT_FILE,
            {"event": "SHADOW_FIRE", "ts": _iso(), "data": rec},
        )
        _log(
            f"[{self.LANE_NAME}] SHADOW_FIRE pnl_if={sh_bp:+.2f}bp "
            f"entry={entry:.0f} bid={exit_px:.0f} · {why}"
        )

    def _close_shadow_cf(self, baseline_pnl_bp: float, exit_tag: str, now: float) -> None:
        if self._open_shadow is None:
            return
        sh = dict(self._open_shadow)
        sh_bp = float(sh.get("shadow_pnl_bp") or 0.0)
        h = help_bp(sh_bp, baseline_pnl_bp)
        hs = help_bp_slip(sh_bp, baseline_pnl_bp)
        sh.update(
            {
                "event": "SHADOW_CF_CLOSE",
                "closed": True,
                "close_ts": now,
                "close_ts_iso": _iso(),
                "baseline_pnl_bp": round(float(baseline_pnl_bp), 4),
                "baseline_exit_tag": exit_tag,
                "help_bp": round(h, 4),
                "help_bp_slip": round(hs, 4),
                "n_fire_total": self.lead.n_fires,
            }
        )
        self._cf_closed.append(sh)
        _append(self.SHADOW_FILE, sh)
        _append(self.AUDIT_FILE, {"event": "SHADOW_CF_CLOSE", "ts": _iso(), "data": sh})
        self._open_shadow = None
        _log(
            f"[{self.LANE_NAME}] CF_CLOSE help={h:+.2f}bp slip={hs:+.2f}bp "
            f"(shadow={sh_bp:+.2f} base={float(baseline_pnl_bp):+.2f})"
        )
        if len(self._cf_closed) % self._scorecard_every == 0 or len(self._cf_closed) == 1:
            self._write_scorecard()

    def _write_scorecard(self) -> None:
        summary = summarize_cf(self._cf_closed)
        summary.update(
            {
                "ts_iso": _iso(),
                "lane": self.LANE_NAME,
                "lead": self.lead.snapshot_stats(),
                "features_path": str(self.features_path),
                "open_shadow": self._open_shadow is not None,
            }
        )
        self.SCORECARD_FILE.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _execute_exit_wobi3(
        self,
        fill_price: float,
        pnl_bp: float,
        pnl_jpy: float,
        reason: str,
        exit_tag: str,
        now: float,
    ) -> None:
        # Close CF against gross trade pnl before fee netting in parent path.
        self._close_shadow_cf(float(pnl_bp), str(exit_tag), now)
        super()._execute_exit_wobi3(fill_price, pnl_bp, pnl_jpy, reason, exit_tag, now)
        self._write_scorecard()

    def _tick_pair_inner(self, snap: Any, now: float) -> None:
        self._last_snap = snap
        m = self._extract_metrics(snap, now)
        from antigravity.quant_pipeline.run_dryrun_ms1_entry_s123 import _flow_from_snap

        td, cr, rr = _flow_from_snap(snap, m)
        m["taker_delta"] = td
        m["cancel_rate"] = cr
        m["refill_rate"] = rr
        if snap is not None:
            m["taker_volume_bid"] = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
            m["taker_volume_ask"] = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        self._last_m = m
        mid = float(getattr(snap, "mid_price", 0.0) or m.get("mid_price") or 0.0)
        bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        depth_bids, depth_asks = self._read_latest_depth()
        self.lead.update_from_levels(now, depth_bids, depth_asks)
        common = self._tf2bp_common(snap, m, now)
        execs = self._poll_execs()
        self._maybe_fill_board(execs, bid, ask, snap, now, m, depth_bids, depth_asks)
        if self.quote_side == "buy" and not self.wobi3.position_side:
            self.queue_obs.on_resting_tick(now=now, m=m, quote_side="buy")

        pre = self.plan_wobi3_pre_tick(snap, now, m, depth_bids, depth_asks)
        if self.wobi3.position_side:
            self._record_gate(m)
            self._maybe_shadow_fire(now, m, bid, mid)
            if pre.get("intent") == "EXIT":
                px, desc = calculate_optimal_order_price(
                    depth_bids, depth_asks, "sell", 5, 0.05, 1.0, mid
                )
                self.pending_exit_tag = str(pre.get("tag") or "EXIT")
                self.pending_exit_reason = str(pre.get("reason") or desc)
                self._post_quote(
                    "sell",
                    px,
                    f"EXIT {self.pending_exit_tag} {self.pending_exit_reason}",
                )
            elif self.quote_side == "sell":
                self._cancel_quote("ev_hold")
            elif self.quote_side == "buy":
                self._cancel_quote("now_long")
            return

        # Flat: drop any stale open shadow (should not happen)
        if self._open_shadow is not None and not self.wobi3.position_side:
            self._open_shadow = None

        if self.quote_side == "sell":
            self._cancel_quote("flat_drop_exit")

        ok, gate_why = self._record_gate(m)
        if ok:
            self._post_bid(m, depth_bids, depth_asks, mid, gate_why, execs)
            return

        res = self.wobi3.on_tick(**common)
        post = self.plan_wobi3_post_tick(res, now, m)
        self._record_gate(m)
        self._maybe_pull_bid(
            m,
            bid,
            str(post.get("intent") or "HOLD"),
            str(post.get("reason") or gate_why),
        )

    def metrics(self) -> Dict[str, Any]:
        m = super().metrics()
        m["model"] = self.LANE_NAME
        m["umbrella"] = "MS1_S2_EXIT_LEAD"
        m["exit_lead"] = self.lead.snapshot_stats()
        m["cf"] = summarize_cf(self._cf_closed)
        m["stack"] = (
            f"{self.LANE_NAME} · S2 entry · baseline EV_GONE · "
            f"shadow={self.lead.spec.name} · WIRE=NO · Economic_PASS=NO"
        )
        return m

    def discord_payload(self, kind: str = "hourly") -> Dict[str, Any]:
        # Keep quiet-ish: still produce payload for ops, mark research lane.
        payload = super().discord_payload(kind)
        payload["username"] = self.LANE_NAME
        if payload.get("embeds"):
            emb = payload["embeds"][0]
            cf = summarize_cf(self._cf_closed)
            emb["title"] = f"[{kind.upper()}] {self.LANE_NAME} · shadow CF"
            emb["description"] = (
                f"**{self.LANE_NAME}** · S2 entry · EXIT_LEAD shadow only\n"
                f"V2O3 fires={self.lead.n_fires} · CF closed={cf.get('n_closed')}\n"
                f"mean_help_slip={cf.get('mean_help_bp_slip')} · "
                f"active_ready={cf.get('active_exit_ready')}\n"
                f"WIRE=NO · Economic_PASS=NO · Unified=IGNORE"
            )
        return payload


def main() -> int:
    ap = argparse.ArgumentParser(
        description="MS1_S2_EXIT_LEAD DryRun (S2 + V2O3 shadow CF · WIRE=NO)"
    )
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--report-interval", type=float, default=3600.0)
    ap.add_argument("--source", type=str, default="shared_feeder")
    ap.add_argument(
        "--features",
        type=str,
        default=str(DEFAULT_FEATURES_PATH),
        help="Path to exit_leading_features.json",
    )
    args = ap.parse_args()
    runner = MS1S2ExitLeadDryRun(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
        features_path=args.features,
    )

    def _sig(signum, _frame):
        _log(f"[{runner.LANE_NAME}] signal {signum}")
        runner._write_scorecard()
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
