"""Physical LIVE API blockade for APEX_MICRO until explicit LIVE GO."""
from __future__ import annotations


class LiveApiBlockedError(RuntimeError):
    pass


def assert_live_blocked(mode: str) -> None:
    if mode != "SHADOW_HONEST":
        raise LiveApiBlockedError(
            f"APEX_MICRO refuses mode={mode!r}. Only SHADOW_HONEST allowed until LIVE GO."
        )


def place_live_order(*_a, **_k):  # noqa: ANN001
    raise LiveApiBlockedError("place_live_order is physically blocked in APEX_MICRO")


def cancel_live_order(*_a, **_k):  # noqa: ANN001
    raise LiveApiBlockedError("cancel_live_order is physically blocked in APEX_MICRO")
