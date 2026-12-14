#!/usr/bin/env python3
"""Preflight verification for reel-bot assets, JSON configs, FFmpeg, and HTML (#0808, #0101)."""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def run_preflight(strict_env=False):
    errors = []

    # 1. JSON configs
    for fname in ("brand_config.json", "calendar_events.json", "quotes.json"):
        fpath = os.path.join(ROOT, fname)
        if not os.path.exists(fpath):
            errors.append(f"Missing required config/data file: {fname}")
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                json.load(f)
        except Exception as e:
            errors.append(f"Invalid JSON in {fname}: {e}")

    comp_path = os.path.join(ROOT, "competitors.json")
    if os.path.exists(comp_path):
        try:
            with open(comp_path, "r", encoding="utf-8") as f:
                json.load(f)
        except Exception as e:
            errors.append(f"Invalid JSON in competitors.json: {e}")

    # 2. Fonts & BGM assets (#0101)
    try:
        import make_reels_1 as mr
        errors.extend(mr._check_assets(raise_on_error=False))
    except Exception as e:
        errors.append(f"Failed importing make_reels_1 for asset check: {e}")

    # 3. Required visual/mini-app files
    for fname in ("logo.jpg", "index.html", "Topics.txt"):
        if not os.path.exists(os.path.join(ROOT, fname)):
            errors.append(f"Missing required asset: {fname}")

    html_path = os.path.join(ROOT, "index.html")
    if os.path.exists(html_path):
        import re
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        for pat in (r"^<<<<<<< ", r"^=======$", r"^>>>>>>> "):
            if re.search(pat, html, re.MULTILINE):
                errors.append(f"Unresolved git conflict marker matching '{pat}' in index.html")
        for anchor in ("renderKPIs", "MIN_DATE", "2026-12-01"):
            if anchor not in html:
                errors.append(f"Expected Mini App anchor '{anchor}' missing in index.html")

    # 4. FFmpeg binary
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        if not ff or not os.path.exists(ff):
            errors.append("FFmpeg executable not found via imageio_ffmpeg")
    except Exception as e:
        errors.append(f"FFmpeg discovery failed: {e}")

    # 5. Optional strict environment check
    if strict_env:
        for env_key in ("IG_ACCESS_TOKEN", "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
            if not (os.environ.get(env_key) or "").strip():
                errors.append(f"Missing required environment variable: {env_key}")

    return errors


def main():
    parser = argparse.ArgumentParser(description="reel-bot preflight check")
    parser.add_argument("--strict-env", action="store_true", help="Require publishing env secrets")
    args = parser.parse_args()
    errs = run_preflight(strict_env=args.strict_env)
    if errs:
        for e in errs:
            print(f"[PREFLIGHT FAIL] {e}", file=sys.stderr)
        sys.exit(1)
    print("[PREFLIGHT OK] Configs, fonts (Poppins Bold/Medium/Regular), BGM, logo, index.html, and FFmpeg verified.")


if __name__ == "__main__":
    main()
