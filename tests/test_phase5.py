"""Phase 5 tests: Command Center UI anchors, telegram web_app_data/boost, ebook & wallpaper scripts."""
import json
import os
import sys
import tempfile
import unittest

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import telegram_bot as tg_mod
from scripts.build_ebook import build_ebook
from scripts.build_wallpaper_pack import build_wallpaper_pack


class TestPhase5CommandCenterAndMonetization(unittest.TestCase):
    def test_telegram_webapp_data_and_boost(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            con.execute(
                "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, status) "
                "VALUES('2026-12-12', '10:30', 'L1', 'L2', 'C', '2026-12-12T05:00:00+00:00', 'pending')"
            )
            con.commit()
            tz = __import__("zoneinfo").ZoneInfo("Asia/Kolkata")
            cfg = {}
            tg_mod._handle_webapp_data(cfg, con, {"data": json.dumps({"action": "toggle_pause"})}, "123", tz)
            self.assertEqual(db_mod.kv_get(con, "paused"), "1")
            tg_mod._handle_webapp_data(cfg, con, {"data": json.dumps({"action": "toggle_pause"})}, "123", tz)
            self.assertEqual(db_mod.kv_get(con, "paused"), "0")
            tg_mod._handle_webapp_data(cfg, con, {"data": json.dumps({"action": "boost_mood", "mood": "motivation"})}, "123", tz)
            self.assertEqual(db_mod.kv_get(con, "manual_mood_boost"), "motivation")
            con.close()

    def test_ebook_and_wallpaper_pack_builders(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "s.db")
            con = db_mod.open_db(dbp)
            for i in range(2):
                con.execute(
                    "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, status, views_24h, mood) "
                    "VALUES(?, '21:00', ?, 'Line two punchline.', 'C', '2026-12-10T10:00:00+00:00', 'done', ?, 'dark')",
                    (f"2026-12-0{i + 1}", f"Silent rule #{i + 1}", 5000 + i * 100),
                )
            con.commit()
            con.close()

            ebook_pdf = os.path.join(td, "ebook.pdf")
            self.assertEqual(build_ebook(out_pdf=ebook_pdf, db_path=dbp, limit=2), ebook_pdf)
            self.assertTrue(os.path.exists(ebook_pdf))
            self.assertGreater(os.path.getsize(ebook_pdf), 5000)

            wp_dir = os.path.join(td, "wps")
            wps = build_wallpaper_pack(out_dir=wp_dir, db_path=dbp, limit=2)
            self.assertEqual(len(wps), 2)
            with Image.open(wps[0]) as im:
                self.assertEqual(im.size, (1080, 1920))

    def test_public_html_pages_exist(self):
        for fname in ("index.html", "media-kit.html", "links.html"):
            self.assertTrue(os.path.exists(os.path.join(ROOT, fname)), f"Missing {fname}")
        with open(os.path.join(ROOT, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        for anchor in ("tabQueue", "tabBrain", "searchQuotesInput", "exportCsvBtn", "cmdPublishNextBtn", "getKPIReels"):
            self.assertIn(anchor, html)


if __name__ == "__main__":
    unittest.main()
