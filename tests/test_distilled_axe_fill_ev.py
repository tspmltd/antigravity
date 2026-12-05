"""DistilledAxe p_fill / m_adv / ev_quote — thin cells stay null."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from importlib.machinery import SourceFileLoader


AXE_PY = Path("/home/azureuser/antigravity/data/ml_spine/distilled_axe.py")
PROD_LUT = Path("/home/azureuser/antigravity/data/ml_spine/distilled_axe_lut.json")


def _load_axe(lut_path: str):
    mod = SourceFileLoader("distilled_axe_fill_ev_test", str(AXE_PY)).load_module()
    return mod.DistilledAxe(lut_path)


class TestDistilledAxeFillEv(unittest.TestCase):
    def _lut(self, cells, fill_ev=None):
        payload = {
            "metadata": {
                "fill_ev": fill_ev
                or {
                    "min_n": 30,
                    "shrink_n0": 200,
                    "global_p_fill_bid": 0.40,
                    "global_p_fill_ask": 0.38,
                    "global_m_adv_bid_1s_bp": 0.0,
                    "global_m_adv_ask_1s_bp": 0.0,
                }
            },
            "matrix": cells,
        }
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(payload, tmp)
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        return tmp.name

    def test_thin_cell_stays_null(self):
        path = self._lut(
            {
                "STRONG_BID_TENSION_LOW_NORMAL_MICRO_FAVORABLE": {
                    "expected_drift_1s": 100.0,
                    "fill_n": 10,
                    "p_fill_bid": 0.9,
                    "m_adv_bid_1s_bp": 2.0,
                }
            }
        )
        axe = _load_axe(path)
        out = axe.evaluate(0.45, 0.5, 0.10, 0.3, mid=10_000_000.0, side="BUY")
        self.assertIsNone(out["p_fill"])
        self.assertIsNone(out["m_adv_1s_bp"])
        self.assertIsNone(out["ev_quote_bp"])
        self.assertIsNotNone(out["mu_1s_bp"])

    def test_ev_quote_formula_and_shrink(self):
        path = self._lut(
            {
                "STRONG_BID_TENSION_LOW_NORMAL_MICRO_FAVORABLE": {
                    "expected_drift_1s": 100.0,
                    "fill_n": 200,
                    "p_fill_bid": 0.50,
                    "m_adv_bid_1s_bp": 0.20,
                }
            }
        )
        axe = _load_axe(path)
        # spread 0.5 · |wobi| 0.45 → tension 0.225 → TENSION_LOW
        out = axe.evaluate(0.45, 0.5, 0.10, 0.3, mid=10_000_000.0, capture_bp=1.0, side="BUY")
        # shrink: (200*0.50 + 200*0.40) / 400 = 0.45
        self.assertAlmostEqual(out["p_fill"], 0.45, places=4)
        # shrink m_adv: (200*0.20 + 200*0.0) / 400 = 0.10
        self.assertAlmostEqual(out["m_adv_1s_bp"], 0.10, places=4)
        # ev = 0.45 * (1.0 - 0.10) = 0.405
        self.assertAlmostEqual(out["ev_quote_bp"], 0.405, places=4)
        self.assertNotIn("action", out)
        self.assertNotIn("grade", out)

    def test_sell_uses_ask_fill_stats(self):
        path = self._lut(
            {
                "STRONG_ASK_TENSION_LOW_NORMAL_MICRO_ADVERSE": {
                    "expected_drift_1s": -50.0,
                    "fill_n": 200,
                    "p_fill_bid": 0.10,
                    "p_fill_ask": 0.80,
                    "m_adv_bid_1s_bp": 9.0,
                    "m_adv_ask_1s_bp": 0.0,
                }
            }
        )
        axe = _load_axe(path)
        buy = axe.evaluate(-0.50, 0.5, 0.10, -0.2, mid=10_000_000.0, capture_bp=1.0, side="BUY")
        sell = axe.evaluate(-0.50, 0.5, 0.10, -0.2, mid=10_000_000.0, capture_bp=1.0, side="SELL")
        self.assertLess(buy["p_fill"], sell["p_fill"])

    def test_prod_lut_common_cell_has_fill_numbers(self):
        if not PROD_LUT.exists():
            self.skipTest("prod LUT missing")
        lut = json.loads(PROD_LUT.read_text(encoding="utf-8"))
        if not (lut.get("metadata") or {}).get("fill_ev"):
            self.skipTest("LUT not yet enriched")
        axe = _load_axe(str(PROD_LUT))
        # High-n live-like cell
        out = axe.evaluate(0.40, 2.0, 0.50, 0.3, mid=12_600_000.0, side="BUY")
        self.assertGreaterEqual(out["fill_n"], 30)
        self.assertIsNotNone(out["p_fill"])
        self.assertIsNotNone(out["ev_quote_bp"])
        self.assertGreaterEqual(out["p_fill"], 0.0)
        self.assertLessEqual(out["p_fill"], 1.0)


if __name__ == "__main__":
    unittest.main()
