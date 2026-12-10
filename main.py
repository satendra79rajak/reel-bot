#!/usr/bin/env python3
"""
main.py  -  @lensbysatendra  Autonomous Reels Growth & Control Engine (v10-autopilot)

Thin CLI entry point. All orchestration logic lives in main_mod.py; config, db,
ig_api, telegram_bot and logging_setup are separate modules (#141 split from the
1,979-line monolith). Backward-compatible: same subcommands (tick, loop, fill,
export, healthcheck, status, check) and all existing env vars/secrets keep working.
"""
import argparse
import os
import shutil
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

import main_mod as mm
import config as cfg_mod
import db as db_mod
import ig_api as ig_api_mod
from logging_setup import logger


def acquire_lock():
    os.makedirs("data", exist_ok=True)
    if os.path.exists(mm.LOCK_PATH) and __import__("time").time() - os.path.getmtime(mm.LOCK_PATH) < 1800:
        return False
    with open(mm.LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))
    return True


def release_lock():
    try:
        os.remove(mm.LOCK_PATH)
    except OSError:
        pass


def cmd_tick(args):
    print(f"main.py {mm.VERSION}")
    from scripts.preflight import run_preflight
    pf_errors = run_preflight(strict_env=False)
    if pf_errors:
        raise RuntimeError("Preflight check failed: " + "; ".join(pf_errors))
    cfg = cfg_mod.load_config()
    # cloudinary_secret only needed for real publishing; dry-run verifies wiring only.
    if not args.dry_run:
        cfg_mod.require(cfg, ["cloudinary_api_secret"])
        cfg_mod.require(cfg, ["ig_access_token", "cloudinary_cloud_name", "cloudinary_api_key"])
    if not acquire_lock():
        print("Dusra tick chal raha hai, skip.")
        return
    try:
        mm.run_tick(cfg, args.quotes, args.dry_run)
    finally:
        release_lock()


def cmd_loop(args):
    print("Loop chalu (har 5 min). Band karne ke liye Ctrl+C.")
    import time
    try:
        while True:
            cmd_tick(argparse.Namespace(quotes=None, dry_run=False))
            time.sleep(300)
    except KeyboardInterrupt:
        print("\nBand.")


def cmd_fill(args):
    cfg = cfg_mod.load_config()
    cfg_mod.require(cfg, ["cloudinary_api_secret"])
    mm._sync_profile_paths(cfg)
    db = db_mod.open_db()
    mm.fill_schedule(cfg, db, args.quotes)
    mm.export_analytics_json(cfg, db)
    db.close()


def cmd_export(args):
    cfg = cfg_mod.load_config()
    mm._sync_profile_paths(cfg)
    db = db_mod.open_db()
    mm.export_analytics_json(cfg, db)
    db.close()


def cmd_healthcheck(args):
    cfg = cfg_mod.load_config()
    mm._sync_profile_paths(cfg)
    mm.state_pull()
    db = db_mod.open_db()
    mm.check_posting_health(cfg, db, dry=False)
    db.close()


def cmd_status(args):
    cfg = cfg_mod.load_config()
    mm._sync_profile_paths(cfg)
    tz = __import__("zoneinfo").ZoneInfo(cfg["timezone"])
    db = db_mod.open_db()
    counts = {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) n FROM reels GROUP BY status")}
    print("Status:", counts or "(khali)", "| Paused:", db_mod.kv_get(db, "paused", "0") == "1")
    for r in db.execute("SELECT * FROM reels WHERE status='pending' ORDER BY publish_at LIMIT 8"):
        print(f"  {mm._fmt_local(r['publish_at'], tz)}  #{r['id']}  {r['line1']} / {r['line2']}")
    db.close()


def cmd_check(args):
    cfg = cfg_mod.load_config()
    cfg_mod.require(cfg, ["ig_access_token", "cloudinary_api_secret"])
    mm._sync_profile_paths(cfg)
    db = db_mod.open_db()
    tok = mm.current_token(cfg, db)
    cfg["_host"] = mm.resolve_host(cfg, db, tok)
    node = "me" if cfg["_host"] == "graph.instagram.com" else (cfg.get("ig_user_id") or "me")
    me = ig_api_mod.ig_request("GET", cfg, tok, node, params={"fields": "id,username"})
    print("Instagram connected:", cfg["_host"], me, "| Followers:", ig_api_mod.fetch_followers_count(cfg, tok))
    latest = db.execute(
        "SELECT id, media_id FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if latest:
        m = ig_api_mod.fetch_media_metrics(cfg, tok, latest["media_id"])
        print(f"Latest reel #{latest['id']} metrics:", m)
    db.close()
    if cfg.get("telegram_bot_token"):
        import telegram_bot as tg
        tg.notify(cfg, "Test: v10-autopilot Telegram Bot + Mini App ready!", attach_btn=True)


def main():
    p = argparse.ArgumentParser(description="Autonomous Instagram reels pipeline (v10-autopilot)")
    sub = p.add_subparsers(dest="cmd")
    t = sub.add_parser("tick"); t.add_argument("--dry-run", action="store_true"); t.add_argument("--quotes")
    t.set_defaults(fn=cmd_tick)
    sub.add_parser("loop").set_defaults(fn=cmd_loop)
    f = sub.add_parser("fill"); f.add_argument("--quotes"); f.set_defaults(fn=cmd_fill)
    sub.add_parser("export").set_defaults(fn=cmd_export)
    sub.add_parser("healthcheck").set_defaults(fn=cmd_healthcheck)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["tick"])
    args.fn(args)


if __name__ == "__main__":
    main()
