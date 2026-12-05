"""LIVE ML overlay — DistilledAxe + SEVA gate new risk, never unwind."""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from antigravity.quant_pipeline.live_ml_overlay import (
    LiveMlOverlay,
    LiveMlVerdict,
    axe_against_quote,
    axe_board_against_quote,
    axe_ev_against,
    book_features,
)


class FakeAxe:
    def __init__(self, mu: float):
        self.mu = mu
        self.matrix = {"x": 1}

    def evaluate(self, *args, **kwargs):
        return {
            "mu_1s_bp": self.mu,
            "p_fill": getattr(self, "p_fill", None),
            "m_adv_1s_bp": getattr(self, "m_adv", None),
            "ev_quote_bp": getattr(self, "ev", None),
            "lut_key": "FAKE",
        }


class FakeSeva:
    def __init__(self, ev: float):
        self.models = {"TF2BP": object(), "SpreadCaptureMM": object()}
        self.ev = ev

    def extract_features(self, raw):
        return [0.0], dict(raw)

    def predict_strategy_ev(self, strategy, vec, feat):
        return SimpleNamespace(ev_bp=self.ev)


class FakeCal:
    def __init__(self, offset: float = 0.0, loaded: bool = True):
        self.offset = offset
        self.loaded = loaded

    def calibrate(self, strategy, raw):
        if not self.loaded or raw is None:
            return None
        return round(float(raw) + float(self.offset), 4)


def _ov(axe, seva, cal=None):
    if cal is None:
        cal = FakeCal(0.0)
    return LiveMlOverlay(axe=axe, seva=seva, seva_calibrator=cal)


class TestLiveMlOverlay(unittest.TestCase):
    def test_axe_against_buy_when_mu_down(self):
        self.assertTrue(axe_against_quote("BUY", -0.51))
        self.assertFalse(axe_against_quote("BUY", -0.40))
        self.assertTrue(axe_against_quote("SELL", 0.51))
        self.assertFalse(axe_against_quote("SELL", 0.20))
        self.assertTrue(axe_ev_against(-0.51))
        self.assertFalse(axe_ev_against(-0.40))
        self.assertFalse(axe_ev_against(None))
        self.assertTrue(axe_board_against_quote("BUY", -0.40, ""))
        self.assertTrue(axe_board_against_quote("BUY", 0.10, "STRONG_ASK_TENSION_MID_NORMAL_MICRO_ADVERSE"))
        self.assertFalse(axe_board_against_quote("BUY", 0.10, "WEAK_BID_TENSION_LOW_NORMAL_MICRO_FAVORABLE"))
        self.assertTrue(axe_board_against_quote("SELL", 0.40, ""))
        self.assertFalse(axe_board_against_quote("SELL", 0.10, "WEAK_ASK_TENSION_LOW_NORMAL_MICRO_ADVERSE"))

    def test_unwind_never_blocked(self):
        ov = _ov(FakeAxe(-2.0), FakeSeva(-3.0))
        v = ov.decide(side="BUY", features={}, mid=12_000_000.0, seva_strategy="TF2BP", unwind=True)
        self.assertTrue(v.allow)
        self.assertEqual(v.reason, "unwind_exempt")

    def test_buy_veto_on_axe(self):
        ov = _ov(FakeAxe(-0.80), FakeSeva(1.0))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertFalse(v.allow)
        self.assertIn("axe_mu_against", v.reason)

    def test_buy_veto_on_seva_clearly_negative(self):
        ov = _ov(FakeAxe(0.20), FakeSeva(-0.80), FakeCal(0.0))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertFalse(v.allow)
        self.assertIn("seva_TF2BP_ev", v.reason)

    def test_seva_typical_raw_passes_after_wobi3_offset(self):
        # TF2BP raw −0.43 is the body, not a disaster. offset ≈ WOBI3 EV − raw mean.
        ov = _ov(FakeAxe(0.20), FakeSeva(-0.43), FakeCal(+1.76))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertTrue(v.allow)
        self.assertAlmostEqual(v.seva_ev_raw_bp, -0.43)
        self.assertGreater(v.seva_ev_bp, 1.0)

    def test_seva_fail_open_without_calibrator(self):
        ov = _ov(FakeAxe(0.20), FakeSeva(-3.0), FakeCal(loaded=False))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertTrue(v.allow)
        self.assertIsNone(v.seva_ev_bp)

    def test_buy_veto_on_strong_ask_board(self):
        ov = _ov(FakeAxe(0.20), FakeSeva(1.0))
        v = ov.decide(
            side="BUY",
            features={"wobi": -0.50, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertFalse(v.allow)
        self.assertIn("axe_board_against", v.reason)

    def test_buy_veto_on_axe_ev(self):
        axe = FakeAxe(0.20)
        axe.ev = -0.80
        ov = _ov(axe, FakeSeva(1.0))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertFalse(v.allow)
        self.assertIn("axe_ev_against", v.reason)

    def test_pass_when_both_ok(self):
        ov = _ov(FakeAxe(0.20), FakeSeva(0.40))
        v = ov.decide(
            side="BUY",
            features={"wobi": 0.4, "spread_bp": 1.2},
            mid=12_000_000.0,
            seva_strategy="TF2BP",
        )
        self.assertTrue(v.allow)
        self.assertEqual(v.reason, "ml_pass")

    def test_book_features_reads_wobi_and_depth(self):
        feat = book_features(
            {"wobi": 0.5, "spread_bp": 1.6, "adverse_score": 12.0},
            None,
            [{"price": 1, "size": 0.2}],
            [{"price": 2, "size": 0.1}],
        )
        self.assertEqual(feat["wobi"], 0.5)
        self.assertAlmostEqual(feat["depth_ratio"], 2.0)
        self.assertIn("adverse_score", feat)

    def test_verdict_dict(self):
        v = LiveMlVerdict(allow=True, reason="ml_pass", side="BUY")
        d = v.to_dict()
        self.assertTrue(d["allow"])


if __name__ == "__main__":
    unittest.main()
