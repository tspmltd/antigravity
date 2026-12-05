"""CSR-617 Route B4 — cost OBSERVE only. Never Economic PASS. No orders."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from antigravity.quant_pipeline.feeder_board_source import DEFAULT_LATEST, read_feeder_board

AG = Path("/home/azureuser/antigravity")
JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "tf2bp_route_b4_cost.json"
CAPS = AG / "configs" / "live_prep_caps_csr573.json"
PEG2B_STATE = AG / "data" / "mm_research" / "peg2b_live_trial" / "state.json"

TAKER_ONE_WAY_ASSUMPTION_BP = 0.25
MAKER_OFFSET_RATIO = 0.97


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z")


def spread_bp(bid: float, ask: float, mid: float) -> Optional[float]:
    if bid <= 0 or ask <= 0 or mid <= 0 or ask <= bid:
        return None
    return (ask - bid) / mid * 10_000.0


def taker_round_trip_bp(spread: float) -> float:
    """MARKET buy at ask + MARKET sell at bid ≈ full spread."""
    return float(spread)


def maker_entry_inside_bp(spread: float, offset_ratio: float = MAKER_OFFSET_RATIO) -> float:
    """PEG2-B limit sits inside the spread; not zero."""
    return float(spread) * max(0.0, 1.0 - float(offset_ratio))


def observe(*, latest_path: Path = DEFAULT_LATEST, now_ms: Optional[int] = None) -> Dict[str, Any]:
    board = read_feeder_board(latest_path, now_ms=now_ms)
    bid = ask = mid = 0.0
    if board:
        bids = board.get("bids") or []
        asks = board.get("asks") or []
        bid = float((bids[0] or {}).get("price") or 0.0) if bids else 0.0
        ask = float((asks[0] or {}).get("price") or 0.0) if asks else 0.0
        mid = float(board.get("mid_price") or 0.0)
    spr = spread_bp(bid, ask, mid)
    taker_rt = taker_round_trip_bp(spr) if spr is not None else None
    maker_in = maker_entry_inside_bp(spr) if spr is not None else None

    assumed = TAKER_ONE_WAY_ASSUMPTION_BP
    try:
        caps = json.loads(CAPS.read_text(encoding="utf-8"))
        assumed = float((caps.get("strategies") or {}).get("TF2BP_v1", {}).get("cost_bp_one_way_assumption") or assumed)
    except Exception:
        pass

    peg_slip: Optional[float] = None
    try:
        st = json.loads(PEG2B_STATE.read_text(encoding="utf-8"))
        peg_slip = float((st.get("metrics") or st).get("avg_slippage_bp"))
    except Exception:
        pass

    zero_rt = bool(taker_rt is not None and abs(taker_rt) <= 1e-9)
    return {
        "csr": 617,
        "ts_jst": _jst(),
        "phase": "B4_OBSERVE",
        "Economic_PASS": False,
        "round_trip_0bp": False,
        "zero_round_trip_observed": zero_rt,
        "board_ok": board is not None,
        "best_bid": bid or None,
        "best_ask": ask or None,
        "mid": mid or None,
        "spread_bp": spr,
        "taker_round_trip_bp": taker_rt,
        "taker_one_way_assumption_bp": assumed,
        "maker_offset_ratio": MAKER_OFFSET_RATIO,
        "maker_entry_inside_spread_bp": maker_in,
        "peg2b_avg_slippage_bp_ref": peg_slip,
        "orders": 0,
        "note": "measurement only · 0bp is not a pass · do not resume LIVE from this file",
    }


def main() -> int:
    row = observe()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(row, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
