import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update_catalogs as u


def show(number, imdb=None):
    return {"id": number, "name": "x", "poster_path": "/p.jpg", "external_ids": {"imdb_id": imdb}}


class ImdbFallbackTest(unittest.TestCase):
    def test_fallback_used_only_when_tmdb_has_no_id(self):
        self.assertEqual(u.to_meta(show(304549))["id"], "tt38818109")
        self.assertEqual(u.to_meta(show(304549, "tt1"))["id"], "tt1")
        self.assertEqual(u.to_meta(show(1))["id"], "tmdb:1")


if __name__ == "__main__":
    unittest.main()
