# -*- coding: utf-8 -*-
"""Materialize active auto ComboSpecs into compute_all_features.

Primitives computed once per chunk. Rejected/tombstone specs excluded.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.auto_gen.grammar import materialize_spec
from scripts.research.tape_feature_lab.auto_gen.registry import list_active_specs
from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.primitives import compute_primitives

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


@register_feature("auto_spec_plugin")
def compute_auto_specs(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    specs = list_active_specs()
    if not specs:
        return {}
    prims = compute_primitives(chunk)
    out: Dict[str, np.ndarray] = {}
    for spec in specs:
        if spec.status != "active":
            continue
        try:
            out[spec.name] = materialize_spec(spec, prims, chunk.wall_ms)
        except Exception:
            # Fail soft per-spec so one bad registry row does not kill the lab
            continue
    return out
