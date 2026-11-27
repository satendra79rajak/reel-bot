import os
import json
import time
import subprocess
import csv
import sys
import datetime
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

TEXT_MODELS = ["gemini-3.1-flash-lite", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-2.5-flash"]

W, H = 1080, 1920
RED = (214, 31, 58)          # #D61F3A
PEACH = (217, 139, 106)      # #D98B6A
WHITE = (255, 255, 255)
GREY = (150, 150, 150)
LEFT = int(W * 0.09)         # ~9% left margin
MAX_TEXT_W = W - LEFT * 2

_EMOJI_CANDIDATES = [
    r"C:\Windows\Fonts\seguiemj.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "NotoColorEmoji.ttf",                                    # project folder (GitHub Actions / Linux)
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
]
EMOJI_FONT_PATH = next((p for p in _EMOJI_CANDIDATES if os.path.exists(p)), "")

for needed in ["Poppins-Bold.ttf", "Poppins-Medium.ttf", "Poppins-Regular.ttf", "bgm.mp3"]:
    if not os.path.exists(needed):
        print(f"ERROR: '{needed}' folder me nahi mili. Pehle use lensbysatendra folder me rakho.")
        raise SystemExit

_font_cache = {}
def font(path, size):
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(path, size)
    return _font_cache[key]


# ---------- Quotes (Gemini text) ----------
def _valid(item):
    return (isinstance(item, dict)
            and str(item.get("line1", "")).strip()
            and str(item.get("line2", "")).strip()
            and str(item.get("caption", "")).strip())


def get_12_quotes(topic, avoid=None):
    avoid_text = ""
    if avoid:
        avoid_text = ("    Ye quotes pehle ban chuke hain, inhe ya inse milte-julte quotes repeat mat karo:\n"
                      + "\n".join(f"    - {a}" for a in avoid[:40]) + "\n")
    prompt = f"""
    Topic: "{topic}"
    Instagram page @lensbysatendra ke liye {NUM_REELS} viral Hindi/Hinglish deep mindset quotes likho (Roman script me, Devanagari nahi).
    Har quote strictly 2 chhoti lines me hona chahiye (max 5-7 words per line):
    - line1: Setup line (agar suit kare to shuru me ek emoji jaise 🚩, ⚜️, ya 🗿 lagao).
    - line2: Punchline (ye red highlight box me jayegi).
    - caption: Viral Hinglish caption + hashtags.
    Saare {NUM_REELS} quotes ek dusre se alag hone chahiye.
{avoid_text}
    Output strictly valid JSON list format me do, aur kuch mat likho:
    [
      {{"line1": "...", "line2": "...", "caption": "..."}}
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
                collected += [q for q in data if (q["line1"], q["line2"]) not in seen]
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
                    result = tmp.resize((max(1, int(tmp.width * scale)), max(1, int(tmp.height * scale))),
                                        Image.LANCZOS)
                break
            except Exception:
                continue
    _emoji_img_cache[key] = result
    return result


def split_emoji(line):
    line = line.replace("\ufe0f", "").strip()
    emoji = ""
    if line and ord(line[0]) >= 0x2600:
        emoji = line[0]
        line = line[1:].strip()
    body = "".join(c for c in line if ord(c) < 0x2600)
    return emoji, body.strip()


def emoji_width(emoji, size):
    """Emoji ki width (0 agar emoji draw nahi ho sakta)."""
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


def create_quote_image(line1, line2, output_path):
    img = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    # --- Header: red bar + handle ---
    top = 700
    draw.rectangle([LEFT, top, LEFT + 7, top + 60], fill=RED)
    draw.text((LEFT + 26, top + 30), "@lensbysatendra",
              font=font("Poppins-Regular.ttf", 34), fill=WHITE, anchor="lm")

    # --- Category tag ---
    draw.text((LEFT + 26, top + 100), "Deep line",
              font=font("Poppins-Medium.ttf", 30), fill=PEACH, anchor="lm")

    # --- Quote lines (dono ek hi size me, single line me fit) ---
    e1, b1 = split_emoji(line1)
    e2, b2 = split_emoji(line2)
    size = 64
    while size > 30 and (line_width(e1, b1, size) > MAX_TEXT_W - 44 or line_width(e2, b2, size) > MAX_TEXT_W - 44):
        size -= 2

    draw_quote_line(img, draw, LEFT, 960, e1, b1, size, highlight=False)
    draw_quote_line(img, draw, LEFT + 22, 1085, e2, b2, size, highlight=True)

    # --- Footer (83% height, centered) ---
    fy = int(H * 0.83)
    small = font("Poppins-Regular.ttf", 28)
    draw.text((W // 2, fy), "Follow for more .", font=small, fill=GREY, anchor="mm")
    draw.text((W // 2, fy + 46), "IG | @lensbysatendra .", font=small, fill=GREY, anchor="mm")

    img.save(output_path)
    return True


# ---------- Video (FFmpeg) ----------
def make_reel_mp4(image_path, audio_path, output_mp4, duration=5):
    cmd = [
        FFMPEG_PATH, "-y", "-loop", "1", "-i", image_path,
        "-i", audio_path, "-c:v", "libx264", "-t", str(duration),
        "-r", "30", "-pix_fmt", "yuv420p", "-vf", "scale=1080:1920",
        "-c:a", "aac", "-shortest", output_mp4,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("  FFmpeg error:", result.stderr[-400:])
        return False
    return True


# ---------- Main ----------
def new_batch_dir():
    """Har run ka alag folder: reels_queue/2026-11-28, same din dobara run ho to _2, _3..."""
    base = os.path.join("reels_queue", datetime.date.today().isoformat())
    path, n = base, 1
    while os.path.exists(path):
        n += 1
        path = f"{base}_{n}"
    os.makedirs(path)
    return path


if __name__ == "__main__":
    os.makedirs("reels_queue", exist_ok=True)

    # Option: python make_reels_1.py quotes.json  -> API ke bina, ready quotes se banao
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            quotes = [q for q in json.load(f) if _valid(q)][:NUM_REELS]
        print(f"{sys.argv[1]} se {len(quotes)} quotes load hue.")
    else:
        with open("Topics.txt", "r", encoding="utf-8") as f:
            topic = f.readline().strip()
        if not topic:
            print("ERROR: Topics.txt khali hai!")
            raise SystemExit
        print(f"Topic: {topic} -> {NUM_REELS} reels ban rahi hain...")
        quotes = get_12_quotes(topic)

    batch = new_batch_dir()
    total = len(quotes)
    done = []

    for i, item in enumerate(quotes, 1):
        img_file = os.path.join(batch, f"reel_{i:02d}.png")
        mp4_file = os.path.join(batch, f"reel_{i:02d}.mp4")
        cap_file = os.path.join(batch, f"reel_{i:02d}.txt")

        print(f"[{i}/{total}] {item['line1']} / {item['line2']}")
        try:
            create_quote_image(item["line1"], item["line2"], img_file)
        except Exception as e:
            print("  Image error:", e)
            continue

        if make_reel_mp4(img_file, "bgm.mp3", mp4_file, duration=5):
            with open(cap_file, "w", encoding="utf-8") as cf:
                cf.write(item["caption"])
            done.append((os.path.basename(mp4_file), item["caption"]))
            print(f"[{i}/{total}] Done! Video ready: {mp4_file}")

    # manifest: scheduler isi se video + caption uthayega
    with open(os.path.join(batch, "manifest.csv"), "w", encoding="utf-8-sig", newline="") as mf:
        w = csv.writer(mf)
        w.writerow(["video", "caption"])
        w.writerows(done)

    print(f"Sab ho gaya! {len(done)}/{total} reels '{batch}' folder me hain.")
