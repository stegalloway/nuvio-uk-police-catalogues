import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_catalogs as u
from test_review_queue import FakeTMDB, SHOW


class NoAutoAddTest(unittest.TestCase):
    def test_a_clear_match_seen_on_earlier_days_still_waits_for_approval(self):
        editorial = {"firstAiredWithinYears": 5, "categories": {"on-duty": {}, "police-investigations": {}}}
        signals = {"score": 9, "category": "on-duty", "autoEligible": True}
        before = {"candidates": [{"tmdbId": SHOW["id"], "status": "pending", "observations": 5,
                                  "firstSeen": (u.TODAY - dt.timedelta(days=5)).isoformat(),
                                  "lastSeen": u.TODAY.isoformat()}]}
        original, u.confidence = u.confidence, lambda *a, **k: signals
        try:
            fresh, review, _, _ = u.discover(FakeTMDB(), editorial, before, {}, set())
        finally:
            u.confidence = original
        self.assertEqual(fresh, {"on-duty": [], "police-investigations": []})
        self.assertEqual([c["tmdbId"] for c in review["candidates"]], [SHOW["id"]])
        self.assertTrue(review["candidates"][0]["eligibleForAuto"])


if __name__ == "__main__":
    unittest.main()
