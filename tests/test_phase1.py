"""Unit tests for reel-bot Phase 1 hardening & analytics upgrades."""
import json
import logging
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import ig_api as ig_mod
import main_mod as mm
from logging_setup import SecretRedactingFilter, redact_secrets
from scripts.preflight import run_preflight


class TestPhase1Foundation(unittest.TestCase):
    def test_preflight_passes(self):
        errs = run_preflight(strict_env=False)
        self.assertEqual(errs, [], f"Unexpected preflight errors: {errs}")

    def test_secret_redaction_filter(self):
        old_env = os.environ.get("IG_ACCESS_TOKEN")
        try:
            os.environ["IG_ACCESS_TOKEN"] = "super_secret_token_123456"
            msg = redact_secrets(
                "Error token=super_secret_token_123456 access_token=abcXYZ123 "
                "bot123456:ABCDEFGHIJKLMNOPQRSTUVWX key=AIzaSyDummyKey12345678901234"
            )
            self.assertNotIn("super_secret_token_123456", msg)
            self.assertNotIn("abcXYZ123", msg)
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", msg)
            self.assertNotIn("AIzaSyDummyKey12345678901234", msg)

            rec = logging.LogRecord(
                "reelbot", logging.ERROR, __file__, 1,
                "Failed with %s", ("super_secret_token_123456",), None,
            )
            self.assertTrue(SecretRedactingFilter().filter(rec))
            self.assertNotIn("super_secret_token_123456", rec.args[0])
        finally:
            if old_env is None:
                os.environ.pop("IG_ACCESS_TOKEN", None)
            else:
                os.environ["IG_ACCESS_TOKEN"] = old_env

    def test_db_integrity_migrations_and_corruption_detection(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "schedule.db")
            con = db_mod.open_db(dbp)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(reels)").fetchall()}
            for needed in (
                "reel_follows", "fpv", "follows_live", "follows_24h",
                "word_count", "char_count", "reading_grade",
            ):
                self.assertIn(needed, cols)
            tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertIn("topic_stats", tables)
            con.close()
            db_mod.checkpoint_wal(dbp)
            self.assertTrue(db_mod.verify_sqlite_file(dbp))

            bad = os.path.join(td, "corrupt.db")
            with open(bad, "wb") as f:
                f.write(b"not a valid sqlite database file at all")
            self.assertFalse(db_mod.verify_sqlite_file(bad))
            with self.assertRaises(sqlite3.DatabaseError):
                db_mod.open_db(bad)

    def test_compute_word_stats_and_topic_cooldown(self):
        wc, cc, grade = mm.compute_quote_text_stats("Khamoshi ko kamzori mat samajhna,", "waqt aane par jawab milta hai.")
        self.assertEqual(wc, 11)
        self.assertGreater(cc, 40)
        self.assertGreaterEqual(grade, 1.0)

        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            topics = ["Overthinking", "Boundaries", "Stoicism"]
            # Fresh topic should beat recently-used one
            mm._update_topic_stats(con, "Overthinking")
            con.commit()
            picked = mm._pick_weighted_topic(con, topics)
            self.assertIn(picked, ("Boundaries", "Stoicism"))
            con.close()

    def test_export_analytics_json_includes_goal_template_and_attribution(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            db_mod.kv_set(con, "latest_followers_count", "1500")
            db_mod.kv_set(con, "ig_token_at", "2026-12-01T00:00:00+00:00")
            con.execute(
                "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, posted_at, status, "
                "topic, mood, reel_format, followers_before, views_24h, likes_24h, comments_24h, "
                "viral_score_24h, tracked_24h_at, reel_follows, fpv, word_count, char_count, reading_grade) "
                "VALUES('2026-12-05', '10:30', 'Line one here', 'Line two here', 'Cap', "
                "'2026-12-05T05:00:00+00:00', '2026-12-05T05:01:00+00:00', 'done', "
                "'Overthinking', 'dark', 'standard', 1400, 10000, 500, 20, 9000, "
                "'2026-12-06T05:01:00+00:00', 25, 2.5, 6, 27, 3.2)"
            )
            con.commit()
            mm._refresh_topic_stats_scores(con)
            out_json = os.path.join(td, "analytics_data.json")
            orig_qb = mm.QUOTES_BACKUP_PATH
            try:
                mm.QUOTES_BACKUP_PATH = os.path.join(td, "quotes_backup.json")
                cfg = {"brand_handle": "@lensbysatendra", "telegram_bot_username": "testbot", "timezone": "Asia/Kolkata"}
                mm.export_analytics_json(cfg, con, out_path=out_json)
            finally:
                mm.QUOTES_BACKUP_PATH = orig_qb
            con.close()

            with open(out_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["goal_tracker"]["next_milestone"], 10000)
            self.assertGreater(data["goal_tracker"]["daily_velocity_30d"], 0)
            self.assertEqual(len(data["template_stats"]), 1)
            self.assertEqual(data["template_stats"][0]["format"], "standard")
            self.assertEqual(data["reels"][0]["reel_follows"], 25)
            self.assertEqual(data["reels"][0]["fpv"], 2.5)
            self.assertEqual(data["reels"][0]["word_count"], 6)

    def test_fetch_media_metrics_retry_on_zero_and_follows(self):
        calls = []

        def fake_req(method, cfg, token, path, api_version=None, params=None, **kw):
            calls.append((path, params))
            if path == "m123":
                return {"like_count": 42, "comments_count": 5, "permalink": "https://ig.test/p/1"}
            if path == "m123/insights":
                metric = (params or {}).get("metric")
                if metric == "views":
                    return {"data": [{"name": "views", "values": [{"value": 0}]}]}
                if metric == "plays":
                    return {"data": [{"name": "plays", "values": [{"value": 1200}]}]}
                if metric == "reach,saved,shares":
                    return {"data": [{"name": "reach", "values": [{"value": 950}]}]}
                if metric == "follows":
                    return {"data": [{"name": "follows", "values": [{"value": 7}]}]}
                if metric == "ig_reels_avg_watch_time":
                    return {"data": [{"name": "ig_reels_avg_watch_time", "values": [{"value": 5400}]}]}
            return {"data": []}

        cfg = {"api_version": "v22.0", "_host": "graph.instagram.com"}
        with patch.object(ig_mod, "ig_request", side_effect=fake_req):
            m = ig_mod.fetch_media_metrics(cfg, "tok", "m123")
        self.assertEqual(m["views"], 1200)
        self.assertEqual(m["follows"], 7)
        self.assertEqual(m["avg_watch_time_ms"], 5400)
        self.assertEqual(m["reach"], 950)

    def test_auto_reply_skips_own_first_comment_id(self):
        with tempfile.TemporaryDirectory() as td:
            con = db_mod.open_db(os.path.join(td, "s.db"))
            now_iso = mm._utcnow_iso()
            con.execute(
                "INSERT INTO reels(day, slot, line1, line2, caption, publish_at, posted_at, status, "
                "media_id, first_comment_id) VALUES('2026-12-10', '10:30', 'L1', 'L2', 'C', ?, ?, 'done', 'm99', 'fc_001')",
                (now_iso, now_iso),
            )
            con.commit()
            replies_posted = []

            def fake_req(method, cfg, token, path, **kw):
                if method == "GET" and path == "m99/comments":
                    return {"data": [{"id": "fc_001", "text": "Own pinned question?", "username": "other_alias"}]}
                if method == "POST" and path.endswith("/replies"):
                    replies_posted.append(path)
                return {}

            cfg = {"auto_reply_comments": True, "brand_handle": "@lensbysatendra", "ig_access_token": "tok"}
            with patch.object(ig_mod, "ig_request", side_effect=fake_req), patch.object(ig_mod, "cb_paused", return_value=False):
                n = mm.auto_reply_comments(cfg, con, dry=False)
            self.assertEqual(n, 0)
            self.assertEqual(replies_posted, [])
            con.close()


if __name__ == "__main__":
    unittest.main()
