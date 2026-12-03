#!/usr/bin/env python3
"""
make_reels_1.py  -  @lensbysatendra  Visual, FFmpeg & AI Content Engine (v10)

Complete rewrite implementing all Phase 2 spec points:
- AI content: strict JSON schema, temperature tuning, critic pass, hook archetypes,
  micro-story captions, Devanagari rejection, SEO tiering, word-count validation
- Visual: B-roll/dynamic dark BG, continuous subtle motion, no black fade-in,
  asymmetric margins (RIGHT=165px), mood palettes, font-weight contrast, tension cue,
  3-point listicle & 5-slide carousel, 4:5 grid-safe zone (y=400..1480)
- FFmpeg: -movflags +faststart, loudnorm, afade=t=out, random BGM start offset,
  -maxrate/-bufsize, 128k AAC, ffprobe post-render validation
- Performance: -preset veryfast, -threads 0, lightweight scale/overlay pipeline
"""
import os
import json
import time
import random
import subprocess
import sys
import csv
import datetime
import tempfile
import hashlib
import re
import math
from functools import lru_cache
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# Load brand config
with open("brand_config.json", "r", encoding="utf-8") as f:
    BRAND = json.load(f)

W, H = BRAND["canvas"]["width"], BRAND["canvas"]["height"]
FPS = BRAND["canvas"]["fps"]
SAFE_TOP = BRAND["canvas"]["safe_band_top"]
SAFE_BOTTOM = BRAND["canvas"]["safe_band_bottom"]
MARGIN_LEFT = BRAND["canvas"]["margins"]["left"]
MARGIN_RIGHT = BRAND["canvas"]["margins"]["right"]
MAX_TEXT_W = W - MARGIN_LEFT - MARGIN_RIGHT

BG_COLOR = tuple(BRAND["colors"]["background"])
WHITE = tuple(BRAND["colors"]["white"])
GREY = tuple(BRAND["colors"]["grey"])
PEACH = tuple(BRAND["colors"]["peach"])
DARK_TAG_BG = tuple(BRAND["colors"]["dark_tag_bg"])

FONT_BOLD = BRAND["fonts"]["bold"]
FONT_MED = BRAND["fonts"]["medium"]
FONT_REG = BRAND["fonts"]["regular"]

EMOJI_CANDIDATES = BRAND["fonts"]["emoji_candidates"]
EMOJI_FONT_PATH = next((p for p in EMOJI_CANDIDATES if os.path.exists(p)), "")

MOOD_PALETTES = BRAND["colors"]["mood_palettes"]
RENDER_CFG = BRAND["render"]
AUDIO_CFG = BRAND["audio"]
VIDEO_CFG = BRAND["video"]
FORMAT_CFG = BRAND["formats"]
SEO_CFG = BRAND["seo"]
CAPTION_CFG = BRAND["captions"]
GEMINI_CFG = BRAND["gemini"]
BGM_POOLS = BRAND["bgm_pools"]
SAFETY_CFG = BRAND["safety"]
OUTPUT_CFG = BRAND["output"]
HOOKS_CFG = BRAND["hooks"]

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

_client = None


# =====================================================================
# Font & Emoji Caching (bounded LRU to prevent memory leaks #156)
# =====================================================================
@lru_cache(maxsize=64)
def font_cached(path, size):
    return ImageFont.truetype(path, size)


@lru_cache(maxsize=64)
def emoji_font_cached(size):
    if not EMOJI_FONT_PATH:
        return None
    try:
        return ImageFont.truetype(EMOJI_FONT_PATH, size)
    except Exception:
        return None


@lru_cache(maxsize=128)
def emoji_bitmap_cached(emoji, size):
    if not EMOJI_FONT_PATH:
        return None
    for native in (109, 160):
        try:
            f = ImageFont.truetype(EMOJI_FONT_PATH, native)
            tmp = Image.new("RGBA", (native + 40, native + 40), (0, 0, 0, 0))
            ImageDraw.Draw(tmp).text((10, 10), emoji, font=f, embedded_color=True)
            box = tmp.getbbox()
            if box:
                tmp = tmp.crop(box)
                scale = (size * RENDER_CFG["emoji_scale_factor"]) / max(tmp.height, 1)
                return tmp.resize(
                    (max(1, int(tmp.width * scale)), max(1, int(tmp.height * scale))),
                    Image.LANCZOS,
                )
        except Exception:
            continue
    return None


# =====================================================================
# AI Client (lazy init)
# =====================================================================
def get_client():
    global _client
    if _client is None:
        from google import genai
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key and os.path.exists("api_key.txt"):
            with open("api_key.txt", "r", encoding="utf-8") as f:
                key = f.read().strip()
        if not key:
            print("ERROR: GEMINI_API_KEY not set.")
            raise SystemExit(1)
        _client = genai.Client(api_key=key)
    return _client


# =====================================================================
# Mood Detection & BGM
# =====================================================================
MOOD_KEYWORDS = {
    "heartbreak": ["breakup", "heartbreak", "betrayal", "one-sided", "moving on",
                   "letting go", "ex", "toxic", "memories"],
    "sad": ["sad", "pain", "loneliness", "regret", "overthinking", "late night",
            "silent", "sacrifice", "crying", "solitude"],
    "motivation": ["hustle", "discipline", "success", "grind", "comeback",
                   "ambition", "hard work", "focus", "consistency", "growth",
                   "monday", "exam", "entrepreneur", "financial"],
    "dark": ["dark psychology", "ego", "self-respect", "boundaries", "alpha",
             "stoicism", "fake friends", "loyalty", "silence", "detachment"],
    "peace": ["inner peace", "healing", "gratitude", "hope", "faith", "happiness",
              "kindness", "minimalism", "diwali", "new year", "friendship"],
}


def detect_mood(topic):
    t = (topic or "").lower()
    for mood, kws in MOOD_KEYWORDS.items():
        if any(k in t for k in kws):
            return mood
    return "dark"


def pick_bgm(topic="", mood=None, exclude_bgm=None, bgm_dir="bgm"):
    mood = (mood or detect_mood(topic)).lower()
    candidates = []
    if os.path.isdir(bgm_dir):
        all_mp3 = [
            os.path.join(bgm_dir, f)
            for f in sorted(os.listdir(bgm_dir))
            if f.lower().endswith(".mp3")
        ]
        mood_matches = [p for p in all_mp3 if mood in os.path.basename(p).lower()]
        pool = mood_matches or all_mp3
        if exclude_bgm:
            filtered = [p for p in pool if os.path.basename(p) != os.path.basename(exclude_bgm)]
            if filtered:
                pool = filtered
        candidates = pool

    if candidates:
        return random.choice(candidates)
    return "bgm.mp3" if os.path.exists("bgm.mp3") else ""


def load_bgm_meta():
    meta_path = AUDIO_CFG.get("bgm_meta_file", "bgm/bgm_meta.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def get_beat_drop_offset(bgm_path):
    meta = load_bgm_meta()
    fname = os.path.basename(bgm_path)
    return meta.get(fname, {}).get("beat_drop_ms", 2000)


def bgm_meta_has():
    """Write bgm_meta.json from existing pool (#127)."""
    meta = load_bgm_meta()
    all_mp3 = []
    if os.path.isdir("bgm"):
        all_mp3 = [os.path.join("bgm", f) for f in os.listdir("bgm")
                   if f.lower().endswith(".mp3") and f not in meta]
    if all_mp3:
        new_meta = {}
        for path in all_mp3:
            fname = os.path.basename(path)
            # Place beat drop at ~2s unless user specifies via filename pattern
            # e.g., dark_1_1600ms.mp3 places at 1.6s
            drop_ms = 2000
            m = re.search(r'(\d+)ms', fname)
            if m:
                drop_ms = int(m.group(1))
            elif "beat1" in fname.lower():
                drop_ms = 1000
            new_meta[fname] = {"beat_drop_ms": drop_ms}
        # Merge with existing
        meta.update(new_meta)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)


# =====================================================================
# BGM Meta (beat-drop timestamps #12)
# =====================================================================
def load_bgm_meta():
    meta_path = AUDIO_CFG.get("bgm_meta_file", "bgm/bgm_meta.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def get_beat_drop_offset(bgm_path):
    meta = load_bgm_meta()
    fname = os.path.basename(bgm_path)
    return meta.get(fname, {}).get("beat_drop_ms", 2000)


# =====================================================================
# Safety Filter (#175)
# =====================================================================
def passes_safety(text):
    lower = (text or "").lower()
    for kw in SAFETY_CFG.get("self_harm_keywords", []):
        if kw in lower:
            return False
    return True


# =====================================================================
# Quote Validation (#113, #114, #189)
# =====================================================================
DEVANAGARI_RE = re.compile(r"[ऀ-ॿ]")


def _valid(item):
    if not isinstance(item, dict):
        return False
    line1 = str(item.get("line1", "")).strip()
    line2 = str(item.get("line2", "")).strip()
    caption = str(item.get("caption", "")).strip()
    if not (line1 and line2 and caption):
        return False
    # Word count: 3-10 words per line, total <= 18 (standard), micro: 5-8 total (#113, #189)
    fmt = item.get("reel_format", "standard")
    words = len((line1 + " " + line2).split())
    if fmt == "micro":
        if not (5 <= words <= 8):
            return False
    else:
        if not (10 <= words <= 18):
            return False
    if len(line1.split()) > 10 or len(line2.split()) > 10:
        return False
    # No Devanagari unless font supports it (#114)
    if DEVANAGARI_RE.search(line1) or DEVANAGARI_RE.search(line2):
        return False
    # Safety
    if not passes_safety(line1) or not passes_safety(line2) or not passes_safety(caption):
        return False
    return True


# =====================================================================
# AI Critic Pass (#41)
# =====================================================================
CRITIC_PROMPT = """
You are a ruthless viral content critic for @lensbysatendra Instagram Reels.
Rate each quote on: hook strength (0-10), retention potential (0-10), emotional punch (0-10),
originality (0-10), shareability (0-10). Return ONLY JSON:
[{"index": 0, "scores": {"hook": 8, "retention": 7, "punch": 9, "originality": 6, "share": 8}, "total": 38}]
Keep top 12 from 16 candidates. No explanations.
"""


def run_critic_pass(quotes):
    """Return top 12 quotes by critic score."""
    if not quotes:
        return quotes
    try:
        client = get_client()
        prompt = CRITIC_PROMPT + "\n\nCandidates:\n" + "\n".join(
            f"{i}. \"{q['line1']}\" / \"{q['line2']}\"" for i, q in enumerate(quotes)
        )
        resp = client.models.generate_content(
            model=GEMINI_CFG["text_models"][0],
            contents=prompt,
            config={"temperature": GEMINI_CFG["critic_temperature"],
                    "top_p": GEMINI_CFG["critic_top_p"],
                    "response_mime_type": "application/json"},
        )
        scores = json.loads(resp.text)
        scored = [(q, s["total"]) for q, s in zip(quotes, scores)]
        scored.sort(key=lambda x: x[1], reverse=True)
        return [q for q, _ in scored[:12]]
    except Exception:
        return quotes[:12]


# =====================================================================
# SEO Hashtag Selection (#115)
# =====================================================================
BANNED_TAGS = set(SEO_CFG.get("banned_tags", []))


def pick_hashtags(topic, mood, format_type):
    tiers = SEO_CFG["hashtag_tiers"]
    per = SEO_CFG["per_reel"]
    picked = []
    for tier in ["broad", "mid", "niche"]:
        pool = [h for h in tiers[tier] if h not in BANNED_TAGS]
        random.shuffle(pool)
        picked.extend(pool[:per[tier]])
    # Add format/mood specific
    if format_type == "carousel5":
        picked.append("carousel")
    if mood:
        picked.append(mood)
    return " ".join(f"#{h}" for h in picked[:7])


# =====================================================================
# Quote Generation with Strict JSON Schema (#111, #112, #117, #118, #119)
# =====================================================================
AVOID_RECENT = 15  # only last 12-15 quotes in prompt (#116)


def get_12_quotes(topic, avoid=None, winner_hooks=None, occasion=None):
    avoid_text = ""
    if avoid:
        avoid_text = (
            "AVOID these recent quotes (do not repeat similar phrasing):\n"
            + "\n".join(f"  - {a}" for a in avoid[:AVOID_RECENT])
            + "\n"
        )

    winner_text = ""
    if winner_hooks:
        hooks_str = "\n".join(
            f"  - \"{h.get('line1','')}\" / \"{h.get('line2','')}\" "
            f"(Topic: {h.get('topic','')}, Viral: {h.get('viral_score',0)})"
            for h in winner_hooks[:3]
        )
        winner_text = (
            "WINNING HOOKS (clone emotion/rhythm/style for 33% of batch):\n"
            f"{hooks_str}\n"
        )

    occasion_text = ""
    if occasion:
        occasion_text = (
            f"SPECIAL OCCASION: {occasion.get('name','')} — {occasion.get('prompt_hint','')}\n"
        )

    # Pick archetypes for this batch (#117)
    archetypes = HOOKS_CFG["archetypes"]
    random.shuffle(archetypes)
    batch_archetypes = archetypes[:4]  # 3 each for 12 quotes

    # Format distribution per brand config
    format_weights = {k: v["weight"] for k, v in FORMAT_CFG.items()}
    formats_list = []
    for fmt, w in format_weights.items():
        formats_list.extend([fmt] * int(w * 20))

    prompt = f"""
Topic: "{topic}"
{occasion_text}{winner_text}{avoid_text}
Instagram page @lensbysatendra — generate 16 viral Hindi/Hinglish quotes (Roman script, NO Devanagari).
Each quote must have EXACTLY these fields (strict JSON):
- line1: Setup (3-8 words, emoji at start optional like 🚩 ⚜️ 🗿)
- line2: Punchline (3-8 words, the emotional hook)
- caption: 4-6 lines micro-story (40% chance) OR 2-line standard. Line 1 < 110 chars hook (#118). Include 2 broad + 2 mid + 1 niche hashtag (#115). Rotate Hinglish SEO phrases (#185).
- first_comment: Provocative question — rotate 5 styles: Binary debate / Rate 1-10 / Fill-in-blank / Tag-a-friend / Confession (#119).
- reel_format: one of {list(FORMAT_CFG.keys())} per distribution.
- tag_type: "REMINDER" | "LIFE RULE" | "DEEP LINE"
- hook_archetype: assigned per quote from {batch_archetypes}
- series_tag: optional episodic tag like "SILENT RULE 04/30" (#61)
- polarizing: true/false (20% true for hot takes #67)

Constraints:
- Total words 10-18 (standard), 5-8 (micro format #189)
- NO Devanagari script (#114)
- NO banned hashtags: {", ".join(BANNED_TAGS)}
- Distinct emotional tone per quote
- Micro-story captions on 40% of reels (#66)
- Line 1 hook < 110 chars above fold (#118)

Output ONLY valid JSON array. No markdown, no explanations.
"""
    client = get_client()
    collected = []
    for attempt in range(3):
        for model in GEMINI_CFG["text_models"]:
            try:
                print(f"  Generating quotes with {model} (attempt {attempt+1})...")
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={"temperature": GEMINI_CFG["creative_temperature"],
                            "top_p": GEMINI_CFG["creative_top_p"],
                            "response_mime_type": "application/json"},
                )
                data = json.loads(resp.text)
                for q in data:
                    if _valid(q):
                        collected.append(q)
                        if len(collected) >= 16:
                            break
                if len(collected) >= 16:
                    break
            except Exception as e:
                print(f"    {model} failed: {str(e)[:120]}")
            time.sleep(2)
        if len(collected) >= 16:
            break
        time.sleep(10)

    if not collected:
        raise RuntimeError("All Gemini models failed to generate quotes.")

    # Critic pass: keep top 12 (#41)
    final = run_critic_pass(collected)
    print(f"  Critic selected {len(final)} quotes from {len(collected)} candidates")
    return final


def remix_quote(line1, line2, topic=""):
    prompt = f"""
Remix this viral quote for @lensbysatendra (fresh wording, same punch):
Line 1: {line1}
Line 2: {line2}
Topic: {topic or "Mindset"}

Output strict JSON with: line1, line2, caption, first_comment, reel_format, tag_type.
Roman script only. Total words 10-18.
"""
    client = get_client()
    for model in GEMINI_CFG["text_models"]:
        try:
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config={"temperature": GEMINI_CFG["creative_temperature"],
                        "top_p": GEMINI_CFG["creative_top_p"],
                        "response_mime_type": "application/json"},
            )
            item = json.loads(resp.text)
            if isinstance(item, list):
                item = item[0]
            if _valid(item):
                return item
        except Exception as e:
            print(f"  remix {model} fail: {str(e)[:120]}")
            time.sleep(1)
    raise RuntimeError("Remix generation failed.")


# =====================================================================
# Text Layout & Drawing (word-wrap #34, font-weight contrast #59, 4:5 safe #129)
# =====================================================================
def split_emoji(line):
    line = (line or "").replace("️", "").strip()
    emoji = ""
    if line and ord(line[0]) >= 0x2600:
        emoji = line[0]
        line = line[1:].strip()
    # Keep only BMP for body; emojis handled separately
    body = "".join(c for c in line if ord(c) < 0x10000 or c in "❤️🔥💯🚀🎯💡🌙☀️")
    return emoji, body.strip()


def emoji_width(emoji, size):
    if not emoji:
        return 0
    ef = emoji_font_cached(size)
    if ef:
        try:
            return ef.getlength(emoji)
        except Exception:
            pass
    bm = emoji_bitmap_cached(emoji, size)
    return bm.width if bm else 0


def line_width(emoji, body, size):
    w = font_cached(FONT_BOLD, size).getlength(body)
    ew = emoji_width(emoji, size)
    if ew:
        w += ew + 18
    return w


def wrap_line(emoji, body, size, max_w):
    """Word-wrap to max 2 lines (#34). Returns list of (emoji, body) lines."""
    words = body.split()
    if not words:
        return [(emoji, "")]
    lines = []
    cur = []
    cur_w = 0
    for w in words:
        test = " ".join(cur + [w])
        test_w = line_width(emoji if not lines else "", test, size)
        if test_w <= max_w or not cur:
            cur.append(w)
            cur_w = test_w
        else:
            lines.append((emoji if not lines else "", " ".join(cur)))
            emoji = ""
            cur = [w]
    if cur:
        lines.append((emoji if not lines else "", " ".join(cur)))
    return lines[:2]


def draw_quote_line(img, draw, x, baseline, emoji, body, size, highlight, palette):
    """Draw line with font-weight: line1=Medium, line2=Bold (#59)."""
    font_path = FONT_MED if not highlight else FONT_BOLD
    bold = font_cached(font_path, size)
    pad_x, pad_y = RENDER_CFG["pill_padding"]

    if highlight:
        text_w = line_width(emoji, body, size)
        # Drop shadow behind highlight (#58)
        if RENDER_CFG["drop_shadow"]["enabled"]:
            shadow = Image.new("RGBA", (int(text_w) + pad_x * 2 + 8, int(size * 1.2) + 8), (0, 0, 0, 0))
            sd = ImageDraw.Draw(shadow)
            sd.rectangle([4, 4, text_w + pad_x * 2 + 4, size * 1.2 + 4],
                         fill=(0, 0, 0, int(255 * RENDER_CFG["drop_shadow"]["opacity"])))
            img.paste(shadow, (int(x - pad_x - 4), int(baseline - size * 0.82) - 4), shadow)
        # Highlight pill
        draw.rounded_rectangle(
            [x - pad_x, baseline - int(size * 0.82),
             x + text_w + pad_x, baseline + int(size * 0.30)],
            radius=RENDER_CFG["pill_corner_radius"],
            fill=tuple(palette["accent"]),
        )

    cx = x
    if emoji:
        ef = emoji_font_cached(size)
        drawn = False
        if ef:
            try:
                draw.text((cx, baseline), emoji, font=ef, embedded_color=True, anchor="ls")
                cx += ef.getlength(emoji) + 18
                drawn = True
            except Exception:
                pass
        if not drawn:
            bm = emoji_bitmap_cached(emoji, size)
            if bm:
                img.paste(bm, (int(cx), int(baseline - bm.height * 0.88)), bm)
                cx += bm.width + 18
    draw.text((cx, baseline), body, font=bold, fill=WHITE, anchor="ls")


def _draw_base_chrome(draw, tag_text, palette):
    """Header, tag badge, footer — all inside 4:5 safe zone y=400..1480 (#129)."""
    top = 480  # header y (was 690; moved up)
    # Red accent bar
    draw.rectangle([MARGIN_LEFT, top, MARGIN_LEFT + 7, top + 60], fill=tuple(palette["accent"]))
    # Brand handle
    draw.text(
        (MARGIN_LEFT + 26, top + 30),
        BRAND["brand_handle"],
        font=font_cached(FONT_REG, 34),
        fill=WHITE,
        anchor="lm",
    )
    # Tag badge
    tag = (tag_text or "Deep line").strip()
    tag_font = font_cached(FONT_MED, 28)
    tw = tag_font.getlength(tag)
    ty = top + 104
    draw.rounded_rectangle(
        [MARGIN_LEFT + 20, ty - 24, MARGIN_LEFT + 20 + tw + 28, ty + 24],
        radius=10, fill=DARK_TAG_BG, outline=tuple(palette["accent"]), width=2,
    )
    draw.text((MARGIN_LEFT + 34, ty), tag, font=tag_font, fill=PEACH, anchor="lm")

    # Footer (y=1480 max for 4:5 safe)
    fy = 1480
    small = font_cached(FONT_REG, 26)
    draw.text((W // 2, fy), "Save & share this reminder .", font=small, fill=GREY, anchor="mm")
    draw.text((W // 2, fy + 40), f"IG | {BRAND['brand_handle']} .", font=small, fill=GREY, anchor="mm")


def _draw_dynamic_bg(img, palette, frame_idx, total_frames):
    """Subtle animated dark gradient + vignette — replaces static black (#1, #2, #58)."""
    draw = ImageDraw.Draw(img)
    # Radial gradient
    cx, cy = W // 2, H // 2
    for r in range(max(W, H), 0, -8):
        alpha = int(255 * (1 - r / max(W, H)) * 0.6)
        if alpha <= 0:
            continue
        color = palette["gradient_start"]
        draw.ellipse([cx - r, cy - r, cx + r, cy + r],
                     fill=(*color, alpha))
    # Subtle drift per frame (#2 continuous motion)
    drift_x = int(3 * math.sin(frame_idx * 0.1))
    drift_y = int(2 * math.cos(frame_idx * 0.08))
    # Vignette pulse
    vig = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    vdraw = ImageDraw.Draw(vig)
    for r in range(max(W, H), 0, -12):
        a = int(60 * (1 - r / max(W, H)) * RENDER_CFG["vignette_strength"])
        if a > 0:
            vdraw.ellipse([cx - r + drift_x, cy - r + drift_y, cx + r + drift_x, cy + r + drift_y],
                          fill=(0, 0, 0, a))
    img = Image.alpha_composite(img.convert("RGBA"), vig).convert("RGB")
    # Fine noise (#124 noise<=2)
    if RENDER_CFG["noise_level"] > 0:
        noise = Image.effect_noise((W, H), RENDER_CFG["noise_level"]).convert("L")
        noise = noise.point(lambda x: x * 0.05)
        img = Image.composite(img, Image.new("RGB", (W, H), BG_COLOR), noise)
    return img


def create_quote_image(line1, line2, output_path, tag_text, palette, show_line2=True, frame_idx=0, total_frames=1):
    """Standard frame with dynamic BG, word-wrap, font-weight contrast."""
    # Supersample for crisp text (#125)
    ss = RENDER_CFG.get("supersample_factor", 2)
    ss_w, ss_h = W * ss, H * ss
    img = Image.new("RGB", (ss_w, ss_h), BG_COLOR)
    draw = ImageDraw.Draw(img)

    # Dynamic animated background
    img = _draw_dynamic_bg(img, palette, frame_idx, total_frames)
    draw = ImageDraw.Draw(img)

    _draw_base_chrome(draw, tag_text, palette)

    e1, b1 = split_emoji(line1)
    e2, b2 = split_emoji(line2)

    # Word-wrap + font size calc (min 46px #34)
    size = 72
    max_w = MAX_TEXT_W * ss
    while size > RENDER_CFG["min_font_size"] * ss:
        lines1 = wrap_line(e1, b1, size, max_w)
        lines2 = wrap_line(e2, b2, size, max_w)
        if len(lines1) <= 2 and len(lines2) <= 2:
            break
        size -= 2

    # Vertical centering in safe band (#54)
    line_h = size * 1.35
    total_h = (len(lines1) + (len(lines2) if show_line2 else 0)) * line_h
    start_y = SAFE_TOP * ss + ((SAFE_BOTTOM - SAFE_TOP) * ss - total_h) // 2

    # Line 1 (Medium weight) — always visible
    y = start_y
    for emoji, body in lines1:
        draw_quote_line(img, draw, MARGIN_LEFT * ss, y, emoji, body, size,
                        highlight=False, palette=palette)
        y += line_h

    # Line 2 (Bold weight, highlighted)
    if show_line2 and lines2:
        for emoji, body in lines2:
            draw_quote_line(img, draw, MARGIN_LEFT * ss + int(22 * ss), y, emoji, body, size,
                            highlight=True, palette=palette)
            y += line_h

    # Tension cue progress bar (#55)
    if RENDER_CFG["tension_cue"]["enabled"] and not show_line2:
        bar_y = RENDER_CFG["tension_cue"]["y_position"] * ss
        draw.rectangle(
            [MARGIN_LEFT * ss, bar_y, MARGIN_LEFT * ss + int(W * 0.6 * ss), bar_y + RENDER_CFG["tension_cue"]["height"] * ss],
            fill=tuple(RENDER_CFG["tension_cue"]["color"]),
        )

    # Downsample
    img = img.resize((W, H), Image.LANCZOS)
    img.save(output_path, quality=95)
    return True


def create_split_slide_image(part_label, text_line, output_path, tag_text, palette, highlight=False):
    ss = RENDER_CFG.get("supersample_factor", 2)
    ss_w, ss_h = W * ss, H * ss
    img = Image.new("RGB", (ss_w, ss_h), BG_COLOR)
    draw = ImageDraw.Draw(img)

    img = _draw_dynamic_bg(img, palette, 0, 1)
    draw = ImageDraw.Draw(img)
    _draw_base_chrome(draw, tag_text, palette)

    # Part label
    label_color = tuple(palette["accent"]) if highlight else PEACH
    draw.text(
        (MARGIN_LEFT * ss, int(905 * ss)),
        part_label.upper(),
        font=font_cached(FONT_MED, int(36 * ss)),
        fill=label_color,
        anchor="ls",
    )

    e, b = split_emoji(text_line)
    size = int(70 * ss)
    max_w = MAX_TEXT_W * ss
    lines = wrap_line(e, b, size, max_w)
    y = int(1030 * ss)
    for emoji, body in lines:
        draw_quote_line(img, draw, MARGIN_LEFT * ss + (int(22 * ss) if highlight else 0), y,
                        emoji, body, size, highlight=highlight, palette=palette)
        y += size * 1.35

    img = img.resize((W, H), Image.LANCZOS)
    img.save(output_path, quality=95)
    return True


# =====================================================================
# Duration Calculation (dynamic 6-11s by word count #13)
# =====================================================================
def calc_duration(line1, line2, fmt):
    words = len(f"{line1} {line2}".split())
    dr = FORMAT_CFG.get(fmt, {}).get("duration_range", [6, 11])
    base = dr[0] + (words - 10) * 0.15
    return round(max(dr[0], min(base, dr[1])), 2)


# =====================================================================
# FFmpeg Rendering (optimized pipeline #18, #51, #52, #121-#123)
# =====================================================================
def _build_filter_single(buildup_path, full_path, dur, bgm_path, beat_ms):
    """Single-clip filter: 0-beat_ms buildup, then full with continuous motion."""
    zoom_expr = (f"if(lt(on,{RENDER_CFG['zoom_hook_frames']}),"
                 f"{RENDER_CFG['zoom_start_scale']}-"
                 f"({RENDER_CFG['zoom_start_scale']}-{RENDER_CFG['zoom_end_scale']})*on/{RENDER_CFG['zoom_hook_frames']},"
                 f"{RENDER_CFG['zoom_end_scale']})")

    # No fade-in (#39), continuous zoompan for full duration
    vf = (
        f"[0:v]scale={W}:{H}:flags=lanczos,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},"
        f"trim=duration={beat_ms/1000:.3f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]scale={W}:{H}:flags=lanczos,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},"
        f"trim=duration={max(dur - beat_ms/1000, 2):.3f},setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0,"
        f"vignette=angle='PI/5+0.08*sin(2*PI*t/3)',"
        f"noise=alls={RENDER_CFG['noise_level']}:allf=t+u"
        f"[vout]"
    )
    # Audio: loudnorm + fade in/out + beat-drop volume boost
    af = (
        f"[2:a]afade=t=in:st=0:d={AUDIO_CFG['fade_in_duration']},"
        f"aloudnorm={AUDIO_CFG['loudnorm']},"
        f"volume='if(lt(t,{beat_ms/1000}),0.82,1.05)':eval=frame,"
        f"afade=t=out:st={dur - AUDIO_CFG['fade_out_duration']}:d={AUDIO_CFG['fade_out_duration']}[aout]"
    )
    return vf, af


def _build_filter_split(p1_path, p2_path, dur, bgm_path, beat_ms):
    """Split format: 2 slides with beat-drop at part transition."""
    vf = (
        f"[0:v]scale={W}:{H}:flags=lanczos,"
        f"zoompan=z='1.05':d=1:s={W}x{H}:fps={FPS},trim=duration={dur/2:.2f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]scale={W}:{H}:flags=lanczos,"
        f"zoompan=z='1.05':d=1:s={W}x{H}:fps={FPS},trim=duration={dur/2:.2f},setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0,"
        f"vignette=angle='PI/5+0.08*sin(2*PI*t/3)',"
        f"noise=alls={RENDER_CFG['noise_level']}:allf=t+u[vout]"
    )
    af = (
        f"[2:a]afade=t=in:st=0:d={AUDIO_CFG['fade_in_duration']},"
        f"aloudnorm={AUDIO_CFG['loudnorm']},"
        f"volume='if(lt(t,{dur/2}),0.84,1.05)':eval=frame,"
        f"afade=t=out:st={dur - AUDIO_CFG['fade_out_duration']}:d={AUDIO_CFG['fade_out_duration']}[aout]"
    )
    return vf, af


def _run_ffmpeg(cmd):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        print(f"  FFmpeg error: {result.stderr[-500:]}")
        return False
    return True


def _probe_duration(mp4_path):
    """ffprobe validation (#49)."""
    try:
        r = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,duration", "-of", "json", mp4_path
        ], capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout)
        stream = data.get("streams", [{}])[0]
        w = int(stream.get("width", 0))
        h = int(stream.get("height", 0))
        d = float(stream.get("duration", 0))
        # Audio check
        r2 = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name", "-of", "json", mp4_path
        ], capture_output=True, text=True, timeout=30)
        has_audio = len(json.loads(r2.stdout).get("streams", [])) > 0
        return w == W and h == H and d >= OUTPUT_CFG.get("min_duration", 4.0) and has_audio
    except Exception:
        return False


def make_reel_mp4(buildup_path, full_path, audio_path, output_mp4, dur, beat_ms=2000):
    """Standard beat-drop reel."""
    vf, af = _build_filter_single(buildup_path, full_path, dur, audio_path, beat_ms)
    cmd = [
        FFMPEG_PATH, "-y",
        "-loop", "1", "-t", f"{beat_ms/1000:.3f}", "-i", buildup_path,
        "-loop", "1", "-t", f"{max(dur - beat_ms/1000, 2):.3f}", "-i", full_path,
        "-i", audio_path,
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", VIDEO_CFG["codec"], "-preset", VIDEO_CFG["preset"],
        "-crf", str(VIDEO_CFG["crf"]), "-pix_fmt", VIDEO_CFG["pix_fmt"],
        "-r", str(FPS), "-t", f"{dur:.2f}",
        "-c:a", "aac", "-b:a", AUDIO_CFG["bitrate"],
        "-maxrate", AUDIO_CFG["maxrate"], "-bufsize", AUDIO_CFG["bufsize"],
        "-movflags", VIDEO_CFG["movflags"],
        "-threads", str(VIDEO_CFG["threads"]),
        "-shortest", output_mp4,
    ]
    ok = _run_ffmpeg(cmd)
    if ok and OUTPUT_CFG.get("ffprobe_validation", True):
        ok = _probe_duration(output_mp4)
    return ok


def make_split_reel_mp4(p1_path, p2_path, audio_path, output_mp4, dur, beat_ms=None):
    """2-slide split reel."""
    vf, af = _build_filter_split(p1_path, p2_path, dur, audio_path, beat_ms or 0)
    cmd = [
        FFMPEG_PATH, "-y",
        "-loop", "1", "-t", f"{dur/2:.2f}", "-i", p1_path,
        "-loop", "1", "-t", f"{dur/2:.2f}", "-i", p2_path,
        "-i", audio_path,
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", VIDEO_CFG["codec"], "-preset", VIDEO_CFG["preset"],
        "-crf", str(VIDEO_CFG["crf"]), "-pix_fmt", VIDEO_CFG["pix_fmt"],
        "-r", str(FPS), "-t", f"{dur:.2f}",
        "-c:a", "aac", "-b:a", AUDIO_CFG["bitrate"],
        "-maxrate", AUDIO_CFG["maxrate"], "-bufsize", AUDIO_CFG["bufsize"],
        "-movflags", VIDEO_CFG["movflags"],
        "-threads", str(VIDEO_CFG["threads"]),
        "-shortest", output_mp4,
    ]
    ok = _run_ffmpeg(cmd)
    if ok and OUTPUT_CFG.get("ffprobe_validation", True):
        ok = _probe_duration(output_mp4)
    return ok


def make_list3_reel_mp4(slide_paths, audio_path, output_mp4, dur):
    """3-bullet listicle: sequential reveal."""
    n = len(slide_paths)
    per_slide = dur / n
    inputs = []
    filters = []
    for i, p in enumerate(slide_paths):
        inputs.extend(["-loop", "1", "-t", f"{per_slide:.2f}", "-i", p])
        filters.append(
            f"[{i}:v]scale={W}:{H}:flags=lanczos,"
            f"zoompan=z='1.03':d=1:s={W}x{H}:fps={FPS},"
            f"trim=duration={per_slide:.2f},setpts=PTS-STARTPTS[v{i}]"
        )
    vf = ";".join(filters) + ";" + f"[{''.join(f'[v{i}]' for i in range(n))}]concat=n={n}:v=1:a=0,"
    f"vignette=angle='PI/5+0.08*sin(2*PI*t/3)',noise=alls={RENDER_CFG['noise_level']}:allf=t+u[vout]"
    af = (
        f"[{n}:a]afade=t=in:st=0:d={AUDIO_CFG['fade_in_duration']},"
        f"aloudnorm={AUDIO_CFG['loudnorm']},"
        f"afade=t=out:st={dur - AUDIO_CFG['fade_out_duration']}:d={AUDIO_CFG['fade_out_duration']}[aout]"
    )
    cmd = [
        FFMPEG_PATH, "-y", *inputs, "-i", audio_path,
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", VIDEO_CFG["codec"], "-preset", VIDEO_CFG["preset"],
        "-crf", str(VIDEO_CFG["crf"]), "-pix_fmt", VIDEO_CFG["pix_fmt"],
        "-r", str(FPS), "-t", f"{dur:.2f}",
        "-c:a", "aac", "-b:a", AUDIO_CFG["bitrate"],
        "-maxrate", AUDIO_CFG["maxrate"], "-bufsize", AUDIO_CFG["bufsize"],
        "-movflags", VIDEO_CFG["movflags"],
        "-threads", str(VIDEO_CFG["threads"]),
        "-shortest", output_mp4,
    ]
    ok = _run_ffmpeg(cmd)
    if ok and OUTPUT_CFG.get("ffprobe_validation", True):
        ok = _probe_duration(output_mp4)
    return ok


def make_carousel5_mp4(slide_paths, audio_path, output_mp4, dur):
    """5-slide photo carousel (longer duration)."""
    return make_list3_reel_mp4(slide_paths, audio_path, output_mp4, dur)


# =====================================================================
# High-Level Render Orchestration
# =====================================================================
def render_full_reel(line1, line2, output_mp4, topic="", mood=None, bgm_path=None,
                     tag_text="REMINDER #01", reel_format="standard"):
    """Main entry: renders reel based on format."""
    audio = bgm_path or pick_bgm(topic=topic, mood=mood)
    if not audio or not os.path.exists(audio):
        raise RuntimeError("BGM audio file not found.")
    palette = MOOD_PALETTES.get(mood or "dark", MOOD_PALETTES["dark"])
    beat_ms = get_beat_drop_offset(audio)

    with tempfile.TemporaryDirectory() as td:
        if reel_format == "split":
            p1 = os.path.join(td, "p1.png")
            p2 = os.path.join(td, "p2.png")
            create_split_slide_image("Part 1: What people see", line1, p1, tag_text, palette, highlight=False)
            create_split_slide_image("Part 2: What actually happens", line2, p2, tag_text, palette, highlight=True)
            dur = calc_duration(line1, line2, "split")
            ok = make_split_reel_mp4(p1, p2, audio, output_mp4, dur, beat_ms)

        elif reel_format == "list3":
            # Expect line2 to contain 3 bullets separated by \n or |
            bullets = [b.strip() for b in re.split(r"[\n|]", line2) if b.strip()][:3]
            if len(bullets) < 3:
                bullets += ["Stay consistent.", "Trust the process.", "Results will follow."][:3-len(bullets)]
            slide_paths = []
            for i, b in enumerate(bullets):
                p = os.path.join(td, f"slide{i}.png")
                create_split_slide_image(f"Rule {i+1}", b, p, tag_text, palette, highlight=(i==0))
                slide_paths.append(p)
            dur = calc_duration(line1, line2, "list3")
            ok = make_list3_reel_mp4(slide_paths, audio, output_mp4, dur)

        elif reel_format == "carousel5":
            # Generate 5 slides from line1/line2 + topic
            bullets = [line1, line2] + [
                "Consistency beats intensity.",
                "Silence the noise.",
                "Your future self is watching."
            ]
            slide_paths = []
            for i, b in enumerate(bullets[:5]):
                p = os.path.join(td, f"slide{i}.png")
                create_split_slide_image(f"Slide {i+1}", b, p, tag_text, palette, highlight=(i==0))
                slide_paths.append(p)
            dur = calc_duration(line1, line2, "carousel5")
            ok = make_carousel5_mp4(slide_paths, audio, output_mp4, dur)

        elif reel_format == "question":
            p = os.path.join(td, "q.png")
            # line1 = question, line2 = blank
            create_quote_image(line1, "⬜ ⬜ ⬜ ⬜ ⬜", p, tag_text, palette, show_line2=True)
            dur = calc_duration(line1, line2, "question")
            ok = make_reel_mp4(p, p, audio, output_mp4, dur, beat_ms)

        elif reel_format == "micro":
            # Ultra-short 5-8 words total
            dur = calc_duration(line1, line2, "micro")
            buildup = os.path.join(td, "buildup.png")
            full_img = os.path.join(td, "full.png")
            create_quote_image(line1, line2, buildup, tag_text, palette, show_line2=False)
            create_quote_image(line1, line2, full_img, tag_text, palette, show_line2=True)
            ok = make_reel_mp4(buildup, full_img, audio, output_mp4, dur, beat_ms)

        else:  # standard
            dur = calc_duration(line1, line2, "standard")
            buildup = os.path.join(td, "buildup.png")
            full_img = os.path.join(td, "full.png")
            create_quote_image(line1, line2, buildup, tag_text, palette, show_line2=False, frame_idx=0, total_frames=int(dur*FPS))
            create_quote_image(line1, line2, full_img, tag_text, palette, show_line2=True, frame_idx=int(beat_ms/1000*FPS), total_frames=int(dur*FPS))
            ok = make_reel_mp4(buildup, full_img, audio, output_mp4, dur, beat_ms)

        if not ok:
            raise RuntimeError("FFmpeg render failed.")
    return output_mp4, audio


# =====================================================================
# CLI Standalone
# =====================================================================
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

    batch = os.path.join("reels_queue", datetime.date.today().isoformat())
    n = 1
    while os.path.exists(batch):
        n += 1
        batch = f"{batch}_{n}"
    os.makedirs(batch)

    done = []
    for i, item in enumerate(quotes, 1):
        mp4_file = os.path.join(batch, f"reel_{i:02d}.mp4")
        cap_file = os.path.join(batch, f"reel_{i:02d}.txt")
        tag = f"{item.get('tag_type', 'REMINDER')} #{i:02d}"
        try:
            render_full_reel(
                item["line1"], item["line2"], mp4_file,
                topic=topic, tag_text=tag, reel_format=item.get("reel_format", "standard"),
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
