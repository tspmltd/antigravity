#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for LiveparityTapeWriter. WIRE=NO."""
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.liveparity.tape_writer import LiveparityTapeWriter


class TestLiveparityTapeWriter(unittest.TestCase):
    def test_interval_and_write(self):
        with tempfile.TemporaryDirectory() as td:
            w = LiveparityTapeWriter(out_dir=Path(td), interval_sec=0.15)
            t0 = time.time()
            self.assertTrue(
                w.maybe_write(
                    t0, bb=1.0, ba=2.0, mid=1.5, spread_bp=1.0, force=True
                )
            )
            self.assertFalse(
                w.maybe_write(t0 + 0.05, bb=1.0, ba=2.0, mid=1.5, spread_bp=1.0)
            )
            self.assertTrue(
                w.maybe_write(t0 + 0.16, bb=1.0, ba=2.0, mid=1.5, spread_bp=1.0)
            )
            w.close()
            files = list(Path(td).rglob("*.jsonl"))
            self.assertGreaterEqual(len(files), 1)
            self.assertGreaterEqual(w.rows_written, 2)

    def test_default_retention_168h_and_override(self):
        from antigravity.quant_pipeline.liveparity import tape_writer as tw

        self.assertEqual(tw.DEFAULT_RETENTION_HOURS, 168)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / tw.OVERRIDE_FILENAME).write_text(
                '{"retention_hours": 200, "max_total_bytes": 123456789}\n',
                encoding="utf-8",
            )
            w = LiveparityTapeWriter(out_dir=root, interval_sec=0.15)
            self.assertEqual(w.retention_hours, 200)
            self.assertEqual(w.max_total_bytes, 123456789)
            w.close()


if __name__ == "__main__":
    unittest.main()
