# -*- coding: utf-8 -*-
"""Extensible feature plugin registry for tape_feature_lab.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from typing import Callable, Dict, List

import numpy as np

from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_names

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

FeatureFn = Callable[[TapeChunk], Dict[str, np.ndarray]]
_REGISTRY: Dict[str, FeatureFn] = {}
_PLUGINS_LOADED = False


def register_feature(name: str) -> Callable[[FeatureFn], FeatureFn]:
    def deco(fn: FeatureFn) -> FeatureFn:
        key = str(name).strip()
        if not key:
            raise ValueError("feature plugin name empty")
        assert_no_leak_feature_names([key])
        # Idempotent: re-import of the same plugin module is allowed.
        if key in _REGISTRY:
            return fn
        _REGISTRY[key] = fn
        return fn

    return deco


def list_plugins() -> List[str]:
    _ensure_plugins_loaded()
    return sorted(_REGISTRY.keys())


def _ensure_plugins_loaded() -> None:
    global _PLUGINS_LOADED
    if _PLUGINS_LOADED:
        return
    from scripts.research.tape_feature_lab.features import (  # noqa: F401
        auto_spec_plugin,
        book_sweep,
        breakout_flow,
        experience_setups,
        flow_burst,
        flow_prints,
        interaction_skew_spread,
        kansan_asymmetric,
        micro_alpha_v5,
        micro_alpha_v6,
        multi_horizon_vol,
        multi_level_book,
        proverb_setups,
        proverb_v4,
        regime_flow,
        spike_reversion,
        trend_pullback_v2,
    )
    _PLUGINS_LOADED = True


def compute_all_features(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    """Run all registered plugins; merge outputs; leak-guard all keys."""
    _ensure_plugins_loaded()
    out: Dict[str, np.ndarray] = {}
    for plugin_name, fn in sorted(_REGISTRY.items()):
        part = fn(chunk)
        if not isinstance(part, dict):
            raise TypeError(f"Plugin {plugin_name} must return dict[str, ndarray]")
        assert_no_leak_feature_names(list(part.keys()))
        for k, v in part.items():
            if k in out:
                raise ValueError(f"Feature name collision: {k}")
            arr = np.asarray(v, dtype=np.float64)
            if arr.shape[0] != chunk.n:
                raise ValueError(
                    f"Feature {k} length {arr.shape[0]} != chunk.n {chunk.n}"
                )
            out[k] = arr
    return out


__all__ = ["register_feature", "list_plugins", "compute_all_features"]
