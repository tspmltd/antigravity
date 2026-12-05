#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS queue observe / active-pull kit (WIRE=NO dry-run cancel).

Instruments:
1. Shadow Pull — while a BUY quote rests and ofi flips toxic, record a
   virtual pull (quote kept). Default for MS1 / MS1X2.
2. Active Pull — MS2-only: same toxic rule with safety valves, then real
   dry-run cancel (did_cancel=true, reason=RESTING_OFI_INVERT).
3. Post/Fill features — stamp ofi/wobi at POST and FILL separately.

Safety valves (Active Pull only):
  - Immediate-fill protect: wait <= IMMEDIATE_PROTECT_S → cancel only if
    ofi <= EARLY_EXTREME_OFI (noise ofi in (-0.20, 0] ignored).
  - After protect window: ofi <= SHADOW_PULL_OFI_MAX fires.
  - Entry cooldown after active pull is enforced by the MS2 engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional


SHADOW_PULL_OFI_MAX = 0.0  # toxic when ofi <= 0
IMMEDIATE_PROTECT_S = 2.0
EARLY_EXTREME_OFI = -0.20  # within protect window, only deep toxic cancels
ACTIVE_PULL_COOLDOWN_S = 5.0
RESTING_OFI_INVERT = "RESTING_OFI_INVERT"

KEEP_RESTING = "KEEP_RESTING"
SHADOW_PULL = "SHADOW_PULL"
ACTIVE_PULL = "ACTIVE_PULL"


def _f(m: Dict[str, Any], *keys: str, default: float = 0.0) -> float:
    for k in keys:
        if m.get(k) is not None:
            try:
                return float(m[k])
            except (TypeError, ValueError):
                continue
    return float(default)


def is_resting_toxic(
    *,
    ofi: float,
    wait_s: float,
    ofi_max: float = SHADOW_PULL_OFI_MAX,
    protect_s: float = IMMEDIATE_PROTECT_S,
    early_extreme: float = EARLY_EXTREME_OFI,
    apply_protect: bool = True,
) -> bool:
    """Toxic-flow test with optional immediate-fill protect."""
    if apply_protect and wait_s <= float(protect_s):
        return ofi <= float(early_extreme)
    return ofi <= float(ofi_max)


@dataclass
class QueueEpisode:
    """One resting BUY lifecycle: POST → (shadow/active?) → FILL|CANCEL."""

    working_id: str = ""
    post_ts: float = 0.0
    post_px: float = 0.0
    post_ofi: Optional[float] = None
    post_wobi: Optional[float] = None
    post_spread_bp: Optional[float] = None
    post_adverse_score: Optional[float] = None
    fill_ts: Optional[float] = None
    fill_ofi: Optional[float] = None
    fill_wobi: Optional[float] = None
    fill_spread_bp: Optional[float] = None
    shadow_pulled: bool = False
    shadow_pull_ts: Optional[float] = None
    shadow_pull_ofi: Optional[float] = None
    shadow_pull_wobi: Optional[float] = None
    shadow_pull_wait_s: Optional[float] = None
    shadow_rule: str = ""
    active_pulled: bool = False
    active_pull_reason: str = ""
    outcome: str = "open"  # open | filled | cancelled

    def d_ofi(self) -> Optional[float]:
        if self.post_ofi is None or self.fill_ofi is None:
            return None
        return float(self.fill_ofi) - float(self.post_ofi)

    def d_wobi(self) -> Optional[float]:
        if self.post_wobi is None or self.fill_wobi is None:
            return None
        return float(self.fill_wobi) - float(self.post_wobi)

    def ledger_fields(self) -> Dict[str, Any]:
        d_ofi = self.d_ofi()
        d_wobi = self.d_wobi()
        wait = None
        if self.fill_ts is not None and self.post_ts > 0:
            wait = round(float(self.fill_ts) - float(self.post_ts), 3)
        return {
            "post_ofi": None if self.post_ofi is None else round(float(self.post_ofi), 4),
            "post_wobi": None if self.post_wobi is None else round(float(self.post_wobi), 4),
            "post_spread_bp": (
                None if self.post_spread_bp is None else round(float(self.post_spread_bp), 3)
            ),
            "post_adverse_score": self.post_adverse_score,
            "post_ts": self.post_ts or None,
            "fill_ofi": None if self.fill_ofi is None else round(float(self.fill_ofi), 4),
            "fill_wobi": None if self.fill_wobi is None else round(float(self.fill_wobi), 4),
            "fill_spread_bp": (
                None if self.fill_spread_bp is None else round(float(self.fill_spread_bp), 3)
            ),
            "fill_ts": self.fill_ts,
            "d_ofi": None if d_ofi is None else round(float(d_ofi), 4),
            "d_wobi": None if d_wobi is None else round(float(d_wobi), 4),
            "queue_wait_s": wait,
            "shadow_pulled": bool(self.shadow_pulled),
            "shadow_pull_ts": self.shadow_pull_ts,
            "shadow_pull_ofi": (
                None
                if self.shadow_pull_ofi is None
                else round(float(self.shadow_pull_ofi), 4)
            ),
            "shadow_pull_wobi": (
                None
                if self.shadow_pull_wobi is None
                else round(float(self.shadow_pull_wobi), 4)
            ),
            "shadow_pull_wait_s": self.shadow_pull_wait_s,
            "shadow_rule": self.shadow_rule or None,
            "active_pulled": bool(self.active_pulled),
            "active_pull_reason": self.active_pull_reason or None,
        }


@dataclass
class MsQueueObserve:
    """Queue instrumentation for MS honest lanes.

    active_pull=False (default): observe-only Shadow Pull.
    active_pull=True (MS2): safety-valve Active Pull; caller must cancel.
    """

    lane: str
    shadow_ofi_max: float = SHADOW_PULL_OFI_MAX
    active_pull: bool = False
    immediate_protect_s: float = IMMEDIATE_PROTECT_S
    early_extreme_ofi: float = EARLY_EXTREME_OFI
    append_fn: Optional[Callable[[Any, Dict[str, Any]], None]] = None
    shadow_path: Any = None
    audit_path: Any = None
    iso_fn: Optional[Callable[[], str]] = None
    log_fn: Optional[Callable[[str], None]] = None
    shadow_events: int = 0
    active_pull_events: int = 0
    _ep: Optional[QueueEpisode] = field(default=None, repr=False)
    _last_filled: Optional[QueueEpisode] = field(default=None, repr=False)
    _armed: bool = field(default=False, repr=False)  # already decided this episode

    def _log(self, msg: str) -> None:
        if self.log_fn:
            self.log_fn(msg)

    def _append(self, path: Any, row: Dict[str, Any]) -> None:
        if path is None or self.append_fn is None:
            return
        try:
            self.append_fn(path, row)
        except Exception as exc:
            self._log(f"[{self.lane}] queue_obs append err: {exc}")

    def active(self) -> bool:
        return self._ep is not None and self._ep.outcome == "open"

    def on_post_buy(
        self,
        *,
        now: float,
        px: float,
        working_id: str,
        m: Dict[str, Any],
    ) -> None:
        """Stamp POST-time features. Does not affect quoting."""
        self._ep = QueueEpisode(
            working_id=str(working_id or ""),
            post_ts=float(now),
            post_px=float(px),
            post_ofi=_f(m, "recent_ofi", "ofi"),
            post_wobi=_f(m, "wobi"),
            post_spread_bp=_f(m, "spread_bp"),
            post_adverse_score=(
                None
                if m.get("adverse_score") is None
                else float(m.get("adverse_score"))  # type: ignore[arg-type]
            ),
            outcome="open",
        )
        self._armed = False

    def evaluate_resting_order(
        self, *, now: float, m: Dict[str, Any], quote_side: str
    ) -> str:
        """Decide KEEP_RESTING / SHADOW_PULL / ACTIVE_PULL for resting BUY.

        Side effect: records shadow/active episode once. Does not cancel —
        ACTIVE_PULL means the caller should cancel.
        """
        if str(quote_side).lower() != "buy" or self._ep is None or self._ep.outcome != "open":
            return KEEP_RESTING
        if self._armed:
            return KEEP_RESTING

        ofi = _f(m, "recent_ofi", "ofi")
        wait = max(0.0, float(now) - float(self._ep.post_ts))
        apply_protect = bool(self.active_pull)
        toxic = is_resting_toxic(
            ofi=ofi,
            wait_s=wait,
            ofi_max=float(self.shadow_ofi_max),
            protect_s=float(self.immediate_protect_s),
            early_extreme=float(self.early_extreme_ofi),
            apply_protect=apply_protect,
        )
        if not toxic:
            return KEEP_RESTING

        wobi = _f(m, "wobi")
        decision = ACTIVE_PULL if self.active_pull else SHADOW_PULL
        did_cancel = decision == ACTIVE_PULL
        rule = (
            f"ofi<={self.early_extreme_ofi}@wait<={self.immediate_protect_s}s"
            f"|ofi<={self.shadow_ofi_max}@wait>{self.immediate_protect_s}s"
            if apply_protect
            else f"ofi<={self.shadow_ofi_max}"
        )

        self._ep.shadow_pulled = True
        self._ep.shadow_pull_ts = float(now)
        self._ep.shadow_pull_ofi = ofi
        self._ep.shadow_pull_wobi = wobi
        self._ep.shadow_pull_wait_s = round(wait, 3)
        self._ep.shadow_rule = rule
        if did_cancel:
            self._ep.active_pulled = True
            self._ep.active_pull_reason = RESTING_OFI_INVERT
            self.active_pull_events += 1
        self.shadow_events += 1
        self._armed = True

        row = {
            "event": RESTING_OFI_INVERT if did_cancel else "SHADOW_PULL",
            "ts": self.iso_fn() if self.iso_fn else now,
            "lane": self.lane,
            "wire": "NO",
            "observe_only": not did_cancel,
            "would_cancel": True,
            "did_cancel": did_cancel,
            "decision": decision,
            "reason": RESTING_OFI_INVERT if did_cancel else "SHADOW_PULL",
            "rule": rule,
            "ofi": round(ofi, 4),
            "wobi": round(wobi, 4),
            "post_ofi": self._ep.post_ofi,
            "post_wobi": self._ep.post_wobi,
            "post_px": self._ep.post_px,
            "working_id": self._ep.working_id,
            "wait_s": self._ep.shadow_pull_wait_s,
            "immediate_protect_s": float(self.immediate_protect_s) if apply_protect else None,
            "early_extreme_ofi": float(self.early_extreme_ofi) if apply_protect else None,
        }
        self._append(self.shadow_path, row)
        self._append(self.audit_path, row)
        if did_cancel:
            self._log(
                f"[{self.lane}] ACTIVE_PULL {RESTING_OFI_INVERT} "
                f"ofi={ofi:+.3f} wobi={wobi:+.3f} wait={wait:.1f}s "
                f"(dry-run cancel)"
            )
        else:
            self._log(
                f"[{self.lane}] SHADOW_PULL observe_only "
                f"ofi={ofi:+.3f} wobi={wobi:+.3f} wait={wait:.1f}s "
                f"(quote kept)"
            )
        return decision

    def on_resting_tick(self, *, now: float, m: Dict[str, Any], quote_side: str) -> bool:
        """Compat wrapper: True if a new shadow/active event was recorded."""
        d = self.evaluate_resting_order(now=now, m=m, quote_side=quote_side)
        return d in (SHADOW_PULL, ACTIVE_PULL)

    def on_fill_buy(self, *, now: float, m: Dict[str, Any]) -> Dict[str, Any]:
        """Stamp FILL-time features; freeze episode for later exit ledger."""
        if self._ep is None:
            self._ep = QueueEpisode(post_ts=float(now), outcome="open")
        self._ep.fill_ts = float(now)
        self._ep.fill_ofi = _f(m, "recent_ofi", "ofi")
        self._ep.fill_wobi = _f(m, "wobi")
        self._ep.fill_spread_bp = _f(m, "spread_bp")
        self._ep.outcome = "filled"
        self._last_filled = self._ep
        fields = self._ep.ledger_fields()
        self._ep = None
        self._armed = False
        return fields

    def on_cancel_clear(self, *, why: str = "") -> None:
        """Resting quote gone without fill — drop open episode (optional audit)."""
        if self._ep is None:
            return
        if self._ep.outcome == "open":
            self._ep.outcome = "cancelled"
            if self._ep.shadow_pulled:
                self._append(
                    self.audit_path,
                    {
                        "event": (
                            "ACTIVE_PULL_CANCEL"
                            if self._ep.active_pulled
                            else "SHADOW_PULL_THEN_CANCEL"
                        ),
                        "ts": self.iso_fn() if self.iso_fn else self._ep.post_ts,
                        "lane": self.lane,
                        "observe_only": not bool(self._ep.active_pulled),
                        "did_cancel": bool(self._ep.active_pulled),
                        "cancel_why": why,
                        "shadow_pull_wait_s": self._ep.shadow_pull_wait_s,
                        "post_ofi": self._ep.post_ofi,
                        "shadow_pull_ofi": self._ep.shadow_pull_ofi,
                        "active_pull_reason": self._ep.active_pull_reason or None,
                    },
                )
        self._ep = None
        self._armed = False

    def consume_filled_ledger_fields(self) -> Dict[str, Any]:
        """Attach last filled episode fields to EXIT ledger row (once)."""
        ep = self._last_filled
        self._last_filled = None
        if ep is None:
            return {}
        return ep.ledger_fields()

    def snapshot_stats(self) -> Dict[str, Any]:
        return {
            "shadow_pull_events": int(self.shadow_events),
            "active_pull_events": int(self.active_pull_events),
            "shadow_rule": f"ofi<={self.shadow_ofi_max}",
            "active_pull": bool(self.active_pull),
            "immediate_protect_s": float(self.immediate_protect_s),
            "early_extreme_ofi": float(self.early_extreme_ofi),
            "observe_only": not bool(self.active_pull),
            "wire": "NO",
        }
