# -*- coding: utf-8 -*-
"""Tape Feature Lab — Stage1 IC + Stage2 strict paper from liveparity 200ms tape.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Does not touch unified-dryrun / feeder / CH_* factory.
experiment_ledger append only on production Stage2 (never --dry-run).
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False

assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

__all__ = ["WIRE", "ENFORCE", "LIVE", "AUTO_APPLY_LIVE"]
