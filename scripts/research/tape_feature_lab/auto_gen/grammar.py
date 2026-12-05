# -*- coding: utf-8 -*-
"""Heterogeneous combo DSL for auto features. Clone grids hard-banned.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.primitives import PRIM_FAMILY

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ALLOWED_OPS = ("gt", "lt", "abs_gt")
ALLOWED_DIRECTIONS = ("long", "short", "signed")
# Quantize thresholds for structural hash (anti near-clone)
THR_QUANT_BP = 5.0
THR_QUANT_RATIO = 0.05
THR_QUANT_Z = 0.5
_SUFFIX_NUM_RE = re.compile(r"(_\d+bp|_\d+m|@\d+|_\d+s)$", re.I)


@dataclass(frozen=True)
class Gate:
    prim: str
    op: str
    thr: float


def gate_family(g: Gate) -> str:
    return PRIM_FAMILY.get(g.prim, "unknown")


@dataclass
class ComboSpec:
    name: str
    gates: List[Gate]
    direction: str = "signed"
    cooldown_s: float = 5.0
    origin: str = "auto"
    status: str = "active"  # active | rejected | tombstone
    spec_hash: str = ""
    note: str = ""
    # lifecycle counters
    stage1_fail_streak: int = 0
    stage2_fail_streak: int = 0
    stage2_need_more_streak: int = 0
    # key: "feat|profile|horizon" -> streak of consecutive Stage2 PASS
    forward_pass_streaks: Dict[str, int] = field(default_factory=dict)
    promotion_state: str = ""  # "" | CANDIDATE_PROMOTED_FOR_REVIEW
    created_run_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["gates"] = [{"prim": g.prim, "op": g.op, "thr": float(g.thr)} for g in self.gates]
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ComboSpec":
        gates = [
            Gate(prim=str(g["prim"]), op=str(g["op"]), thr=float(g["thr"]))
            for g in (d.get("gates") or [])
        ]
        fps = d.get("forward_pass_streaks") or {}
        return cls(
            name=str(d.get("name") or ""),
            gates=gates,
            direction=str(d.get("direction") or "signed"),
            cooldown_s=float(d.get("cooldown_s") or 5.0),
            origin=str(d.get("origin") or "auto"),
            status=str(d.get("status") or "active"),
            spec_hash=str(d.get("spec_hash") or ""),
            note=str(d.get("note") or ""),
            stage1_fail_streak=int(d.get("stage1_fail_streak") or 0),
            stage2_fail_streak=int(d.get("stage2_fail_streak") or 0),
            stage2_need_more_streak=int(d.get("stage2_need_more_streak") or 0),
            forward_pass_streaks={str(k): int(v) for k, v in dict(fps).items()},
            promotion_state=str(d.get("promotion_state") or ""),
            created_run_id=str(d.get("created_run_id") or ""),
        )


class SpecGrammarError(ValueError):
    """Raised when a ComboSpec violates heterogeneous / anti-clone rules."""


def _quantize_thr(prim: str, thr: float) -> float:
    fam = PRIM_FAMILY.get(prim, "")
    if fam in ("spread", "vwap") or "bp" in prim or prim in ("micro_skew_bp", "spread_bp", "vwap_dev_1m"):
        return round(float(thr) / THR_QUANT_BP) * THR_QUANT_BP
    if fam == "vol" and prim in ("bb_z", "rvol_60s"):
        return round(float(thr) / THR_QUANT_Z) * THR_QUANT_Z
    if fam == "flow" or fam == "book":
        return round(float(thr) / THR_QUANT_RATIO) * THR_QUANT_RATIO
    return round(float(thr), 3)


def gates_structure_hash(spec: ComboSpec) -> str:
    """Hash of gate structure only (prim/op/quant-thr). Direction/cooldown ignored."""
    parts: List[Tuple[str, str, str, float]] = []
    for g in sorted(spec.gates, key=lambda x: (gate_family(x), x.prim, x.op)):
        parts.append((gate_family(g), g.prim, g.op, _quantize_thr(g.prim, g.thr)))
    raw = json.dumps({"gates": parts}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def structural_hash(spec: ComboSpec) -> str:
    """Full hash including direction/cooldown — used for registry identity."""
    payload = {
        "gates_hash": gates_structure_hash(spec),
        "direction": spec.direction,
        "cooldown_bin": int(round(float(spec.cooldown_s))),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def validate_spec(spec: ComboSpec) -> None:
    """Hard rules: ≥2 distinct families; no unknown prim/op; no suffix-clone names."""
    if not spec.name or not str(spec.name).startswith("auto_"):
        raise SpecGrammarError(f"auto spec name must start with auto_: {spec.name!r}")
    if _SUFFIX_NUM_RE.search(spec.name.replace("auto_", "", 1)):
        # ban auto_foo_15bp / auto_bar@300 style clone naming
        raise SpecGrammarError(f"numeric suffix clone name banned: {spec.name}")
    if spec.direction not in ALLOWED_DIRECTIONS:
        raise SpecGrammarError(f"bad direction: {spec.direction}")
    if len(spec.gates) < 2:
        raise SpecGrammarError("need >=2 gates for heterogeneous combo")
    families = set()
    prims_seen = set()
    for g in spec.gates:
        if g.prim not in PRIM_FAMILY:
            raise SpecGrammarError(f"unknown primitive: {g.prim}")
        if g.op not in ALLOWED_OPS:
            raise SpecGrammarError(f"bad op: {g.op}")
        if g.prim in prims_seen:
            raise SpecGrammarError(f"duplicate prim in gates: {g.prim}")
        prims_seen.add(g.prim)
        families.add(gate_family(g))
    if len(families) < 2:
        raise SpecGrammarError(
            f"heterogeneous required: need >=2 families, got {sorted(families)}"
        )
    # same-family multi-threshold grid ban (already blocked by family count if only one,
    # but also ban two gates from same family even with a third)
    from collections import Counter

    fam_counts = Counter(gate_family(g) for g in spec.gates)
    for fam, c in fam_counts.items():
        if c > 1:
            raise SpecGrammarError(
                f"same-family multi-gate banned (clone grid): family={fam} count={c}"
            )


def _gate_mask(arr: np.ndarray, op: str, thr: float) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if op == "gt":
        return np.isfinite(a) & (a > float(thr))
    if op == "lt":
        return np.isfinite(a) & (a < float(thr))
    if op == "abs_gt":
        return np.isfinite(a) & (np.abs(a) > float(thr))
    raise SpecGrammarError(f"bad op {op}")


def materialize_spec(
    spec: ComboSpec,
    primitives: Mapping[str, np.ndarray],
    wall_ms: np.ndarray,
) -> np.ndarray:
    """Combine gates → signed/long/short event series with cooldown. Idle=0."""
    validate_spec(spec)
    n = len(wall_ms)
    mask = np.ones(n, dtype=bool)
    signed_src: Optional[np.ndarray] = None
    for g in spec.gates:
        if g.prim not in primitives:
            raise SpecGrammarError(f"missing primitive array: {g.prim}")
        arr = np.asarray(primitives[g.prim], dtype=np.float64)
        if len(arr) != n:
            raise SpecGrammarError(f"prim {g.prim} len mismatch")
        mask &= _gate_mask(arr, g.op, g.thr)
        if signed_src is None and gate_family(g) == "flow":
            signed_src = arr
    if signed_src is None:
        # fall back to first gate array for sign
        signed_src = np.asarray(primitives[spec.gates[0].prim], dtype=np.float64)

    raw = np.zeros(n, dtype=np.float64)
    idx = np.where(mask)[0]
    if spec.direction == "long":
        raw[idx] = 1.0
    elif spec.direction == "short":
        raw[idx] = -1.0
    else:
        sgn = np.sign(signed_src)
        for i in idx:
            s = float(sgn[i])
            if s == 0.0 or not np.isfinite(s):
                continue
            raw[i] = s
    return apply_event_cooldown(raw, wall_ms, float(spec.cooldown_s))


def ensure_hash(spec: ComboSpec) -> ComboSpec:
    validate_spec(spec)
    h = structural_hash(spec)
    if not spec.spec_hash:
        spec.spec_hash = h
    return spec


__all__ = [
    "Gate",
    "ComboSpec",
    "SpecGrammarError",
    "validate_spec",
    "gates_structure_hash",
    "structural_hash",
    "materialize_spec",
    "ensure_hash",
    "gate_family",
    "ALLOWED_OPS",
    "ALLOWED_DIRECTIONS",
]
