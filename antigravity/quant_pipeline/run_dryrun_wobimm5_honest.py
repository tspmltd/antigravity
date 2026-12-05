#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM5_HONEST — Position-EV MM + Adverse path observe/cut (WIRE=NO).

vs MM4 harvest baseline (CSR-672/673 · CSR-688):
  - Same FILL as MM4: BOARD_IMITATION (same-tick BOARD_TRADE book)
  - INSTANT_HARVEST=False · REST_EXIT_ON_EV_HOLD (EV>0 rest opposite)
  - ev_gone / adverse_cut → HIT_TOUCH
  - AdverseExcursion on fills (mae/mfe/ae_* ledger)
  - Early toxic path (fast MAE / ae_1s) → adverse_fast HIT_TOUCH

CSR-688: drop the wrong "LIVE-like" fill repair (HONEST STRICT / _maybe_fill
bypass) that zeroed closes. Exit economics stay Position-EV; fill parity with MM4.

Not LIVE. Does not modify WOBIMM4_HONEST.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.honest_adverse_kit import (  # noqa: E402
    HonestAdverseKit,
    StrategyProfile,
)
from antigravity.quant_pipeline.run_dryrun_wobimm4 import (  # noqa: E402
    _log,
    build_wobimm4_discord_payload,
)
from antigravity.quant_pipeline.run_dryrun_wobimm4_honest import (  # noqa: E402
    WOBIMM4HonestDryRun,
)
from antigravity.quant_pipeline.wobimm4_policy import (  # noqa: E402
    EXIT,
)

OUT_DIR = AG / "data" / "mm_research" / "wobimm5_honest_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class WOBIMM5HonestDryRun(WOBIMM4HonestDryRun):
    LANE_NAME = "WOBIMM5_HONEST"
    # Inherit FILL_MODEL=BOARD_IMITATION from MM4 (fair A/B on exit policy only).
    INSTANT_HARVEST = False
    REST_EXIT_ON_EV_HOLD = True
    ADVERSE_HIT_TOUCH = True
    STATE_FILE = AG / "data" / "dryrun_wobimm5_honest_state.json"
    PID_FILE = AG / "data" / "dryrun_wobimm5_honest.pid"
    LEDGER_FILE = OUT_DIR / "paired_ledger.jsonl"
    AUDIT_FILE = OUT_DIR / "audit.jsonl"
    STOP_FILE = AG / "data" / "WOBIMM5_HONEST_DRYRUN_STOP.flag"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.ae = HonestAdverseKit(
            lane=self.LANE_NAME,
            save_dir=str(AG / "data"),
            hard_stop_bp=-4.0,
            target_mfe_bp=3.0,
            profile=StrategyProfile.INVENTORY_MM,
            log_fn=_log,
        )
        self.adverse_fast_cuts = 0

    def _ae_track_from_fill(self, side: str, px: float) -> None:
        tape = getattr(self, "_tape", None) or {}
        mid = 0.0
        try:
            bid = float(tape.get("best_bid") or 0.0)
            ask = float(tape.get("best_ask") or 0.0)
            if bid > 0 and ask > 0:
                mid = 0.5 * (bid + ask)
        except Exception:
            mid = float(px)
        spread_bp = float(tape.get("spread_bp") or 0.0)
        self.ae.track_entry(
            px=float(px),
            now=__import__("time").time(),
            side=side.lower(),
            mid=mid if mid > 0 else float(px),
            spread_bp=spread_bp,
            meta={
                "lane": self.LANE_NAME,
                "wire": "NO",
                "wobi": float(tape.get("wobi") or 0.0),
                "ofi": float(tape.get("recent_ofi") or 0.0),
                "spread_bp": spread_bp,
                "research": "mm5_position_ev+adverse_path",
            },
        )

    def _apply_fill(self, side: str, px: float, src: str) -> None:
        pre_net = int(self.net)
        super()._apply_fill(side, px, src)
        # New position from flat → start AE path.
        if pre_net == 0 and self.net != 0:
            self._ae_track_from_fill(side, px)

    def _ae_path_override(
        self, *, snap, now: float, bid: float, ask: float, mid: float
    ) -> Optional[Tuple[str, Optional[str], str]]:
        if self.net == 0:
            return None
        side = "buy" if self.net > 0 else "sell"
        self.ae.on_tick(mid=mid, now=now, bid=bid, ask=ask, side=side)
        toxic, tw = self.ae.path_toxic()
        if not toxic:
            return None
        self.adverse_fast_cuts += 1
        flatten = "SELL" if self.net > 0 else "BUY"
        self._adverse_trigger_bp = float(
            ((mid / self.entry_px) - 1.0) * 1e4
            if self.net > 0 and self.entry_px > 0
            else ((self.entry_px / mid) - 1.0) * 1e4
            if self.entry_px > 0 and mid > 0
            else 0.0
        )
        self._adverse_trigger_ts = float(now)
        return EXIT, flatten, f"adverse_fast ({tw})"

    def _ae_close_path(self, *, exit_px: float, pnl_bp: float, why: str) -> Dict[str, Any]:
        return self.ae.close(exit_px=exit_px, pnl_bp=pnl_bp, reason=why)

    def metrics(self):
        m = super().metrics()
        m["model"] = self.LANE_NAME
        m["instant_harvest"] = False
        m["rest_exit_on_ev_hold"] = True
        m["adverse_hit_touch"] = True
        m["adverse_fast_cuts"] = self.adverse_fast_cuts
        m["fill_model"] = str(getattr(self, "FILL_MODEL", "BOARD_IMITATION"))
        m["note"] = (
            "MM5 Position-EV + AdverseExcursion · BOARD_IMITATION fill(=MM4) · "
            "adverse_fast/ev_gone/adverse HIT_TOUCH · no instant_harvest · "
            "A/B vs MM4 harvest · WIRE=NO"
        )
        return m

    def send_discord_report(self, kind: str = "hourly") -> None:
        import json
        import urllib.request

        from antigravity.quant_pipeline.mm_discord import MM_DISCORD_WEBHOOK_URL

        m = self.metrics()
        payload = build_wobimm4_discord_payload(m, kind)
        payload["username"] = "WOBIMM5_HONEST"
        if payload.get("embeds"):
            payload["embeds"][0]["title"] = str(payload["embeds"][0]["title"]).replace(
                "WOBIMM4", "WOBIMM5"
            )
            payload["embeds"][0]["description"] = (
                "MM5 Position-EV + Adverse path · WIRE=NO · A/B vs MM4 harvest. Not LIVE."
            )
            payload["embeds"][0]["footer"] = {
                "text": f"Antigravity Quants · WOBIMM5_HONEST · {m.get('ts_jst', '')}"
            }
        try:
            req = urllib.request.Request(
                MM_DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(f"[DISCORD] MM5 HONEST {kind} sent (HTTP {resp.status})")
        except Exception as exc:
            _log(f"[DISCORD] Warning: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="WOBIMM5_HONEST paper (WIRE=NO · Position-EV + Adverse · A/B vs MM4)"
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    parser.add_argument("--report-interval", type=float, default=3600.0)
    args = parser.parse_args()
    runner = WOBIMM5HonestDryRun(
        interval_sec=args.interval,
        market_source=args.source,
        report_interval_sec=args.report_interval,
    )

    def _sig(signum, _frame):
        _log(f"signal {signum}")
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
