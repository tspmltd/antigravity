"""CSR-556 early toxicity / arena regime."""
import unittest

from antigravity.quant_pipeline.csr556_early_toxicity_arena_regime import build_lock
from antigravity.quant_pipeline.csr521_dual_stage_early_toxicity import early_toxicity_score


class TestCSR556(unittest.TestCase):
    def test_cf10_all_positive(self):
        lock = build_lock()
        self.assertEqual(lock["primary"]["cf_10s_8windows"]["positive"], "8/8")
        self.assertEqual(lock["broken_model"]["status"], "BROKEN")

    def test_priorities(self):
        p = build_lock()["priorities"]
        self.assertIn("EARLY TOXICITY", p["P0-A"])
        self.assertIn("DEEP INVENTORY", p["P0-B"])

    def test_early_score(self):
        t = early_toxicity_score(
            age_s=10, mae_deteriorating=True, postfill_markout_bad=True,
            adverse_high=True, adverse_valid=True,
        )
        self.assertTrue(t.toxic_candidate)
        self.assertFalse(early_toxicity_score(age_s=10).toxic_candidate)
        # SHADOW_OFF adverse does not add
        s = early_toxicity_score(
            age_s=10, mae_deteriorating=True, adverse_high=True, adverse_valid=False,
        )
        self.assertLess(s.score, 4)


if __name__ == "__main__":
    unittest.main()
