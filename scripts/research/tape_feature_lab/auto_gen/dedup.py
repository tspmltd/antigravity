# -*- coding: utf-8 -*-
"""Dedup auto Specs against Queue, registry, scorecards, tombstone seeds.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, Optional, Set, Tuple

from scripts.research.tape_feature_lab.auto_gen.grammar import (
    ComboSpec,
    gates_structure_hash,
    structural_hash,
)
from scripts.research.tape_feature_lab.auto_gen.registry import (
    DEFAULT_OUT_DIR,
    DEFAULT_REGISTRY_PATH,
    load_specs,
)
from scripts.research.tape_feature_lab.queue_io import DEFAULT_BACKLOG, read_queue

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

# Retired / crowded features — never regenerate structurally similar clones
TOMBSTONE_FEAT_NAMES: Tuple[str, ...] = (
    "overheat_stall_rev_15bp",
    "overheat_stall_rev_25bp",
    "vwap_dev_rev",
    "vwap_overheat_combo",
    "print_imbalance_1s",
    "print_imbalance_3s",
    "volume_dryup",
)

# Structural tombstone seeds (family pairs that mirror retired ideas)
TOMBSTONE_FAMILY_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("vwap", "vol"),  # vwap_overheat / vwap_dev_rev style — keep out of auto regen
)

BLOCK_STATUSES = frozenset({"fail", "rejected", "pass_stage2", "pass_stage1"})


def _families_of(spec: ComboSpec) -> Set[str]:
    from scripts.research.tape_feature_lab.auto_gen.grammar import gate_family

    return {gate_family(g) for g in spec.gates}


def collect_blocked_names(
    *,
    backlog_path: Path = DEFAULT_BACKLOG,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    scorecard_dir: Path = DEFAULT_OUT_DIR,
) -> Set[str]:
    blocked: Set[str] = set(TOMBSTONE_FEAT_NAMES)
    for item in read_queue(backlog_path):
        feat = str(item.feat or "").strip()
        if not feat:
            continue
        if item.status in BLOCK_STATUSES or item.status == "rejected":
            blocked.add(feat)
    for spec in load_specs(registry_path):
        if spec.status in ("rejected", "tombstone"):
            blocked.add(spec.name)
        blocked.add(spec.name)  # any known registry name is taken
    if scorecard_dir.is_dir():
        cards = sorted(scorecard_dir.glob("stage*_scorecard_*.json"))[-24:]
        for path in cards:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            for row in doc.get("results") or []:
                feat = str(row.get("feature") or row.get("feat") or "").strip()
                if feat:
                    blocked.add(feat)
    return blocked


def collect_blocked_hashes(
    *,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
) -> Set[str]:
    """Block both full structural hashes and gate-structure hashes (anti direction/cd clones)."""
    out: Set[str] = set()
    for spec in load_specs(registry_path):
        h = spec.spec_hash or structural_hash(spec)
        out.add(h)
        out.add(gates_structure_hash(spec))
        out.add("gates:" + gates_structure_hash(spec))
    return out


def is_duplicate(
    spec: ComboSpec,
    *,
    blocked_names: Optional[Set[str]] = None,
    blocked_hashes: Optional[Set[str]] = None,
    backlog_path: Path = DEFAULT_BACKLOG,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    scorecard_dir: Path = DEFAULT_OUT_DIR,
) -> Tuple[bool, str]:
    """Return (is_dup, reason)."""
    if blocked_names is None:
        blocked_names = collect_blocked_names(
            backlog_path=backlog_path,
            registry_path=registry_path,
            scorecard_dir=scorecard_dir,
        )
    if blocked_hashes is None:
        blocked_hashes = collect_blocked_hashes(registry_path=registry_path)

    if spec.name in blocked_names:
        return True, f"name_blocked:{spec.name}"
    # strip auto_ prefix compare against hand-written names
    bare = spec.name[5:] if spec.name.startswith("auto_") else spec.name
    if bare in blocked_names:
        return True, f"bare_name_blocked:{bare}"

    h = spec.spec_hash or structural_hash(spec)
    if h in blocked_hashes:
        return True, f"hash_blocked:{h}"
    gh = gates_structure_hash(spec)
    if gh in blocked_hashes or ("gates:" + gh) in blocked_hashes:
        return True, f"gates_hash_blocked:{gh}"

    fams = _families_of(spec)
    for a, b in TOMBSTONE_FAMILY_PAIRS:
        if a in fams and b in fams and len(fams) == 2:
            # exact retired pair only — still allow if a third family present
            return True, f"tombstone_family_pair:{a}+{b}"

    return False, ""


def filter_new_specs(
    specs: Iterable[ComboSpec],
    **kwargs,
) -> Tuple[list, list]:
    """Split into (accepted, skipped_with_reason)."""
    blocked_names = collect_blocked_names(
        backlog_path=kwargs.get("backlog_path", DEFAULT_BACKLOG),
        registry_path=kwargs.get("registry_path", DEFAULT_REGISTRY_PATH),
        scorecard_dir=kwargs.get("scorecard_dir", DEFAULT_OUT_DIR),
    )
    blocked_hashes = collect_blocked_hashes(
        registry_path=kwargs.get("registry_path", DEFAULT_REGISTRY_PATH),
    )
    accepted = []
    skipped = []
    seen_h: Set[str] = set(blocked_hashes)
    for spec in specs:
        h = spec.spec_hash or structural_hash(spec)
        if h in seen_h:
            skipped.append((spec, f"batch_hash:{h}"))
            continue
        dup, reason = is_duplicate(
            spec,
            blocked_names=blocked_names,
            blocked_hashes=blocked_hashes,
        )
        if dup:
            skipped.append((spec, reason))
            continue
        seen_h.add(h)
        accepted.append(spec)
    return accepted, skipped


__all__ = [
    "TOMBSTONE_FEAT_NAMES",
    "TOMBSTONE_FAMILY_PAIRS",
    "collect_blocked_names",
    "collect_blocked_hashes",
    "is_duplicate",
    "filter_new_specs",
]
