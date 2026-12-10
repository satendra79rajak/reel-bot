"""Phase 4 tests: publishers package, circuit breakers, metadata adaptation, PDF & compilation."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import main_mod as mm
from publishers import ALL_PUBLISHERS, CircuitBreaker, PlatformAdapter, export_linkedin_carousel_pdf


class TestPhase4Syndication(unittest.TestCase):
    def test_platform_adapter_native_formats(self):
        row = {"line1": "🗿 Khamoshi kamzori nahi hoti,", "line2": "ye taqat ki pehchan hai.", "topic": "Stoicism", "caption": "#reelsindia"}
        cfg = {"brand_handle": "@lensbysatendra"}
        yt = PlatformAdapter.adapt(row, cfg, "youtube")
        self.assertIn("#Shorts", yt["title"])
        self.assertLessEqual(len(yt["title"]), 95)

        th = PlatformAdapter.adapt(row, cfg, "threads")
        self.assertNotIn("#reelsindia", th["text"])

        fb = PlatformAdapter.adapt(row, cfg, "facebook")
        self.assertIn("Comment", fb["description"])

        pi = PlatformAdapter.adapt(row, cfg, "pinterest")
        self.assertIn("Stoicism", pi["title"])

        li = PlatformAdapter.adapt(row, cfg, "linkedin")
        self.assertIn("Mindset", li["title"])

    def test_independent_circuit_breakers(self):
        cb = CircuitBreaker("youtube_test", max_failures=2, cooldown_sec=60)
        self.assertFalse(cb.is_open())
        cb.record_failure("quota exceeded")
        self.assertFalse(cb.is_open())
        cb.record_failure("quota exceeded")
        self.assertTrue(cb.is_open())
        cb.record_success()
        self.assertFalse(cb.is_open())

    def test_unconfigured_publishers_skip_gracefully(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            for name, pub in ALL_PUBLISHERS.items():
                res = pub.publish({"line1": "A", "line2": "B"}, "", {}, db=con)
                self.assertTrue(res.get("skipped"), f"{name} should skip cleanly when unconfigured")
            self.assertEqual(mm.syndicate_cross_platform({}, con, dry=False), 0)
            con.close()

    def test_linkedin_carousel_pdf_export(self):
        with tempfile.TemporaryDirectory() as td:
            out_pdf = os.path.join(td, "deck.pdf")
            res = export_linkedin_carousel_pdf(
                [
                    {"line1": "Rule one", "line2": "Stay consistent daily.", "mood": "dark"},
                    {"line1": "Rule two", "line2": "Silence beats noise.", "mood": "motivation"},
                ],
                out_pdf,
            )
            self.assertEqual(res, out_pdf)
            self.assertTrue(os.path.exists(out_pdf))
            self.assertGreater(os.path.getsize(out_pdf), 5000)


if __name__ == "__main__":
    unittest.main()
