"""CSR-615 — execution lanes. Taker = TF2BP soak. Maker entry = PEG2-B only."""
from __future__ import annotations

SOAK_NEEDLE = "antigravity.quant_pipeline.run_micro_live_soak_csr574"
PEG2B_NEEDLE = "antigravity.quant_pipeline.run_peg2b_live_trial"
TAKER_LANE = "TF2BP_TAKER"
MAKER_LANE = "PEG2B_MAKER"


class LaneViolation(ValueError):
    pass


def assert_taker_market(order_type: str) -> str:
    ot = str(order_type or "").upper()
    if ot != "MARKET":
        raise LaneViolation(f"REFUSE: TF2BP taker lane allows MARKET only, got {order_type}")
    return ot


def assert_maker_entry_limit(order_type: str) -> str:
    ot = str(order_type or "").upper()
    if ot != "LIMIT":
        raise LaneViolation(f"REFUSE: PEG2-B maker entry allows LIMIT only, got {order_type}")
    return ot
