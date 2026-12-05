# -*- coding: utf-8 -*-
"""Persistent claimed OID ledger — blocks late-fill double-count / flip."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Iterable, Set


class ClaimedOidLedger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._oids: Set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                ids = raw.get("claimed_oids") or []
            elif isinstance(raw, list):
                ids = raw
            else:
                ids = []
            self._oids = {str(x) for x in ids if str(x)}
        except Exception:
            self._oids = set()

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"claimed_oids": sorted(self._oids)}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def contains(self, oid: str) -> bool:
        with self._lock:
            return str(oid) in self._oids

    def claim(self, oid: str) -> bool:
        """Return True if newly claimed; False if already seen (duplicate)."""
        oid_s = str(oid or "").strip()
        if not oid_s:
            return False
        with self._lock:
            if oid_s in self._oids:
                return False
            self._oids.add(oid_s)
            self._persist()
            return True

    def claim_many(self, oids: Iterable[str]) -> int:
        n = 0
        for oid in oids:
            if self.claim(oid):
                n += 1
        return n

    def __len__(self) -> int:
        with self._lock:
            return len(self._oids)
