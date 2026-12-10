#!/usr/bin/env python3
"""HD 1080x1920 Lockscreen Wallpaper Pack Builder from top quotes (Phase 5)."""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import engine.config_loader as cl
import engine.typography as tp


def build_wallpaper_pack(out_dir="dist/wallpapers", db_path=None, limit=10):
    quotes = []
    if db_path and os.path.exists(db_path):
        con = db_mod.open_db(db_path)
        rows = con.execute(
            "SELECT line1, line2, mood FROM reels WHERE status='done' "
            "ORDER BY COALESCE(viral_score_7d, viral_score_24h, views_24h, 0) DESC LIMIT ?",
            (limit,),
        ).fetchall()
        quotes = [dict(r) for r in rows]
        con.close()
    if not quotes and os.path.exists(os.path.join(ROOT, "quotes.json")):
        with open(os.path.join(ROOT, "quotes.json"), "r", encoding="utf-8") as f:
            quotes = json.load(f)[:limit]

    os.makedirs(out_dir, exist_ok=True)
    generated = []
    for i, q in enumerate(quotes, 1):
        out_png = os.path.join(out_dir, f"wallpaper_{i:02d}.png")
        palette = cl.MOOD_PALETTES.get((q.get("mood") or "dark").lower(), cl.MOOD_PALETTES["dark"])
        tp.create_quote_image(
            q.get("line1", ""), q.get("line2", ""), out_png,
            tag_text="WALLPAPER", palette=palette, show_line2=True,
            template_dna="obsidian_minimal",
        )
        generated.append(out_png)
    return generated


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dist/wallpapers")
    ap.add_argument("--db", default=os.path.join(ROOT, "state", "schedule.db"))
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()
    paths = build_wallpaper_pack(out_dir=args.out, db_path=args.db, limit=args.limit)
    print(f"Generated {len(paths)} wallpaper(s) in {args.out}")
