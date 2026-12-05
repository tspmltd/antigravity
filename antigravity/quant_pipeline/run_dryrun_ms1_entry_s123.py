#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS1_ENTRY_S123 — S1/S2/S3 entry A/B DryRun (WIRE=NO).

Umbrella name: MS1_ENTRY_S123
Lanes:
  MS1_S1  ofi核
  MS1_S2  ofi ∧ wobi≥|0.20|
  MS1_S3  ofi ∧ taker_delta ∧ refill≥0.10 ∧ cancel≤0.55

BUY-only (D1). EXIT = MS1 EV_HOLD/EV_GONE. Economic_PASS=NO.
Does not touch MS1_WOBI_HONEST / LIVE.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_ms1_wobi_honest import (  # noqa: E402
    MS1WobiHonestDryRun,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    calculate_optimal_order_price,
    _iso,
    _log,
)

REFILL_MIN = 0.10
CANCEL_MAX = 0.55
WOBI_ABS = 0.20

SET_META = {
    "S1": {
        "lane": "MS1_S1",
        "label": "ofi核",
        "rule": "BUY: recent_ofi>0",
    },
    "S2": {
        "lane": "MS1_S2",
        "label": "ofi+wobi",
        "rule": "BUY: ofi>0 ∧ wobi≥0.20",
    },
    "S3": {
        "lane": "MS1_S3",
        "label": "ofi+flow",
        "rule": "BUY: ofi>0 ∧ taker_delta>0 ∧ refill≥0.10 ∧ cancel≤0.55",
    },
}


def _flow_from_snap(snap: Any, m: Dict[str, Any]) -> Tuple[float, float, float]:
    if snap is not None:
        taker_bid = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        taker_ask = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        cancel_rate = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        refill_rate = float(getattr(snap, "refill_rate", 0.0) or 0.0)
    else:
        taker_bid = float(m.get("taker_volume_bid") or 0.0)
        taker_ask = float(m.get("taker_volume_ask") or 0.0)
        cancel_rate = float(m.get("cancel_rate") or 0.0)
        refill_rate = float(m.get("refill_rate") or 0.0)
    return taker_bid - taker_ask, cancel_rate, refill_rate


def fire_set(
    set_id: str,
    *,
    ofi: float,
    wobi: float,
    taker_delta: float,
    cancel_rate: float,
    refill_rate: float,
) -> Tuple[bool, str]:
    """BUY-only S1/S2/S3 fire (D1)."""
    if ofi <= 0.0:
        return False, f"S_FAIL ofi={ofi:+.2f}<=0"
    if set_id == "S1":
        return True, f"S1_OFI (ofi={ofi:+.2f})"
    if set_id == "S2":
        if wobi < WOBI_ABS:
            return False, f"S_FAIL wobi={wobi:+.2f}<{WOBI_ABS}"
        return True, f"S2_OW (ofi={ofi:+.2f} wobi={wobi:+.2f})"
    if set_id == "S3":
        if taker_delta <= 0.0:
            return False, f"S_FAIL taker_delta={taker_delta:+.4f}<=0"
        if refill_rate < REFILL_MIN:
            return False, f"S_FAIL refill={refill_rate:.3f}<{REFILL_MIN}"
        if cancel_rate > CANCEL_MAX:
            return False, f"S_FAIL cancel={cancel_rate:.3f}>{CANCEL_MAX}"
        return True, (
            f"S3_FLOW (ofi={ofi:+.2f} td={taker_delta:+.4f} "
            f"refill={refill_rate:.3f} cancel={cancel_rate:.3f})"
        )
    return False, f"S_FAIL unknown_set={set_id}"


class MS1EntryS123DryRun(MS1WobiHonestDryRun):
    """Parameterized S-set entry on MS1 chassis."""

    ENTRY_SET = "S1"
    ENTRY_POLICY = "ms1_entry_s1"
    LANE_NAME = "MS1_S1"
    STATE_FILE = AG / "data" / "dryrun_ms1_s1_state.json"
    PID_FILE = AG / "data" / "dryrun_ms1_s1.pid"
    LEDGER_FILE = AG / "data" / "mm_research" / "ms1_entry_s123" / "s1" / "paired_ledger.jsonl"
    AUDIT_FILE = AG / "data" / "mm_research" / "ms1_entry_s123" / "s1" / "audit_events.jsonl"
    REPORT_MINUTE = 14

    def __init__(self, **kwargs: Any) -> None:
        meta = SET_META[self.ENTRY_SET]
        Path(self.LEDGER_FILE).parent.mkdir(parents=True, exist_ok=True)
        super().__init__(**kwargs)
        self._last_snap: Any = None
        self.set_label = str(meta["label"])
        self.set_rule = str(meta["rule"])
        _log(
            f"[{self.LANE_NAME}] MS1_ENTRY_S123 · set={self.ENTRY_SET} "
            f"({self.set_label}) · {self.set_rule} · WIRE=NO"
        )

    def _record_gate(self, m: Dict[str, Any]) -> tuple[bool, str]:
        ofi = float(m.get("recent_ofi") or 0.0)
        wobi = float(m.get("wobi") or 0.0)
        taker_delta, cancel_rate, refill_rate = _flow_from_snap(self._last_snap, m)
        m["taker_delta"] = taker_delta
        m["cancel_rate"] = cancel_rate
        m["refill_rate"] = refill_rate
        ok, reason = fire_set(
            self.ENTRY_SET,
            ofi=ofi,
            wobi=wobi,
            taker_delta=taker_delta,
            cancel_rate=cancel_rate,
            refill_rate=refill_rate,
        )
        spread_bp = float(m.get("spread_bp") or 0.0)
        if spread_bp > 2.0 and ok:
            reason = f"{reason} [spread_obs={spread_bp:.1f}bp]"
        self._last_wobi3_verdict = {
            "allowed": ok,
            "reason": reason,
            "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
            "side": "buy",
            "ts": _iso(),
            "spread_bp": spread_bp,
            "spread_gate": "observe_only",
            "entry_set": self.ENTRY_SET,
        }
        return ok, reason

    def _tick_pair_inner(self, snap: Any, now: float) -> None:
        self._last_snap = snap
        m = self._extract_metrics(snap, now)
        # attach feeder flow onto metrics for ledger/gate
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
        common = self._tf2bp_common(snap, m, now)
        execs = self._poll_execs()
        self._maybe_fill_board(execs, bid, ask, snap, now, m, depth_bids, depth_asks)
        if self.quote_side == "buy" and not self.wobi3.position_side:
            self.queue_obs.on_resting_tick(now=now, m=m, quote_side="buy")

        pre = self.plan_wobi3_pre_tick(snap, now, m, depth_bids, depth_asks)
        if self.wobi3.position_side:
            self._record_gate(m)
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

        if self.quote_side == "sell":
            self._cancel_quote("flat_drop_exit")

        # Entry: S-set gate ONLY (ignore plan ENTER bypass for clean A/B).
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
        m["umbrella"] = "MS1_ENTRY_S123"
        m["entry_set"] = self.ENTRY_SET
        m["entry_rule"] = self.set_rule
        lane_blob = m.get("MS1_WOBI_HONEST") or m.get("TF2B_WOBI5") or {}
        m[self.LANE_NAME] = lane_blob
        m["stack"] = (
            f"{self.LANE_NAME} · MS1_ENTRY_S123 · set={self.ENTRY_SET} "
            f"· {self.set_rule} · EXIT=MS1 EV · WIRE=NO · Economic_PASS=NO"
        )
        m["comment"] = (
            f"{self.LANE_NAME} ({self.set_label}): "
            f"1h={((lane_blob.get('stats_1h') or {}).get('pnl_bp') or 0):+.2f}bp "
            f"n={((lane_blob.get('stats_1h') or {}).get('total_trades') or 0)} · "
            f"rule=`{self.set_rule}`"
        )
        return m

    def discord_payload(self, kind: str = "hourly") -> Dict[str, Any]:
        payload = super().discord_payload(kind)
        payload["username"] = self.LANE_NAME
        m = self.metrics()
        lane = m.get(self.LANE_NAME) or {}
        s1h = lane.get("stats_1h") or {}
        title_map = {
            "start": f"🚀 [START] {self.LANE_NAME} · MS1_ENTRY_S123",
            "hourly": f"⏱️ [HOURLY] {self.LANE_NAME} · MS1_ENTRY_S123",
            "final": f"🏁 [FINAL] {self.LANE_NAME} · MS1_ENTRY_S123",
        }
        if payload.get("embeds"):
            emb = payload["embeds"][0]
            emb["title"] = title_map.get(kind, f"[REPORT] {self.LANE_NAME}")
            emb["description"] = (
                f"**{self.LANE_NAME}** · umbrella=`MS1_ENTRY_S123` · "
                f"set=`{self.ENTRY_SET}` ({self.set_label})\n"
                f"rule=`{self.set_rule}`\n"
                f"BUY-only · EXIT=MS1 EV_HOLD/EV_GONE · LIVE_PARITY · "
                f"WIRE=NO · Economic_PASS=NO\n"
                f"1h PnL=`{float(s1h.get('pnl_bp') or 0):+.2f}bp` · "
                f"n=`{int(s1h.get('total_trades') or 0)}`"
            )
            if emb.get("footer"):
                emb["footer"]["text"] = (
                    f"Antigravity Quants · MS1_ENTRY_S123/{self.ENTRY_SET} · "
                    f"{m.get('ts_jst')}"
                )
        return payload

    def send_discord_report(self, kind: str = "hourly") -> None:
        # Parent: TF2B webhook + dryrun multicast
        super().send_discord_report(kind)
        # Also mirror START onto HONEST webhook so the S123 block is visible immediately.
        if kind != "start":
            return
        try:
            from antigravity.quant_pipeline.honest_discord import (
                honest_discord_webhook_url,
            )
            import json
            import urllib.request

            url = honest_discord_webhook_url()
            if not url:
                return
            payload = self.discord_payload(kind)
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(
                    f"[DISCORD] {self.LANE_NAME} START → HONEST "
                    f"(HTTP {resp.status})"
                )
        except Exception as exc:
            _log(f"[DISCORD] {self.LANE_NAME} HONEST start warn: {exc}")


def _make_class(set_id: str) -> type:
    meta = SET_META[set_id]
    lane = meta["lane"]
    slug = set_id.lower()
    out = AG / "data" / "mm_research" / "ms1_entry_s123" / slug
    out.mkdir(parents=True, exist_ok=True)
    return type(
        f"MS1{set_id}DryRun",
        (MS1EntryS123DryRun,),
        {
            "ENTRY_SET": set_id,
            "ENTRY_POLICY": f"ms1_entry_{slug}",
            "LANE_NAME": lane,
            "STATE_FILE": AG / "data" / f"dryrun_ms1_{slug}_state.json",
            "PID_FILE": AG / "data" / f"dryrun_ms1_{slug}.pid",
            "LEDGER_FILE": out / "paired_ledger.jsonl",
            "AUDIT_FILE": out / "audit_events.jsonl",
        },
    )


MS1S1DryRun = _make_class("S1")
MS1S2DryRun = _make_class("S2")
MS1S3DryRun = _make_class("S3")
_CLASS_BY_SET = {"S1": MS1S1DryRun, "S2": MS1S2DryRun, "S3": MS1S3DryRun}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MS1_ENTRY_S123 DryRun (S1/S2/S3 · WIRE=NO)"
    )
    parser.add_argument("--set", choices=("S1", "S2", "S3"), required=True)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    args = parser.parse_args()
    cls = _CLASS_BY_SET[args.set]
    runner = cls(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )

    def _sig(signum, _frame):
        _log(f"[{runner.LANE_NAME}] signal {signum}")
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
