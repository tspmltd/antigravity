"""SEVA intercept calibrator — fail-open if table missing."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from antigravity.quant_pipeline.seva_ev_calibrator import SevaEvCalibrator


class TestSevaEvCalibrator(unittest.TestCase):
    def test_missing_file_returns_none(self):
        cal = SevaEvCalibrator("/tmp/does-not-exist-seva-cal.json")
        self.assertFalse(cal.loaded)
        self.assertIsNone(cal.calibrate("TF2BP", -0.43))

    def test_tf2bp_offset(self):
        payload = {
            "slope": 1.0,
            "strategies": {
                "TF2BP": {"offset_bp": 1.7583},
                "SpreadCaptureMM": {"offset_bp": 2.6706},
            },
        }
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(payload, tmp)
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        cal = SevaEvCalibrator(tmp.name)
        self.assertTrue(cal.loaded)
        self.assertAlmostEqual(cal.calibrate("TF2BP", -0.43), 1.3283, places=4)
        self.assertAlmostEqual(cal.calibrate("SpreadCaptureMM", -1.02), 1.6506, places=4)
        self.assertIsNone(cal.calibrate("UMM", 0.9))
        self.assertIsNone(cal.calibrate("TF2BP", None))


if __name__ == "__main__":
    unittest.main()
