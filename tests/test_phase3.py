"""Phase 3 tests: algorithm scoring, semantic dedup, bandit, autopsy, sweeps & CRM."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.learning as brain
import db as db_mod
import ig_api as ig_mod
import main_mod as mm


class TestPhase3BrainAndAlgo(unittest.TestCase):
    def test_sends_per_reach_scoring(self):
        ns = ig_mod.calc_north_star_breakdown(
            views=10000, likes=500, comments=40, shares=400, saved=200,
            followers_gain=20, reach=8000, completion_pct=115.0,
        )
        self.assertGreater(ns["share_rate"], 4.0)
        self.assertGreater(ns["north_star_score"], 50.0)
        high_share = ig_mod.calc_viral_rate_score(5000, 100, 10, 300, 50, 10, reach=4000, completion_pct=110)
        low_share = ig_mod.calc_viral_rate_score(5000, 800, 10, 5, 50, 10, reach=4000, completion_pct=80)
        self.assertGreater(high_share, low_share)

    def test_semantic_dedup_bandit_and_autopsy(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            brain.index_quote_embedding(con, 1, "Khamoshi ko kamzori mat samajhna,", "waqt aane par jawab milta hai.")
            con.commit()
            self.assertTrue(
                brain.is_semantically_duplicate(
                    con, "Khamoshi ko kamzori mat samajhna", "waqt aane par jawab sabko milta hai", threshold=0.70,
                )
            )
            self.assertFalse(
                brain.is_semantically_duplicate(
                    con, "Paise kamana seekho chupchap", "shor kam aur focus zyada rakho", threshold=0.70,
                )
            )

            brain.update_bandit_arm(con, "21:00", "dark", "lens_viewfinder", 0.95)
            brain.update_bandit_arm(con, "09:00", "sad", "notes_typewriter", 0.15)
            rec = brain.sample_bandit_arm(con, ["21:00", "09:00"], ["dark"], ["lens_viewfinder"])
            self.assertIn(rec["slot"], ("21:00", "09:00"))
            arms = brain.top_bandit_arms(con)
            self.assertEqual(arms[0]["arm_key"], "21:00|dark|lens_viewfinder")

            for i in range(6):
                con.execute(
                    "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, posted_at, status, "
                    "topic, mood, reel_format, template_dna, views_24h, share_rate, completion_pct, viral_score_24h) "
                    "VALUES(?, '21:00', ?, 'khamoshi jeet jaati hai', 'c', '2026-12-05T10:00:00+00:00', "
                    "'2026-12-05T10:01:00+00:00', 'done', 'Stoicism', 'dark', 'standard', 'obsidian_minimal', ?, 3.2, 112.0, ?)",
                    (f"2026-12-0{i + 1}", f"Waqt aane par sab badalta hai {i}", 1000 * (i + 1), 1000 * (i + 1)),
                )
            con.commit()
            aut = brain.run_weekly_autopsy({}, con)
            self.assertIsNotNone(aut)
            self.assertEqual(len(aut["top_5"]), 5)
            self.assertEqual(aut["top_5"][0]["views"], 6000)

            out_json = os.path.join(td, "a.json")
            orig_qb = mm.QUOTES_BACKUP_PATH
            try:
                mm.QUOTES_BACKUP_PATH = os.path.join(td, "qb.json")
                mm.export_analytics_json({"brand_handle": "@lensbysatendra", "timezone": "Asia/Kolkata"}, con, out_path=out_json)
            finally:
                mm.QUOTES_BACKUP_PATH = orig_qb
            with open(out_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertIn("ai_brain_summary", data)
            self.assertIn("upcoming_queue", data)
            con.close()

    def test_vip_sponsor_alert_and_superfan_tracking(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            now_iso = mm._utcnow_iso()
            con.execute(
                "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, posted_at, status, media_id) "
                "VALUES('2026-12-10', '21:00', 'Line 1 test', 'Line 2 test', 'C', ?, ?, 'done', 'm55')",
                (now_iso, now_iso),
            )
            con.commit()
            notifs = []

            def fake_req(method, cfg, token, path, **kw):
                if method == "GET" and path == "m55/comments":
                    return {"data": [{"id": "c_vip", "text": "Hi paid promo collab inquiry?", "username": "agency_lead"}]}
                return {"id": "rep_1"}

            cfg = {"auto_reply_comments": True, "brand_handle": "@lensbysatendra", "ig_access_token": "tok"}
            with patch.object(ig_mod, "ig_request", side_effect=fake_req), \
                 patch.object(ig_mod, "cb_paused", return_value=False), \
                 patch.object(mm.tg_mod, "notify", side_effect=lambda c, t, **k: notifs.append(t)), \
                 patch("time.sleep"):
                mm.auto_reply_comments(cfg, con, dry=False)
            self.assertTrue(any("VIP SPONSOR/COLLAB LEAD" in n for n in notifs))
            sf = con.execute("SELECT comment_count FROM superfans WHERE username='agency_lead'").fetchone()
            self.assertEqual(sf["comment_count"], 1)
            con.close()


if __name__ == "__main__":
    unittest.main()
