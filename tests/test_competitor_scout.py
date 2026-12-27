"""Tests for Competitor Viral Scout, 2-page rolling cycle, 60d cooldown, and exact-duration render."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import engine.competitor_scout as cs
import main_mod
import telegram_bot as tg_mod


class TestCompetitorScout(unittest.TestCase):
    def test_competitors_json_and_handle_normalization(self):
        cfg_comp = cs.load_competitor_config()
        self.assertIsNotNone(cfg_comp)
        self.assertTrue(cfg_comp["enabled"])
        self.assertEqual(len(cfg_comp["pages"]), 20)
        self.assertEqual(cfg_comp["pages"][0], "ajju_dhanka08")
        self.assertEqual(cfg_comp["pages"][-1], "samajhdarri")

        self.assertEqual(
            cs.normalize_ig_handle("https://www.instagram.com/ajju_dhanka08?cnvx=M3Z1bDA4MDlzMzdn"),
            "ajju_dhanka08",
        )
        self.assertEqual(
            cs.normalize_ig_handle("https://www.instagram.com/_nikhillll____.1422/?dmpr=abc"),
            "_nikhillll____.1422",
        )
        self.assertEqual(cs.normalize_ig_handle("@EvoZenX"), "evozenx")
        self.assertEqual(cs.normalize_ig_handle("https://www.instagram.com/reel/XYZ123/"), "")

    def test_3_tier_scoring_normal_and_million_pages(self):
        cfg_comp = {"outlier_tier1_ratio": 2.5, "outlier_tier2_ratio": 1.2}
        # Normal 25k page with 120k spike
        normal = [
            {"id": "1", "view_count": 24000, "like_count": 900, "comments_count": 10, "media_url": "http://x/1.mp4"},
            {"id": "2", "view_count": 25000, "like_count": 950, "comments_count": 12, "media_url": "http://x/2.mp4"},
            {"id": "3", "view_count": 26000, "like_count": 1000, "comments_count": 15, "media_url": "http://x/3.mp4"},
            {"id": "4", "view_count": 120000, "like_count": 5000, "comments_count": 90, "media_url": "http://x/4.mp4"},
        ]
        ranked_n = cs.score_and_rank_reels(normal, cfg_comp)
        self.assertEqual(ranked_n[0]["id"], "4")
        self.assertEqual(ranked_n[0]["_tier"], 1)

        # Mega 1M page where reels hover 950k-1.5M (no 2.5x outlier, Tier 2 + comment intensity wins)
        mega = [
            {"id": "m1", "view_count": 1000000, "like_count": 40000, "comments_count": 200, "media_url": "http://x/m1.mp4"},
            {"id": "m2", "view_count": 1050000, "like_count": 42000, "comments_count": 250, "media_url": "http://x/m2.mp4"},
            {"id": "m3", "view_count": 1380000, "like_count": 50000, "comments_count": 3200, "media_url": "http://x/m3.mp4"},
            {"id": "m4", "view_count": 950000, "like_count": 35000, "comments_count": 150, "media_url": "http://x/m4.mp4"},
        ]
        ranked_m = cs.score_and_rank_reels(mega, cfg_comp)
        self.assertEqual(ranked_m[0]["id"], "m3")
        self.assertEqual(ranked_m[0]["_tier"], 2)

    def test_quote_fit_and_60_day_cooldown(self):
        cfg_comp = {"min_quote_words": 3, "max_quote_words": 24, "max_quote_chars": 150}
        self.assertEqual(cs.validate_quote_fit("Log yaad tab rakhte hain,", "jab kaam nikalna ho.", cfg_comp), (True, "ok"))
        self.assertFalse(cs.validate_quote_fit("Follow @competitor_page", "for daily quotes", cfg_comp)[0])
        self.assertFalse(cs.validate_quote_fit(" ".join(["word"] * 15), " ".join(["more"] * 12), cfg_comp)[0])

        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            self.assertFalse(cs.is_media_on_cooldown(con, "med_101", cooldown_days=60))
            cs.record_used_quote(con, "page1", "med_101", "Log yaad tab rakhte hain,", "jab unhe matlab ho.")
            con.commit()
            self.assertTrue(cs.is_quote_on_cooldown(con, "med_101", "Different line", "Completely new", cooldown_days=60))
            self.assertTrue(cs.is_quote_on_cooldown(con, "med_999", "Log yaad tab rakhte hain,", "jab unhe matlab ho!", cooldown_days=60))

            # Backdate 61 days -> eligible again!
            old_ts = db_mod._utcnow_iso_minus_days(61)
            con.execute("UPDATE competitor_used_quotes SET used_at=?", (old_ts,))
            con.commit()
            self.assertFalse(cs.is_quote_on_cooldown(con, "med_101", "Log yaad tab rakhte hain,", "jab unhe matlab ho.", cooldown_days=60))
            con.close()

    def test_rolling_two_page_cursor_and_wrap(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            cfg_comp = {
                "enabled": True,
                "quotes_per_page_per_day": 2,
                "pages": ["p1", "p2", "p3"],
            }
            calls = []

            def fake_pick(cfg, db, token, handle, want_count, comp_cfg):
                calls.append((handle, want_count))
                return [
                    {
                        "line1": f"{handle} quote {i} line1",
                        "line2": f"{handle} quote {i} line2",
                        "caption": f"Cap {handle} {i}",
                        "first_comment": "Agree?",
                        "reel_format": "standard",
                        "template_dna": "obsidian_minimal",
                        "tag_type": "DEEP LINE",
                        "_topic": f"@{handle}",
                        "_mood": "dark",
                        "target_duration": 7.5,
                        "competitor_source": f"@{handle}:{i}",
                        "bgm_cache_key": "",
                        "bgm_file": "",
                    }
                    for i in range(want_count)
                ]

            with patch.object(cs, "_pick_from_page", side_effect=fake_pick):
                day1 = cs.collect_day_competitor_quotes({}, con, "tok", 4, cfg_comp=cfg_comp)
                self.assertEqual(len(day1), 4)
                self.assertEqual(calls, [("p1", 2), ("p2", 2)])
                # Cursor advanced 0 -> 2 (Last page p3)
                self.assertEqual(db_mod.kv_get(con, "competitor_page_cursor"), "2")

                calls.clear()
                day2 = cs.collect_day_competitor_quotes({}, con, "tok", 4, cfg_comp=cfg_comp)
                self.assertEqual(len(day2), 4)
                # Last page (p3) wraps cleanly to Page #01 (p1)!
                self.assertEqual(calls, [("p3", 2), ("p1", 2)])
                self.assertEqual(db_mod.kv_get(con, "competitor_page_cursor"), "1")

            status = tg_mod._cmd_competitors(con)
            self.assertIn("Competitor Scout (20 pages)", status)
            con.close()

    def test_cached_bgm_render_uses_exact_duration(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            con.execute(
                "INSERT INTO competitor_bgm_cache(cache_key, bgm_bytes, duration_sec, created_at) VALUES(?,?,?,?)",
                ("comp_k1", b"ID3dummy-mp3-bytes", 13.4, "2026-12-14T10:00:00+00:00"),
            )
            con.execute(
                "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, status, target_duration, bgm_cache_key) "
                "VALUES('2026-12-15', '09:00', 'Line 1', 'Line 2', 'Cap', '2026-12-15T03:30:00+00:00', 'pending', 13.4, 'comp_k1')"
            )
            con.commit()
            row = con.execute("SELECT * FROM reels WHERE bgm_cache_key='comp_k1'").fetchone()

            captured = {}

            def fake_render(line1, line2, mp4, **kwargs):
                captured.update(kwargs)
                return mp4, kwargs["bgm_path"]

            with patch.object(main_mod.mr_mod, "render_full_reel", side_effect=fake_render):
                mp4_out, used = main_mod.render_reel(row, td, db=con)
                self.assertTrue(captured["bgm_path"].endswith("comp_k1.mp3"))
                self.assertTrue(os.path.exists(captured["bgm_path"]))
                self.assertEqual(captured["target_duration"], 13.4)
                self.assertEqual(captured["custom_bgm_start_sec"], 0.0)
                self.assertEqual(used, "comp_k1.mp3")

            # Prune keeps pending row BGM, deletes once done
            db_mod.prune(con, retention_days=120)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM competitor_bgm_cache").fetchone()[0], 1)
            con.execute("UPDATE reels SET status='done' WHERE bgm_cache_key='comp_k1'")
            con.commit()
            db_mod.prune(con, retention_days=120)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM competitor_bgm_cache").fetchone()[0], 0)
            con.close()

    def test_quality_filters_tier_priority_and_wrap_no_truncation(self):
        cfg_comp = {"min_quote_words": 5, "max_quote_words": 22, "max_quote_chars": 135, "outlier_tier1_ratio": 2.5, "outlier_tier2_ratio": 1.2}
        # Reject profanity, meme captions, and tiny fragments; allow punctuation-cleaned Hindi/Hinglish quotes
        self.assertFalse(cs.validate_quote_fit("Only my mother", "shut the fuck up!", cfg_comp)[0])
        self.assertFalse(cs.validate_quote_fit("Peak from marvel", "with wink emoji", cfg_comp)[0])
        self.assertFalse(cs.validate_quote_fit("Apne experience se", "bolta hu", cfg_comp)[0])
        self.assertEqual(cs.clean_quote_punctuation("~Lala waqt aane do..!!"), "Lala waqt aane do..!")
        self.assertTrue(cs.validate_quote_fit("~Waqt sabka aata hai,", "bas khamoshi se mehnat jari rakho.", cfg_comp)[0])

        # Tier-1 outlier (even without media_url) must outrank Tier-3 flops that happen to have media_url
        mixed = [
            {"id": "low_media", "view_count": 20000, "like_count": 800, "comments_count": 5, "media_url": "http://x/low.mp4"},
            {"id": "med_media", "view_count": 24000, "like_count": 900, "comments_count": 8, "media_url": "http://x/med.mp4"},
            {"id": "base", "view_count": 22000, "like_count": 850, "comments_count": 6, "media_url": "http://x/base.mp4"},
            {"id": "viral_tier1", "view_count": 280000, "like_count": 18000, "comments_count": 400, "media_url": ""},
        ]
        ranked = cs.score_and_rank_reels(mixed, cfg_comp)
        self.assertEqual(ranked[0]["id"], "viral_tier1")
        self.assertEqual(ranked[0]["_tier"], 1)

        # Typography wrap_line with max_lines=None must preserve every single word of a 22-word quote
        from engine.typography import wrap_line, MAX_TEXT_W, FONT_BOLD, font_cached
        long_line = "baad jel aur bel ki chinta main bilkul bhi nahi karta hoon samjhe"
        lines = wrap_line("", long_line, 44, MAX_TEXT_W, font_path=FONT_BOLD, max_lines=None)
        joined = " ".join(b for _, b in lines)
        self.assertEqual(joined, long_line)
        self.assertIsNotNone(font_cached(FONT_BOLD, 44))

        # Queue sanitizer caps future days at max_per_day and removes off-niche pending entries
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "q.db"))
            for idx, (s, l1, l2) in enumerate([
                ("09:00", "Waqt sabka aata hai,", "bas khamoshi se mehnat jari rakho."),
                ("13:00", "Logon ki baatein dil par mat lo,", "apne kaam se jawab do."),
                ("18:00", "Bhid mein chalne wale nahi,", "akela chalne wale itihaas likhte hain."),
                ("21:00", "Peak from marvel", "short"),
                ("21:30", "Har khamoshi kamzori nahi hoti,", "kuch toofan se pehle ki shanti hoti hai."),
                ("22:00", "Kamzor log badla lete hain,", "mazboot log aage badh jaate hain."),
            ]):
                con.execute(
                    "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, status) "
                    "VALUES('2099-01-01', ?, ?, ?, 'C', '2099-01-01T10:00:00+00:00', 'pending')",
                    (s, l1, l2),
                )
            con.commit()
            removed = main_mod._sanitize_pending_queue(con, cfg_comp, max_per_day=4)
            self.assertGreaterEqual(removed, 2)
            rem = con.execute("SELECT COUNT(*) FROM reels WHERE day='2099-01-01'").fetchone()[0]
            self.assertEqual(rem, 4)
            con.close()


if __name__ == "__main__":
    unittest.main()
