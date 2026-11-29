import os
import json
import time
import random
import subprocess
import csv
import sys
import datetime
import tempfile
import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

NUM_REELS = 12

# ---------- Setup ----------
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
_client = None


def get_client():
    """Gemini client sirf tab banta hai jab quotes API se chahiye."""
    global _client
    if _client is None:
        from google import genai
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key and os.path.exists("api_key.txt"):
            with open("api_key.txt", "r", encoding="utf-8") as f:
                key = f.read().strip()
        if not key:
            print("ERROR: api_key.txt khali/missing hai (ya GEMINI_API_KEY set karo).")
            raise SystemExit
        _client = genai.Client(api_key=key)
    return _client


TEXT_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
]

W, H = 1080, 1920
RED = (214, 31, 58)          # #D61F3A
PEACH = (217, 139, 106)      # #D98B6A
WHITE = (255, 255, 255)
GREY = (150, 150, 150)
DARK_TAG_BG = (28, 16, 20)
LEFT = int(W * 0.09)         # ~9% left margin
MAX_TEXT_W = W - LEFT * 2

_EMOJI_CANDIDATES = [
    r"C:\Windows\Fonts\seguiemj.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "NotoColorEmoji.ttf",                                    # project folder (GitHub Actions / Linux)
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
]
EMOJI_FONT_PATH = next((p for p in _EMOJI_CANDIDATES if os.path.exists(p)), "")

_font_cache = {}


def font(path, size):
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(path, size)
    return _font_cache[key]


def _check_assets():
    for needed in ["Poppins-Bold.ttf", "Poppins-Medium.ttf", "Poppins-Regular.ttf"]:
        if not os.path.exists(needed):
            raise RuntimeError(f"'{needed}' folder me nahi mili.")


# ---------- Multi-BGM Mood Mapping ----------
MOOD_KEYWORDS = {
    "heartbreak": ["breakup", "heartbreak", "betrayal", "one-sided", "moving on", "letting go", "ex", "toxic", "memories"],
    "sad": ["sad", "pain", "loneliness", "regret", "overthinking", "late night", "silent", "sacrifice", "crying", "solitude"],
    "motivation": ["hustle", "discipline", "success", "grind", "comeback", "ambition", "hard work", "focus", "consistency", "growth", "monday", "exam", "entrepreneur", "financial"],
    "dark": ["dark psychology", "ego", "self-respect", "boundaries", "alpha", "stoicism", "fake friends", "loyalty", "silence", "detachment"],
    "peace": ["inner peace", "healing", "gratitude", "hope", "faith", "happiness", "kindness", "minimalism", "diwali", "new year", "friendship"],
}


def detect_mood(topic):
    t = (topic or "").lower()
    for mood, kws in MOOD_KEYWORDS.items():
        if any(k in t for k in kws):
            return mood
    return "dark"


def pick_bgm(topic="", mood=None, exclude_bgm=None, bgm_dir="bgm"):
    """bgm/ folder me mood ke hisaab se matching mp3 chuno, fallback: bgm.mp3."""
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


# ---------- Quotes (Gemini text + Winner Cloning + Occasion + SEO + First Comment) ----------
def _valid(item):
    return (
        isinstance(item, dict)
        and str(item.get("line1", "")).strip()
        and str(item.get("line2", "")).strip()
        and str(item.get("caption", "")).strip()
    )


def get_12_quotes(topic, avoid=None, winner_hooks=None, occasion=None):
    avoid_text = ""
    if avoid:
        avoid_text = (
            "    Ye quotes pehle ban chuke hain, inhe ya inse milte-julte quotes repeat mat karo:\n"
            + "\n".join(f"    - {a}" for a in avoid[:40])
            + "\n"
        )

    winner_text = ""
    if winner_hooks:
        hooks_str = "\n".join(
            f"    - {h.get('line1', '')} / {h.get('line2', '')} (Topic: {h.get('topic', '')}, Viral Score: {h.get('viral_score', 0)})"
            for h in winner_hooks[:3]
        )
        winner_text = (
            "    WINNING VIRAL HOOKS (Self-Learning Rule):\n"
            f"{hooks_str}\n"
            "    Ye 3 hooks pichle 7 din me sabse zyada viral gaye hain. "
            f"In {NUM_REELS} quotes me se exact 33.33% (4 quotes) isi emotion, rhythm aur writing style me generate karo.\n"
        )

    occasion_text = ""
    if occasion:
        occasion_text = (
            f"    SPECIAL OCCASION / MOOD: {occasion.get('name', '')} — {occasion.get('prompt_hint', '')}\n"
            "    Is din ke mood aur emotion ke hisaab se deeply relatable quotes likho.\n"
        )

    prompt = f"""
    Topic: "{topic}"
    Instagram page @lensbysatendra ke liye {NUM_REELS} viral Hindi/Hinglish deep mindset quotes likho (Roman script me, Devanagari nahi).
{occasion_text}{winner_text}
    Har quote strictly 2 chhoti lines me hona chahiye (total 10-16 words, max 5-8 words per line):
    - line1: Setup line (agar suit kare to shuru me ek emoji jaise 🚩, ⚜️, ya 🗿 lagao).
    - line2: Punchline (ye crimson red #D61F3A highlight box me 2.0 second par appear hogi).
    - caption: Viral Hinglish caption jisme naturally Instagram SEO keywords shamil hon (jaise: deep Hindi quotes, relatable lines, late night thoughts, silent pain, self growth, mindset) + 4-6 relevant hashtags.
    - first_comment: Ek controversial ya split-opinion sawaal jo reel post hote hi pehle comment me pin hoga (e.g., "Sach bolna behtar hai ya chup rehna? 1 ya 2 comment karo 👇").
    - reel_format: Mostly "standard" rakho, lekin 2-3 quotes ke liye "split" rakho (Part 1: What people see / Part 2: What actually happens curiosity style).
    - tag_type: "REMINDER" ya "LIFE RULE" ya "DEEP LINE".
    Saare {NUM_REELS} quotes ek dusre se alag hone chahiye.
{avoid_text}
    Output strictly valid JSON list format me do, aur kuch mat likho:
    [
      {{"line1": "...", "line2": "...", "caption": "...", "first_comment": "...", "reel_format": "standard", "tag_type": "REMINDER"}}
    ]
    """
    client = get_client()
    collected = []
    for attempt in range(4):
        for m in TEXT_MODELS:
            try:
                print(f"Quotes ke liye {m} try kar rahe hain...")
                response = client.models.generate_content(model=m, contents=prompt)
                clean_json = response.text.replace("```json", "").replace("```", "").strip()
                data = [q for q in json.loads(clean_json) if _valid(q)]
                seen = {(q["line1"], q["line2"]) for q in collected}
                for q in data:
                    if (q["line1"], q["line2"]) not in seen:
                        seen.add((q["line1"], q["line2"]))
                        q.setdefault("first_comment", "Aap is baat se kitna agree karte ho? 1-10 rate karo 👇")
                        q.setdefault("reel_format", "standard")
                        q.setdefault("tag_type", "REMINDER")
                        collected.append(q)
                if len(collected) >= NUM_REELS:
                    return collected[:NUM_REELS]
                print(f"  -> {m}: sirf {len(collected)} valid quotes mile, dobara try...")
            except Exception as e:
                print(f"  -> {m} fail: {str(e)[:120]}")
            time.sleep(3)
        print("Saare models busy the, 20 second ruk ke dobara try karte hain...")
        time.sleep(20)
    if len(collected) >= 1:
        print(f"WARNING: {NUM_REELS} me se sirf {len(collected)} quotes mile.")
        return collected
    raise Exception("Saare text models abhi busy hain, thodi der baad try karein.")


def remix_quote(line1, line2, topic=""):
    """Super-hit reel ke quote ka fresh viral remix version banao."""
    prompt = f"""
    Ye ek viral Instagram quote tha (@lensbysatendra):
    Line 1: {line1}
    Line 2: {line2}
    Topic: {topic or 'Deep mindset'}

    Isi emotion aur hook style me 1 bilkul fresh, naya Hindi/Hinglish remix quote banao (Roman script, Devanagari nahi).
    Purane words copy mat karo, lekin wahi punch aur feel rakho.
    Output strictly valid JSON object me do:
    {{"line1": "...", "line2": "...", "caption": "...", "first_comment": "...", "reel_format": "standard", "tag_type": "REMINDER"}}
    """
    client = get_client()
    for m in TEXT_MODELS:
        try:
            response = client.models.generate_content(model=m, contents=prompt)
            clean_json = response.text.replace("```json", "").replace("```", "").strip()
            item = json.loads(clean_json)
            if isinstance(item, list) and item:
                item = item[0]
            if _valid(item):
                item.setdefault("first_comment", "Sach kadwa hota hai ya chup rehna behtar? Comment karo 👇")
                item.setdefault("reel_format", "standard")
                item.setdefault("tag_type", "REMINDER")
                return item
        except Exception as e:
            print(f"  -> remix {m} fail: {str(e)[:120]}")
            time.sleep(2)
    raise RuntimeError("Remix quote generate nahi ho paya.")


# ---------- Image (Pillow) ----------
def emoji_font(size):
    """Vector emoji font (Windows Segoe) ya None."""
    if not EMOJI_FONT_PATH:
        return None
    try:
        return font(EMOJI_FONT_PATH, size)
    except Exception:
        return None


_emoji_img_cache = {}


def emoji_bitmap(emoji, size):
    """Bitmap emoji fonts (Noto/Apple) ke liye: 109px par render karke size tak chhota karo."""
    key = (emoji, size)
    if key in _emoji_img_cache:
        return _emoji_img_cache[key]
    result = None
    if EMOJI_FONT_PATH:
        for native in (109, 160):
            try:
                f = ImageFont.truetype(EMOJI_FONT_PATH, native)
                tmp = Image.new("RGBA", (native + 40, native + 40), (0, 0, 0, 0))
                ImageDraw.Draw(tmp).text((10, 10), emoji, font=f, embedded_color=True)
                box = tmp.getbbox()
                if box:
                    tmp = tmp.crop(box)
                    scale = (size * 0.95) / max(tmp.height, 1)
                    result = tmp.resize(
                        (max(1, int(tmp.width * scale)), max(1, int(tmp.height * scale))),
                        Image.LANCZOS,
                    )
                break
            except Exception:
                continue
    _emoji_img_cache[key] = result
    return result


def split_emoji(line):
    line = (line or "").replace("\ufe0f", "").strip()
    emoji = ""
    if line and ord(line[0]) >= 0x2600:
        emoji = line[0]
        line = line[1:].strip()
    body = "".join(c for c in line if ord(c) < 0x2600)
    return emoji, body.strip()


def emoji_width(emoji, size):
    if not emoji:
        return 0
    ef = emoji_font(size)
    if ef:
        try:
            return ef.getlength(emoji)
        except Exception:
            pass
    bm = emoji_bitmap(emoji, size)
    return bm.width if bm else 0


def line_width(emoji, body, size):
    w = font("Poppins-Bold.ttf", size).getlength(body)
    ew = emoji_width(emoji, size)
    if ew:
        w += ew + 18
    return w


def draw_quote_line(img, draw, x, baseline, emoji, body, size, highlight):
    bold = font("Poppins-Bold.ttf", size)
    pad_x = 22

    if highlight:
        text_w = line_width(emoji, body, size)
        draw.rectangle(
            [x - pad_x, baseline - int(size * 0.82), x + text_w + pad_x, baseline + int(size * 0.30)],
            fill=RED,
        )

    cx = x
    if emoji:
        ef = emoji_font(size)
        drawn = False
        if ef:
            try:
                draw.text((cx, baseline), emoji, font=ef, embedded_color=True, anchor="ls")
                cx += ef.getlength(emoji) + 18
                drawn = True
            except Exception:
                pass
        if not drawn:
            bm = emoji_bitmap(emoji, size)
            if bm:
                img.paste(bm, (int(cx), int(baseline - bm.height * 0.88)), bm)
                cx += bm.width + 18
    draw.text((cx, baseline), body, font=bold, fill=WHITE, anchor="ls")


def _draw_base_chrome(draw, tag_text="Deep line"):
    """Common @lensbysatendra header, Save-Worthy Reminder/Rule tag, aur footer."""
    top = 690
    draw.rectangle([LEFT, top, LEFT + 7, top + 60], fill=RED)
    draw.text(
        (LEFT + 26, top + 30),
        "@lensbysatendra",
        font=font("Poppins-Regular.ttf", 34),
        fill=WHITE,
        anchor="lm",
    )

    # Save-worthy numbered tag badge (e.g., REMINDER #42 / LIFE RULE #18)
    tag = (tag_text or "Deep line").strip()
    tag_font = font("Poppins-Medium.ttf", 28)
    tw = tag_font.getlength(tag)
    ty = top + 104
    draw.rounded_rectangle(
        [LEFT + 20, ty - 24, LEFT + 20 + tw + 28, ty + 24],
        radius=10,
        fill=DARK_TAG_BG,
        outline=RED,
        width=2,
    )
    draw.text((LEFT + 34, ty), tag, font=tag_font, fill=PEACH, anchor="lm")

    # Footer (83% height, centered)
    fy = int(H * 0.83)
    small = font("Poppins-Regular.ttf", 28)
    draw.text((W // 2, fy), "Save & share this reminder .", font=small, fill=GREY, anchor="mm")
    draw.text((W // 2, fy + 46), "IG | @lensbysatendra .", font=small, fill=GREY, anchor="mm")


def create_quote_image(line1, line2, output_path, tag_text="Deep line", show_line2=True):
    """Standard card render (show_line2=False for 0.0-2.0s buildup frame before beat drop)."""
    _check_assets()
    img = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_base_chrome(draw, tag_text=tag_text)

    e1, b1 = split_emoji(line1)
    e2, b2 = split_emoji(line2)
    size = 64
    while size > 30 and (
        line_width(e1, b1, size) > MAX_TEXT_W - 44
        or line_width(e2, b2, size) > MAX_TEXT_W - 44
    ):
        size -= 2

    draw_quote_line(img, draw, LEFT, 960, e1, b1, size, highlight=False)
    if show_line2:
        draw_quote_line(img, draw, LEFT + 22, 1085, e2, b2, size, highlight=True)

    img.save(output_path)
    return True


def create_split_slide_image(part_label, text_line, output_path, tag_text="LIFE RULE", highlight=False):
    """2-Slide Carousel Split Reel ke liye Part 1 ya Part 2 frame."""
    _check_assets()
    img = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_base_chrome(draw, tag_text=tag_text)

    draw.text(
        (LEFT, 905),
        part_label.upper(),
        font=font("Poppins-Medium.ttf", 30),
        fill=PEACH if not highlight else RED,
        anchor="ls",
    )

    e, b = split_emoji(text_line)
    size = 62
    while size > 30 and line_width(e, b, size) > MAX_TEXT_W - 44:
        size -= 2
    draw_quote_line(img, draw, LEFT + (22 if highlight else 0), 1030, e, b, size, highlight=highlight)

    img.save(output_path)
    return True


# ---------- Micro-Readability Re-watch Duration ----------
def calc_rewatch_duration(line1, line2, is_split=False):
    """10-18 word quotes ke liye 4.5s - 5.5s sweet spot (200% re-watch retention trap)."""
    if is_split:
        return 6.0  # 3.0s Part 1 + 3.0s Part 2
    words = len(f"{line1} {line2}".split())
    dur = 4.5 + min(max(words - 8, 0) * 0.10, 1.0)
    return round(min(max(dur, 4.5), 5.5), 2)


# ---------- Video (FFmpeg: 0.5s Zoom Hook + Fade + Subtle Particles/Vignette + 2.0s Beat Drop) ----------
def make_reel_mp4(image_path, audio_path, output_mp4, duration=5.0, buildup_image_path=None):
    """
    Retention-hacked MP4:
      - 0.0s - 0.5s: Smooth 105% -> 100% zoom-out hook + 0.3s fade-in
      - Subtle moving dust/grain (5-7% feel) + vignette pulse over #000000
      - Exact 2.0s punchline reveal (if buildup_image_path provided) synced with bass/volume beat-drop
    """
    dur = float(duration)
    # 0.5s smooth zoom-out (1.05 -> 1.00 over first 15 frames at 30fps), subtle grain & vignette
    zoom_expr = "if(lt(on,15),1.05-(0.05*on/15),1.0)"
    vf_single = (
        f"scale=1080:1920,"
        f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30,"
        f"noise=alls=4:allf=t+u,"
        f"vignette=angle='PI/5+0.08*sin(2*PI*t/3)',"
        f"fade=t=in:st=0:d=0.3"
    )
    # Audio: 0.0s soft buildup -> 2.0s subtle bass/punch boost
    af = (
        "afade=t=in:st=0:d=1.6,"
        "equalizer=f=85:t=q:w=1.2:g=4.5:enable='gte(t,2.0)',"
        "volume='if(lt(t,2.0),0.82+0.12*(t/2.0),1.05)':eval=frame"
    )

    if buildup_image_path and os.path.exists(buildup_image_path) and dur >= 3.5:
        # 0.0s - 2.0s: buildup frame (line1), 2.0s - end: full frame (line1 + crimson red line2)
        filter_complex = (
            f"[0:v]scale=1080:1920,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30,trim=duration=2.0,setpts=PTS-STARTPTS[v0];"
            f"[1:v]scale=1080:1920,fps=30,trim=duration={max(dur - 2.0, 2.0):.2f},setpts=PTS-STARTPTS[v1];"
            f"[v0][v1]concat=n=2:v=1:a=0,noise=alls=4:allf=t+u,vignette=angle='PI/5+0.08*sin(2*PI*t/3)',fade=t=in:st=0:d=0.3[vout]"
        )
        cmd = [
            FFMPEG_PATH, "-y",
            "-loop", "1", "-t", "2.0", "-i", buildup_image_path,
            "-loop", "1", "-t", f"{max(dur - 2.0, 2.0):.2f}", "-i", image_path,
            "-i", audio_path,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "2:a:0",
            "-af", af,
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-t", f"{dur:.2f}", "-r", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest", output_mp4,
        ]
    else:
        cmd = [
            FFMPEG_PATH, "-y",
            "-loop", "1", "-t", f"{dur:.2f}", "-i", image_path,
            "-i", audio_path,
            "-vf", vf_single,
            "-af", af,
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-t", f"{dur:.2f}", "-r", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest", output_mp4,
        ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("  FFmpeg error:", result.stderr[-400:])
        return False
    return True


def make_split_reel_mp4(part1_img, part2_img, audio_path, output_mp4, part1_dur=3.0, part2_dur=3.0):
    """2-Slide Carousel Split Reel: 3s Part 1 + 3s Part 2 reveal."""
    total_dur = part1_dur + part2_dur
    zoom_expr = "if(lt(on,15),1.05-(0.05*on/15),1.0)"
    filter_complex = (
        f"[0:v]scale=1080:1920,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30,trim=duration={part1_dur:.2f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]scale=1080:1920,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30,trim=duration={part2_dur:.2f},setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0,noise=alls=4:allf=t+u,vignette=angle='PI/5+0.08*sin(2*PI*t/3)',fade=t=in:st=0:d=0.3[vout]"
    )
    af = (
        "afade=t=in:st=0:d=1.5,"
        f"equalizer=f=85:t=q:w=1.2:g=4.5:enable='gte(t,{part1_dur:.2f})',"
        f"volume='if(lt(t,{part1_dur:.2f}),0.84,1.05)':eval=frame"
    )
    cmd = [
        FFMPEG_PATH, "-y",
        "-loop", "1", "-t", f"{part1_dur:.2f}", "-i", part1_img,
        "-loop", "1", "-t", f"{part2_dur:.2f}", "-i", part2_img,
        "-i", audio_path,
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "2:a:0",
        "-af", af,
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-t", f"{total_dur:.2f}", "-r", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-shortest", output_mp4,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("  FFmpeg split error:", result.stderr[-400:])
        return False
    return True


def render_full_reel(line1, line2, output_mp4, topic="", mood=None, bgm_path=None,
                     tag_text="REMINDER #01", reel_format="standard"):
    """High-level helper used by main.py: standard beat-drop reel ya 2-slide split reel."""
    audio = bgm_path or pick_bgm(topic=topic, mood=mood)
    if not audio or not os.path.exists(audio):
        raise RuntimeError("BGM audio file (bgm.mp3 ya bgm/*.mp3) nahi mili.")

    with tempfile.TemporaryDirectory() as td:
        if reel_format == "split":
            p1 = os.path.join(td, "part1.png")
            p2 = os.path.join(td, "part2.png")
            create_split_slide_image("Part 1: What people see", line1, p1, tag_text=tag_text, highlight=False)
            create_split_slide_image("Part 2: What actually happens", line2, p2, tag_text=tag_text, highlight=True)
            ok = make_split_reel_mp4(p1, p2, audio, output_mp4, part1_dur=3.0, part2_dur=3.0)
        else:
            buildup = os.path.join(td, "buildup.png")
            full_img = os.path.join(td, "full.png")
            create_quote_image(line1, line2, buildup, tag_text=tag_text, show_line2=False)
            create_quote_image(line1, line2, full_img, tag_text=tag_text, show_line2=True)
            dur = calc_rewatch_duration(line1, line2, is_split=False)
            ok = make_reel_mp4(full_img, audio, output_mp4, duration=dur, buildup_image_path=buildup)

        if not ok:
            raise RuntimeError("FFmpeg se video render nahi ho payi.")
    return output_mp4, audio


# ---------- Main (Standalone CLI) ----------
def new_batch_dir():
    base = os.path.join("reels_queue", datetime.date.today().isoformat())
    path, n = base, 1
    while os.path.exists(path):
        n += 1
        path = f"{base}_{n}"
    os.makedirs(path)
    return path


if __name__ == "__main__":
    os.makedirs("reels_queue", exist_ok=True)
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            quotes = [q for q in json.load(f) if _valid(q)][:NUM_REELS]
        topic = "Custom"
    else:
        with open("Topics.txt", "r", encoding="utf-8") as f:
            topic = f.readline().strip()
        if not topic:
            print("ERROR: Topics.txt khali hai!")
            raise SystemExit
        quotes = get_12_quotes(topic)

    batch = new_batch_dir()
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
    print(f"Sab ho gaya! {len(done)}/{len(quotes)} reels '{batch}' folder me hain.")