# -*- coding: utf-8 -*-
"""Budgeted heterogeneous ComboSpec generator + discover orchestration.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import itertools
import resource
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.research.tape_feature_lab.auto_gen.causal_assert import (
    CausalLeakError,
    assert_causal_spec,
)
from scripts.research.tape_feature_lab.auto_gen.dedup import filter_new_specs
from scripts.research.tape_feature_lab.auto_gen.grammar import (
    ComboSpec,
    Gate,
    SpecGrammarError,
    ensure_hash,
    gates_structure_hash,
    validate_spec,
)
from scripts.research.tape_feature_lab.auto_gen.lifecycle import prune_active_to_cap
from scripts.research.tape_feature_lab.auto_gen.registry import (
    DEFAULT_OUT_DIR,
    DEFAULT_REGISTRY_PATH,
    list_active_specs,
    upsert_specs,
)
from scripts.research.tape_feature_lab.loaders import (
    DEFAULT_TAPE_ROOT,
    concat_chunks,
    iter_tape_chunks,
    wall_ms_cutoff_hours_ago,
)
from scripts.research.tape_feature_lab.queue_io import DEFAULT_BACKLOG
from scripts.research.tape_feature_lab.schema import TapeSchemaError

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
MAX_NEW_SPECS_PER_RUN = 5  # paired with MAX_ACTIVE_AUTO=10 → n_features<=70
RSS_SKIP_MB = 1200.0  # skip discover near MemoryMax 1536M

# Discrete catalog — no fine threshold grids
_GATE_CATALOG: List[Tuple[str, str, float]] = [
    # prim, op, thr
    ("flow_imb_10s", "gt", 0.35),
    ("flow_imb_10s", "lt", -0.35),
    ("flow_imb_60s", "gt", 0.25),
    ("flow_imb_60s", "lt", -0.25),
    ("whale_imb_60s", "gt", 0.40),
    ("print_rate_10s", "gt", 8.0),
    ("vwap_dev_1m", "gt", 10.0),
    ("vwap_dev_1m", "lt", -10.0),
    ("bb_z", "gt", 2.0),
    ("bb_z", "lt", -2.0),
    ("rsi", "gt", 80.0),
    ("rsi", "lt", 20.0),
    ("rvol_60s", "gt", 0.0008),
    ("depth_imb5", "gt", 0.20),
    ("depth_imb5", "lt", -0.20),
    ("depth_bid_d10s", "lt", -1.0),
    ("depth_ask_d10s", "lt", -1.0),
    ("l1_skew", "gt", 0.25),
    ("l1_skew", "lt", -0.25),
    ("spread_bp", "gt", 1.5),
    ("spread_bp", "lt", 0.8),
    ("micro_skew_bp", "abs_gt", 2.0),
    ("hour_sin", "gt", 0.5),
    ("hour_cos", "lt", -0.5),
]

_DIRECTIONS = ("signed", "long", "short")
_COOLDOWNS = (5.0, 10.0)


def _peak_rss_mb() -> float:
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _name_for(gates: Sequence[Gate], direction: str, cooldown_s: float) -> str:
    parts = [f"{g.prim}_{g.op}" for g in gates]
    core = "__".join(parts[:3])
    # no numeric suffix bp/m/@ — grammar bans those patterns on the bare tail;
    # use letter tags for cooldown/direction
    cd_tag = {5.0: "cdA", 10.0: "cdB"}.get(float(cooldown_s), "cdX")
    return f"auto_{core}_{direction}_{cd_tag}"[:96]


def iter_candidate_specs(*, limit: int = 200) -> List[ComboSpec]:
    """Enumerate heterogeneous 2-gate combos from discrete catalog (no ε grids)."""
    from scripts.research.tape_feature_lab.primitives import PRIM_FAMILY

    out: List[ComboSpec] = []
    for (p1, o1, t1), (p2, o2, t2) in itertools.combinations(_GATE_CATALOG, 2):
        if PRIM_FAMILY.get(p1) == PRIM_FAMILY.get(p2):
            continue  # same family → skip
        # skip exact tombstone pair vwap+vol (handled in dedup too)
        fams = {PRIM_FAMILY[p1], PRIM_FAMILY[p2]}
        if fams == {"vwap", "vol"}:
            continue
        for direction in _DIRECTIONS:
            for cd in _COOLDOWNS:
                gates = [Gate(prim=p1, op=o1, thr=t1), Gate(prim=p2, op=o2, thr=t2)]
                name = _name_for(gates, direction, cd)
                spec = ComboSpec(
                    name=name,
                    gates=gates,
                    direction=direction,
                    cooldown_s=cd,
                    origin="auto",
                    status="active",
                )
                try:
                    validate_spec(spec)
                    ensure_hash(spec)
                except SpecGrammarError:
                    continue
                out.append(spec)
                if len(out) >= limit:
                    return out
    return out


def generate_specs(
    *,
    max_new: int = MAX_NEW_SPECS_PER_RUN,
    backlog_path: Path = DEFAULT_BACKLOG,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    scorecard_dir: Path = DEFAULT_OUT_DIR,
) -> Tuple[List[ComboSpec], List[Tuple[ComboSpec, str]]]:
    """Return up to max_new deduped specs + skip list.

    Diversity rule: at most one Spec per gate-structure hash per run
    (direction/cooldown variants of the same gates do not fill the budget).
    """
    max_new = max(0, min(int(max_new), MAX_NEW_SPECS_PER_RUN))
    raw = iter_candidate_specs(limit=800)
    accepted, skipped = filter_new_specs(
        raw,
        backlog_path=backlog_path,
        registry_path=registry_path,
        scorecard_dir=scorecard_dir,
    )
    diverse: List[ComboSpec] = []
    seen_gates: set = set()
    for spec in accepted:
        gh = gates_structure_hash(spec)
        if gh in seen_gates:
            skipped.append((spec, f"gate_structure_dup:{gh}"))
            continue
        seen_gates.add(gh)
        diverse.append(spec)
        if len(diverse) >= max_new:
            break
    return diverse, skipped


def _load_assert_chunk(
    *,
    hours: float = 1.0,
    tape_root: Path = DEFAULT_TAPE_ROOT,
    strict: bool = True,
):
    since = wall_ms_cutoff_hours_ago(hours)
    chunks = list(iter_tape_chunks(tape_root, since_wall_ms=since, strict=strict))
    if not chunks:
        raise FileNotFoundError(f"No tape for causal assert window hours={hours}")
    return concat_chunks(chunks)


def run_discover(
    *,
    max_new_specs: int = MAX_NEW_SPECS_PER_RUN,
    tape_root: Path = DEFAULT_TAPE_ROOT,
    backlog_path: Path = DEFAULT_BACKLOG,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    scorecard_dir: Path = DEFAULT_OUT_DIR,
    assert_hours: float = 1.0,
    strict: bool = True,
    run_id: Optional[str] = None,
    skip_if_rss_mb: float = RSS_SKIP_MB,
) -> Dict[str, Any]:
    """Generate → dedup → causal assert → registry upsert. Never touches LIVE."""
    t0 = datetime.now(JST)
    run_id = run_id or t0.strftime("%Y%m%d_%H%M%S")
    report: Dict[str, Any] = {
        "ts_jst": t0.isoformat(),
        "run_id": run_id,
        "stage": "discover",
        "governance": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
        "max_new_specs": int(max_new_specs),
        "skipped_rss": False,
        "n_generated": 0,
        "n_dedup_skipped": 0,
        "n_causal_pass": 0,
        "n_causal_fail": 0,
        "n_registered": 0,
        "new_names": [],
        "causal_fail_names": [],
        "dedup_reasons_sample": [],
        "peak_rss_mb": _peak_rss_mb(),
        "error": None,
    }

    if _peak_rss_mb() >= float(skip_if_rss_mb):
        report["skipped_rss"] = True
        report["error"] = f"RSS {_peak_rss_mb():.1f}MB >= {skip_if_rss_mb}"
        prune_active_to_cap(registry_path=registry_path)
        return report

    try:
        prune_active_to_cap(registry_path=registry_path)
        accepted, skipped = generate_specs(
            max_new=max_new_specs,
            backlog_path=backlog_path,
            registry_path=registry_path,
            scorecard_dir=scorecard_dir,
        )
        report["n_generated"] = len(accepted) + len(skipped)
        report["n_dedup_skipped"] = len(skipped)
        report["dedup_reasons_sample"] = [r for _, r in skipped[:12]]

        chunk = _load_assert_chunk(
            hours=assert_hours, tape_root=tape_root, strict=strict
        )
        passed: List[ComboSpec] = []
        for spec in accepted:
            spec.created_run_id = run_id
            try:
                assert_causal_spec(spec, chunk)
                passed.append(spec)
            except (CausalLeakError, SpecGrammarError, TapeSchemaError) as exc:
                # tombstone only — do not activate
                dead = ComboSpec.from_dict(spec.to_dict())
                dead.status = "tombstone"
                dead.note = f"causal_fail:{type(exc).__name__}:{exc}"[:180]
                upsert_specs([dead], path=registry_path)
                report["n_causal_fail"] += 1
                report["causal_fail_names"].append(spec.name)
                continue
            except Exception as exc:
                dead = ComboSpec.from_dict(spec.to_dict())
                dead.status = "tombstone"
                dead.note = f"causal_fail:{type(exc).__name__}:{exc}"[:180]
                upsert_specs([dead], path=registry_path)
                report["n_causal_fail"] += 1
                report["causal_fail_names"].append(spec.name)

        report["n_causal_pass"] = len(passed)
        if passed:
            upsert_specs(passed, path=registry_path)
            report["n_registered"] = len(passed)
            report["new_names"] = [s.name for s in passed]
        # Hard-enforce active cap after register (prune-before alone allows cap+max_new).
        report["n_pruned_after"] = prune_active_to_cap(registry_path=registry_path)
        report["n_active_after"] = len(list_active_specs(registry_path))
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    report["peak_rss_mb"] = _peak_rss_mb()
    report["elapsed_sec"] = (datetime.now(JST) - t0).total_seconds()
    return report


__all__ = [
    "MAX_NEW_SPECS_PER_RUN",
    "RSS_SKIP_MB",
    "generate_specs",
    "iter_candidate_specs",
    "run_discover",
    "_peak_rss_mb",
]
