# -*- coding: utf-8 -*-
"""Pre-register causal leak asserts for auto Specs.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from scripts.research.tape_feature_lab.auto_gen.grammar import ComboSpec, materialize_spec
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.primitives import compute_primitives
from scripts.research.tape_feature_lab.schema import (
    FORBIDDEN_FEATURE_PREFIXES,
    TapeSchemaError,
    assert_no_leak_feature_name,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


class CausalLeakError(ValueError):
    """Feature value at t changed when future rows were masked — leakage."""


def _clone_chunk(chunk: TapeChunk) -> TapeChunk:
    """Shallow structural clone with copied arrays."""
    kwargs = {}
    for f in chunk.__dataclass_fields__:  # type: ignore[attr-defined]
        v = getattr(chunk, f)
        if isinstance(v, np.ndarray):
            kwargs[f] = v.copy()
        else:
            kwargs[f] = v
    return TapeChunk(**kwargs)


def _mask_future(chunk: TapeChunk, t: int, fill: float = np.nan) -> TapeChunk:
    """Overwrite all market arrays at indices t+1: so they cannot affect values[:t+1]."""
    c = _clone_chunk(chunk)
    if t + 1 >= c.n:
        return c
    sl = slice(t + 1, None)
    for name in (
        "mid",
        "bb",
        "ba",
        "bb_sz",
        "ba_sz",
        "spread_bp",
        "micro_skew_bp",
        "bid_depth5",
        "ask_depth5",
        "print_buy_qty",
        "print_sell_qty",
        "print_buy_n",
        "print_sell_n",
    ):
        arr = getattr(c, name)
        arr[sl] = fill if np.isfinite(fill) else np.nan
    for name in (
        "whale_buy_qty",
        "whale_sell_qty",
        "whale_buy_n",
        "whale_sell_n",
        "print_notional",
    ):
        arr = getattr(c, name, None)
        if arr is not None:
            arr[sl] = 0.0 if name.endswith("_n") or "qty" in name or "notional" in name else fill
    # wall_ms left intact (time index identity) — values must still not depend on future mids
    return c


def assert_name_safe(name: str) -> None:
    assert_no_leak_feature_name(name)
    n = name.lower()
    for p in FORBIDDEN_FEATURE_PREFIXES:
        if p in n:  # also reject infix leak tokens
            # allow 'auto_' itself; only forbid known leak tokens as segments
            if p.rstrip("_") and (
                n.startswith(p) or f"_{p.rstrip('_')}_" in f"_{n}_" or n.endswith(f"_{p.rstrip('_')}")
            ):
                raise TapeSchemaError(f"LEAKAGE_DETECTED: '{name}' contains '{p}'")


def assert_causal_spec(
    spec: ComboSpec,
    chunk: TapeChunk,
    *,
    probe_fracs: Sequence[float] = (0.25, 0.5, 0.75),
) -> None:
    """Fail-loud if masking future rows changes values at or before t."""
    assert_name_safe(spec.name)
    if chunk.n < 32:
        raise CausalLeakError("chunk too short for causal assert")

    prims = compute_primitives(chunk)
    base = materialize_spec(spec, prims, chunk.wall_ms)

    for frac in probe_fracs:
        t = int(frac * (chunk.n - 1))
        t = max(0, min(t, chunk.n - 2))
        masked = _mask_future(chunk, t, fill=float("nan"))
        # Replace mid future with constant so rolling ops see junk
        masked.mid[t + 1 :] = masked.mid[t] if t >= 0 else 1.0
        prims_m = compute_primitives(masked)
        alt = materialize_spec(spec, prims_m, masked.wall_ms)
        # Compare inclusive [:t] — also check t itself
        end = t + 1
        a = base[:end]
        b = alt[:end]
        # Treat NaN==NaN
        same = (a == b) | (np.isnan(a) & np.isnan(b))
        if not bool(np.all(same)):
            # find first mismatch
            bad = np.where(~same)[0]
            i0 = int(bad[0]) if len(bad) else -1
            raise CausalLeakError(
                f"spec={spec.name} future-mask changed value at i={i0} "
                f"(probe_t={t} frac={frac}): {a[i0] if i0>=0 else '?'} vs "
                f"{b[i0] if i0>=0 else '?'}"
            )


def intentional_leak_spec() -> ComboSpec:
    """Test helper: Spec that peeks at mid[t+1] via a custom materialize path.

    Not used in production generator. Tests monkeypatch or use assert on a
    hand-built leaky series.
    """
    from scripts.research.tape_feature_lab.auto_gen.grammar import Gate

    return ComboSpec(
        name="auto_intentional_leak_probe",
        gates=[
            Gate(prim="flow_imb_10s", op="gt", thr=0.1),
            Gate(prim="spread_bp", op="gt", thr=0.0),
        ],
        direction="long",
        cooldown_s=2.0,
    )


def assert_series_causal(
    series_fn,
    chunk: TapeChunk,
    *,
    name: str = "probe",
    probe_fracs: Sequence[float] = (0.25, 0.5, 0.75),
) -> None:
    """Generic causal check for an arbitrary series builder(chunk)->ndarray."""
    assert_name_safe(name)
    base = np.asarray(series_fn(chunk), dtype=np.float64)
    for frac in probe_fracs:
        t = int(frac * (chunk.n - 1))
        t = max(0, min(t, chunk.n - 2))
        masked = _mask_future(chunk, t)
        masked.mid[t + 1 :] = 999999.0  # absurd future mid
        alt = np.asarray(series_fn(masked), dtype=np.float64)
        end = t + 1
        a, b = base[:end], alt[:end]
        same = (a == b) | (np.isnan(a) & np.isnan(b))
        if not bool(np.all(same)):
            raise CausalLeakError(f"{name} leaks at frac={frac} t={t}")


__all__ = [
    "CausalLeakError",
    "assert_name_safe",
    "assert_causal_spec",
    "assert_series_causal",
    "intentional_leak_spec",
    "_mask_future",
]
