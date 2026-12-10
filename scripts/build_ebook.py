#!/usr/bin/env python3
"""Digital Ebook PDF Generator from top @lensbysatendra quotes (Phase 5)."""
import argparse
import json
import os
import sys
import tempfile
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db as db_mod
import engine.config_loader as cl
import engine.typography as tp


def build_ebook(out_pdf="dist/lensbysatendra_ebook.pdf", db_path=None, limit=25):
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
    if not quotes:
        return None

    pages = []
    with tempfile.TemporaryDirectory() as td:
        for i, q in enumerate(quotes, 1):
            p = os.path.join(td, f"eb_{i}.png")
            palette = cl.MOOD_PALETTES.get((q.get("mood") or "dark").lower(), cl.MOOD_PALETTES["dark"])
            tp.create_quote_image(
                q.get("line1", ""), q.get("line2", ""), p,
                tag_text=f"CHAPTER #{i:02d}", palette=palette, show_line2=True,
                template_dna="obsidian_minimal",
            )
            pages.append(Image.open(p).convert("RGB"))
        os.makedirs(os.path.dirname(out_pdf) or ".", exist_ok=True)
        pages[0].save(out_pdf, "PDF", resolution=100.0, save_all=True, append_images=pages[1:])
        for pg in pages:
            pg.close()
    return out_pdf if os.path.exists(out_pdf) else None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dist/lensbysatendra_ebook.pdf")
    ap.add_argument("--db", default=os.path.join(ROOT, "state", "schedule.db"))
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()
    res = build_ebook(out_pdf=args.out, db_path=args.db, limit=args.limit)
    print("Generated Ebook:", res)
