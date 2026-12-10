#!/usr/bin/env python3
"""
make_reels_1.py  -  @lensbysatendra Visual, FFmpeg & AI Content Engine (v10 facade)

Clean modular facade over `engine/` (#0803):
  - engine.config_loader : brand_config, assets check, Template DNAs, QuoteSpec/RenderResult
  - engine.writer        : 12-archetype Gemini writer, adversary critic pass, safety, SEO
  - engine.typography    : Pillow supersampled text, halation glow, avatar chrome, 8 DNAs
  - engine.audio_mixer   : mood BGM pool, -14 LUFS mastering, Edge-TTS, sidechain ducking
  - engine.video_fx      : BT.709 H.264 renderers, camera punch, FFprobe integrity validator

100% backward compatible with all existing imports and standalone CLI.
"""
import csv
import datetime
import json
import os
import sys

from engine.config_loader import (
    BRAND, W, H, FPS, SAFE_TOP, SAFE_BOTTOM, MARGIN_LEFT, MARGIN_RIGHT, MAX_TEXT_W,
    BG_COLOR, WHITE, GREY, PEACH, DARK_TAG_BG,
    FONT_REG, FONT_MED, FONT_BOLD, EMOJI_CANDIDATES, EMOJI_FONT_PATH,
    MOOD_PALETTES, RENDER_CFG, AUDIO_CFG, VIDEO_CFG, FORMAT_CFG, SEO_CFG,
    CAPTION_CFG, GEMINI_CFG, BGM_POOLS, SAFETY_CFG, OUTPUT_CFG, HOOKS_CFG,
    TEMPLATE_DNAS, FFMPEG_PATH, MOOD_KEYWORDS, QuoteSpec, RenderResult,
    _res_path, _pick_font, _check_assets, detect_mood, validate_safezone,
)
from engine.writer import (
    AVOID_RECENT, BANNED_TAGS, CRITIC_PROMPT, DEVANAGARI_RE, HOOK_ARCHETYPES_12,
    assign_template_dna, build_voiceover_ssml, get_12_quotes, get_client,
    get_text_models, passes_safety, pick_hashtags, remix_quote, run_critic_pass,
    _valid,
)
from engine.audio_mixer import (
    bgm_meta_has, build_audio_filter, get_beat_drop_offset, load_bgm_meta,
    pick_bgm, pick_bgm_start_sec, synthesize_voiceover,
)
from engine.typography import (
    create_cover_image, create_quote_image, create_split_slide_image,
    draw_quote_line, emoji_bitmap_cached, emoji_font_cached, emoji_width,
    font_cached, line_width, split_emoji, wrap_line,
)
from engine.video_fx import (
    _build_filter_single, _build_filter_split, _probe_duration, _run_ffmpeg,
    calc_duration, make_carousel5_mp4, make_list3_reel_mp4, make_reel_mp4,
    make_split_reel_mp4, render_full_reel,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if __name__ == "__main__":
    os.makedirs("reels_queue", exist_ok=True)
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            quotes = [q for q in json.load(f) if _valid(q)][:16]
        topic = "Custom"
    else:
        with open("Topics.txt", "r", encoding="utf-8") as f:
            topic = f.readline().strip()
        if not topic:
            print("ERROR: Topics.txt empty!")
            raise SystemExit(1)
        quotes = get_12_quotes(topic)

    base_batch = os.path.join("reels_queue", datetime.date.today().isoformat())
    batch = base_batch
    n = 1
    while os.path.exists(batch):
        n += 1
        batch = f"{base_batch}_{n}"
    os.makedirs(batch)

    done = []
    for i, item in enumerate(quotes, 1):
        mp4_file = os.path.join(batch, f"reel_{i:02d}.mp4")
        cap_file = os.path.join(batch, f"reel_{i:02d}.txt")
        tag = f"{item.get('tag_type', 'REMINDER')} #{i:02d}"
        try:
            render_full_reel(
                item["line1"], item["line2"], mp4_file,
                topic=topic, tag_text=tag,
                reel_format=item.get("reel_format", "standard"),
                template_dna=item.get("template_dna"),
            )
            with open(cap_file, "w", encoding="utf-8") as cf:
                cf.write(item["caption"])
            done.append((os.path.basename(mp4_file), item["caption"]))
            print(f"[{i}/{len(quotes)}] Done: {mp4_file}")
        except Exception as e:
            print(f"[{i}/{len(quotes)}] Error:", e)

    with open(os.path.join(batch, "manifest.csv"), "w", encoding="utf-8-sig", newline="") as mf:
        w = csv.writer(mf)
        w.writerow(["video", "caption"])
        w.writerows(done)
    print(f"Done: {len(done)}/{len(quotes)} reels in '{batch}'")
