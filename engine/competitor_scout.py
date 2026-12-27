"""Competitor Viral Scout & Rolling 2-Page Quote/BGM Engine.

Implements:
- Ordered page list normalization (handles URLs & @usernames)
- Paginated Meta Business Discovery scanning (supports 25-30+ historical reels)
- 3-tier adaptive outlier ranking (20k spike pages + 1M+ consistent pages)
- Strict 60-day quote cooldown across pages (hash + shingle cosine similarity)
- Verbatim on-screen/caption quote extraction (no AI quote remixing)
- Word/character/script gate rejecting quotes that overflow the reel box
- Competitor BGM extraction with exact reel duration matching + SQLite/Cloudinary caching
- AI-only caption + hashtag generation for @lensbysatendra
"""
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.parse

import requests

from core.learning import _text_shingles, cosine_similarity
import db as db_mod
import ig_api as ig_mod
from logging_setup import logger

from .config_loader import (
    CAPTION_CFG,
    FFMPEG_PATH,
    GEMINI_CFG,
    TEMPLATE_DNAS,
    _res_path,
    detect_mood,
)
from .writer import (
    BANNED_TAGS,
    DEVANAGARI_RE,
    assign_template_dna,
    get_client,
    get_text_models,
    passes_safety,
)

DEFAULT_COMPETITORS_FILE = "competitors.json"
HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_DEAD_MODELS = set()
_COOLDOWN_UNTIL = {}
_PREFERRED_MODEL = None


def _utcnow_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def normalize_ig_handle(raw):
    """Extract clean lowercase Instagram handle from URL, @mention, or bare name."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "instagram.com" in s.lower() or s.lower().startswith(("http://", "https://")):
        try:
            parsed = urllib.parse.urlparse(s if "://" in s else f"https://{s}")
            parts = [p for p in parsed.path.split("/") if p]
            if not parts:
                return ""
            if parts[0].lower() in ("reel", "reels", "p", "tv", "stories", "explore"):
                return ""
            s = parts[0]
        except Exception:
            return ""
    s = s.lstrip("@").strip().strip("/").lower()
    return s if HANDLE_RE.match(s) else ""


def load_competitor_config(path=DEFAULT_COMPETITORS_FILE):
    """Load competitors.json config with normalized unique ordered page handles."""
    fpath = _res_path(path)
    if not fpath or not os.path.exists(fpath):
        return None
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        logger.warning("competitors config load failed: %s", e)
        return None

    pages = []
    seen = set()
    for entry in raw.get("pages") or []:
        h = normalize_ig_handle(entry)
        if h and h not in seen:
            seen.add(h)
            pages.append(h)

    raw["pages"] = pages
    raw.setdefault("enabled", True)
    raw.setdefault("quotes_per_page_per_day", 2)
    raw.setdefault("quote_cooldown_days", 60)
    raw.setdefault("max_quote_words", 22)
    raw.setdefault("min_quote_words", 5)
    raw.setdefault("max_quote_chars", 135)
    raw.setdefault("min_duration_sec", 4.0)
    raw.setdefault("max_duration_sec", 35.0)
    raw.setdefault("min_render_duration_sec", 5.5)
    raw.setdefault("max_render_duration_sec", 8.5)
    raw.setdefault("outlier_tier1_ratio", 2.5)
    raw.setdefault("outlier_tier2_ratio", 1.2)
    raw.setdefault("scan_media_limit", 60)
    raw.setdefault("max_candidates_per_page", 10)
    raw.setdefault("max_bgm_cache_bytes", 1572864)
    return raw


def _quote_hash(line1, line2):
    norm = re.sub(r"\s+", " ", f"{line1 or ''} {line2 or ''}".strip().lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:20]


def is_media_on_cooldown(db, source_media_id, cooldown_days=60):
    """Check whether a specific competitor media_id was used within cooldown_days."""
    if not source_media_id:
        return False
    cutoff = db_mod._utcnow_iso_minus_days(cooldown_days)
    row = db.execute(
        "SELECT 1 FROM competitor_used_quotes WHERE source_media_id=? AND used_at>=? LIMIT 1",
        (str(source_media_id), cutoff),
    ).fetchone()
    return bool(row)


def is_quote_on_cooldown(db, source_media_id, line1, line2, cooldown_days=60, sim_threshold=0.68):
    """Enforce strict N-day no-repeat guard across competitor media IDs and quote text."""
    cutoff = db_mod._utcnow_iso_minus_days(cooldown_days)
    if is_media_on_cooldown(db, source_media_id, cooldown_days=cooldown_days):
        return True

    qh = _quote_hash(line1, line2)
    row = db.execute(
        "SELECT 1 FROM competitor_used_quotes WHERE quote_hash=? AND used_at>=? LIMIT 1",
        (qh, cutoff),
    ).fetchone()
    if row:
        return True

    cand_vec = _text_shingles(f"{line1 or ''} {line2 or ''}")
    if not cand_vec:
        return True

    recent_comp = db.execute(
        "SELECT quote_text FROM competitor_used_quotes WHERE used_at>=? ORDER BY id DESC LIMIT 400",
        (cutoff,),
    ).fetchall()
    for r in recent_comp:
        if cosine_similarity(cand_vec, _text_shingles(r["quote_text"])) >= sim_threshold:
            return True

    recent_reels = db.execute(
        "SELECT line1, line2 FROM reels WHERE status IN ('pending','processing','done') "
        "AND COALESCE(posted_at, publish_at, updated_at) >= ? ORDER BY id DESC LIMIT 300",
        (cutoff,),
    ).fetchall()
    for r in recent_reels:
        if cosine_similarity(cand_vec, _text_shingles(f"{r['line1'] or ''} {r['line2'] or ''}")) >= sim_threshold:
            return True

    return False


def record_used_quote(db, source_handle, source_media_id, line1, line2):
    """Record a selected competitor quote so it stays locked for the cooldown window."""
    text = re.sub(r"\s+", " ", f"{line1 or ''} {line2 or ''}".strip())
    db.execute(
        "INSERT INTO competitor_used_quotes(source_handle, source_media_id, quote_hash, quote_text, used_at) "
        "VALUES(?,?,?,?,?)",
        (source_handle, str(source_media_id or ""), _quote_hash(line1, line2), text, _utcnow_iso()),
    )


_PROFANITY_RE = re.compile(
    r"\b(fuck|fucking|bitch|shit|asshole|bastard|dickhead|chutiya|madarchod|bhosd\w*|gandu|randi|harami)\b",
    re.IGNORECASE,
)
_NON_QUOTE_JUNK = (
    "follow for more", "link in bio", "dm for credit", "subscribe",
    "peak from marvel", "wait for the end", "watch till end",
    "part 2 in", "comment link", "save for later only", "repost from",
)
_SPAM_GENERIC_TAGS = {"#viral", "#fyp", "#explore", "#explorepage", "#foryou", "#foryoupage", "#trending", "#instagood", "#lifestyle", "#vibes"}


def clean_quote_punctuation(text):
    """Strip OCR/scraping noise (~, leading bullets/quotes/spaces) without changing words."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    s = re.sub(r"^[~\|\*\-•\s]+", "", s)
    s = re.sub(r"\.\.+!+", "..!", s)
    return s.strip()


def validate_quote_fit(line1, line2, cfg_comp):
    """Reject empty, profanity, meme captions, Devanagari, watermarks, or oversized quotes."""
    l1 = clean_quote_punctuation(line1)
    l2 = clean_quote_punctuation(line2)
    if not l1 or not l2:
        return False, "empty"

    # Reject leftover competitor handle tags, profanity, or meme clip captions
    combined = f"{l1} {l2}".strip()
    low = combined.lower()
    if re.search(r"@[a-z0-9._]{2,}", low):
        return False, "contains_handle"
    if _PROFANITY_RE.search(combined):
        return False, "profanity"
    if any(bad in low for bad in _NON_QUOTE_JUNK):
        return False, "cta_or_meme_junk"

    # Must contain actual meaningful letters (reject thin 5-word scraps & emoji captions)
    alpha_chars = sum(1 for ch in combined if ch.isalpha())
    if alpha_chars < 24:
        return False, "too_short_alpha"

    if DEVANAGARI_RE.search(combined):
        return False, "devanagari"

    words = combined.split()
    min_w = int(cfg_comp.get("min_quote_words", 5))
    max_w = int(cfg_comp.get("max_quote_words", 22))
    max_c = int(cfg_comp.get("max_quote_chars", 135))
    if len(words) < min_w or len(words) > max_w or len(combined) > max_c:
        return False, f"length({len(words)}w/{len(combined)}c)"

    if not passes_safety(l1) or not passes_safety(l2):
        return False, "safety"

    return True, "ok"


def fetch_page_reels_discovery(cfg, token, username, limit=60):
    """Fetch recent + historical reels for a public IG Business/Creator page via Business Discovery."""
    ig_id = cfg.get("ig_user_id") or "me"
    if not token or cfg.get("_host", "graph.instagram.com") != "graph.facebook.com":
        # Business Discovery runs on graph.facebook.com; probe if caller passed graph.instagram.com
        pass

    disc_cfg = {**cfg, "_host": "graph.facebook.com"}
    base_fields = "id,caption,media_type,media_product_type,media_url,like_count,comments_count,permalink,timestamp"
    fields_with_views = f"{base_fields},view_count"

    def _call(after_cursor=None, include_views=True):
        f_list = fields_with_views if include_views else base_fields
        if after_cursor:
            expr = f"business_discovery.username({username}){{followers_count,media.after({after_cursor}).limit(25){{{f_list}}}}}"
        else:
            expr = f"business_discovery.username({username}){{followers_count,media.limit(25){{{f_list}}}}}"
        return ig_mod.ig_request("GET", disc_cfg, token, ig_id, params={"fields": expr})

    reels = []
    after = None
    use_views = True
    pages_fetched = 0
    while len(reels) < limit and pages_fetched < 4:
        pages_fetched += 1
        try:
            data = _call(after_cursor=after, include_views=use_views)
        except Exception as e:
            if use_views and ("view_count" in str(e) or "100" in str(e)):
                use_views = False
                data = _call(after_cursor=after, include_views=False)
            else:
                raise

        bd = data.get("business_discovery") or {}
        media = bd.get("media") or {}
        batch = media.get("data") or []
        if not batch:
            break
        for item in batch:
            mtype = (item.get("media_type") or "").upper()
            mpt = (item.get("media_product_type") or "").upper()
            if mpt == "REELS" or mtype == "VIDEO":
                reels.append(item)
        after = ((media.get("paging") or {}).get("cursors") or {}).get("after")
        if not after:
            break

    return reels[:limit]


def score_and_rank_reels(reels, cfg_comp):
    """Score reels with 3-tier adaptive outlier ranking (20k spike + 1M+ consistent pages)."""
    if not reels:
        return []

    use_views = sum(1 for r in reels if (r.get("view_count") or 0) > 0) >= max(3, len(reels) // 3)
    metrics = []
    for r in reels:
        likes = int(r.get("like_count") or 0)
        comments = int(r.get("comments_count") or 0)
        views = int(r.get("view_count") or 0)
        m = views if (use_views and views > 0) else (likes + comments * 5)
        metrics.append((r, max(1, m), likes, comments))

    med = statistics.median(m for _, m, _, _ in metrics) or 1.0
    t1_ratio = float(cfg_comp.get("outlier_tier1_ratio", 2.5))
    t2_ratio = float(cfg_comp.get("outlier_tier2_ratio", 1.2))

    scored = []
    for r, m, likes, comments in metrics:
        ratio = m / max(1.0, float(med))
        c_ratio = min(comments / max(1.0, float(likes)), 0.25)
        eng_boost = 1.0 + c_ratio * 3.0
        if ratio >= t1_ratio:
            tier = 1
        elif ratio >= t2_ratio:
            tier = 2
        else:
            tier = 3

        has_media = 1 if r.get("media_url") else 0
        # Rank Tier (1 > 2 > 3) FIRST so viral Tier-1 outliers aren't buried under Tier-3 flops
        score = ratio * eng_boost
        scored.append({
            **r,
            "_metric": m,
            "_median": med,
            "_ratio": round(ratio, 2),
            "_tier": tier,
            "_has_media": has_media,
            "_score": round(score, 4),
        })

    scored.sort(key=lambda x: (x["_tier"], -x["_has_media"], -x["_score"]))
    return scored


def _probe_video_audio_info(video_path):
    """Return (duration_sec, has_non_silent_audio) using ffprobe/ffmpeg."""
    dur = 0.0
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            r = subprocess.run(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "json", video_path],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
            dur = float((json.loads(r.stdout).get("format") or {}).get("duration") or 0.0)
        except Exception:
            dur = 0.0
    if dur <= 0:
        r = subprocess.run(
            [FFMPEG_PATH, "-i", video_path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if m:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

    # Reject completely silent / corrupted audio streams via volumedetect
    vr = subprocess.run(
        [FFMPEG_PATH, "-i", video_path, "-af", "volumedetect", "-f", "null", os.devnull],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
    )
    info = vr.stderr or ""
    has_audio = "Audio:" in info
    mean_m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", info)
    if mean_m and float(mean_m.group(1)) < -65.0:
        has_audio = False
    return round(dur, 2), has_audio


def download_and_extract_assets(media_url, work_dir, cfg_comp):
    """Download competitor MP4, extract exact-length MP3 + 3 OCR keyframes."""
    mp4_path = os.path.join(work_dir, "src.mp4")
    mp3_path = os.path.join(work_dir, "src_bgm.mp3")
    max_dl = 45 * 1024 * 1024

    with requests.get(media_url, stream=True, timeout=45) as resp:
        resp.raise_for_status()
        total = 0
        with open(mp4_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_dl:
                    raise RuntimeError("Source reel exceeds 45MB limit")
                f.write(chunk)

    raw_dur, has_audio = _probe_video_audio_info(mp4_path)
    min_d = float(cfg_comp.get("min_duration_sec", 4.0))
    max_d = float(cfg_comp.get("max_duration_sec", 35.0))
    if raw_dur < min_d or raw_dur > max_d:
        raise RuntimeError(f"Reel duration {raw_dur}s outside [{min_d}, {max_d}]s")

    # Extract 3 keyframes (20%, 50%, 80%) for accurate on-screen quote OCR
    frames = []
    for idx, pct in enumerate((0.20, 0.50, 0.80)):
        ts = max(0.2, min(raw_dur - 0.2, raw_dur * pct))
        fpath = os.path.join(work_dir, f"frame_{idx}.jpg")
        subprocess.run(
            [FFMPEG_PATH, "-y", "-ss", f"{ts:.2f}", "-i", mp4_path, "-vframes", "1", "-vf", "scale=540:-2", fpath],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        if os.path.exists(fpath) and os.path.getsize(fpath) > 512:
            frames.append(fpath)

    min_render = float(cfg_comp.get("min_render_duration_sec", 5.5))
    max_render = float(cfg_comp.get("max_render_duration_sec", 8.5))
    out_dur = round(max(min_render, min(raw_dur, max_render)), 2)

    bgm_bytes = None
    if has_audio:
        # When source clip is long, take the energetic hook slice (skip 1s fade-in if >11s)
        ss_off = 1.5 if raw_dur > max_render + 3.0 else 0.0
        r = subprocess.run(
            [
                FFMPEG_PATH, "-y", "-ss", f"{ss_off:.2f}", "-t", f"{out_dur:.2f}",
                "-i", mp4_path, "-vn", "-acodec", "libmp3lame", "-b:a", "128k", mp3_path,
            ],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0 and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1024:
            max_bytes = int(cfg_comp.get("max_bgm_cache_bytes", 1572864))
            if os.path.getsize(mp3_path) <= max_bytes:
                with open(mp3_path, "rb") as af:
                    bgm_bytes = af.read()

    return out_dur, frames, bgm_bytes


def _split_verbatim_two_lines(text):
    """Split a verbatim quote cleanly into balanced line1 & line2 without altering words."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return "", ""
    # Prefer existing explicit newline/break if already split nicely
    if "\n" in (text or "").strip():
        parts = [re.sub(r"\s+", " ", p.strip()) for p in text.strip().splitlines() if p.strip()]
        if len(parts) >= 2:
            mid = len(parts) // 2
            return " ".join(parts[:mid]), " ".join(parts[mid:])

    words = clean.split()
    if len(words) <= 2:
        return clean, ""
    mid = (len(words) + 1) // 2
    return " ".join(words[:mid]), " ".join(words[mid:])


def extract_verbatim_quote(caption, frame_paths=None):
    """Extract EXACT word-for-word quote (NO remixing) from keyframes or caption."""
    client = get_client()
    from google.genai import types

    contents = []
    if frame_paths:
        for fp in frame_paths[:3]:
            with open(fp, "rb") as f:
                contents.append(types.Part.from_bytes(data=f.read(), mime_type="image/jpeg"))

    prompt = (
        "You are transcribing an Instagram quote reel and writing a fresh caption for @lensbysatendra.\n"
        f"Original Caption context:\n{(caption or '')[:800]}\n\n"
        "TASK:\n"
        "1. Read the main quote shown ON SCREEN in the video frames (or from the caption if frames have no quote).\n"
        "2. Keep the EXACT quote wording word-for-word (DO NOT remix, rephrase, improve, or translate meaning).\n"
        "3. SCRIPT RULE: Output MUST use Roman/Latin alphabet only. If the original quote is in Hindi Devanagari script, transliterate the exact same Hindi words phonetically into Roman Hinglish (e.g. 'जो बदल जाए वो यार कैसा' -> 'Jo badal jaye wo yaar kaisa'), with ZERO word changes.\n"
        "4. EXCLUDE all @usernames, leading `~` or bullet symbols, watermarks, 'follow for more', 'save this', 'tag someone', and #hashtags from line1/line2.\n"
        "5. Split the EXACT quote naturally into `line1` (setup) and `line2` (punchline).\n"
        "6. Also write a high-retention `caption` for @lensbysatendra:\n"
        f"   - Line 1 MUST be a raw emotional observation under {CAPTION_CFG.get('hook_under_chars', 105)} chars (no generic hype like 'Stay positive' or 'Attitude is everything').\n"
        "   - Body: 1-2 short Hinglish lines weaving searchable terms (`hindi shayari`, `deep quotes`, `zindagi sach`) + ONE natural Share/Save nudge (e.g. 'Unhe bhejo jo bina bole samajhte hain' or 'Save karlo jab man bhari ho').\n"
        f"   - End with EXACTLY 5 niche hashtags (never use #viral #fyp #trending #explore #lifestyle #vibes or {', '.join(BANNED_TAGS)}).\n"
        "   - Write `first_comment`: natural conversational Hinglish prompt people actually reply to (e.g. 'Sach batao — haan ya na?', 'Us 1 insaan ka naam ya pehla letter likho 👇').\n"
        "7. Set `has_voiceover_speech` true ONLY if visual subtitles clearly show long multi-speaker conversation/podcast dialogue instead of a standalone quote.\n"
        "8. Set `valid_quote` false if there is no meaningful life/mindset/shayari quote (e.g. reject casual clip titles like 'Peak from marvel', movie edits, profanity, or random emojis).\n\n"
        "Output strict JSON ONLY:\n"
        '{"valid_quote": true/false, "line1": "...", "line2": "...", "mood": "dark|motivation|sad|peace|heartbreak", "caption": "...", "first_comment": "...", "has_voiceover_speech": false}'
    )
    contents.append(prompt)

    for model in _ordered_models(client):
        try:
            time.sleep(1.0)
            resp = client.models.generate_content(
                model=model,
                contents=contents,
                config={
                    "temperature": 0.2,
                    "response_mime_type": "application/json",
                },
            )
            _mark_model_ok(model)
            data = json.loads(resp.text)
            if isinstance(data, list) and data:
                data = data[0]
            if not isinstance(data, dict) or not data.get("valid_quote"):
                return None
            if data.get("has_voiceover_speech"):
                return None
            l1 = clean_quote_punctuation(data.get("line1") or "")
            l2 = clean_quote_punctuation(data.get("line2") or "")
            if l1 and not l2:
                l1, l2 = _split_verbatim_two_lines(l1)
            mood = (data.get("mood") or "dark").strip().lower()
            if mood not in ("dark", "motivation", "sad", "peace", "heartbreak"):
                mood = detect_mood(f"{l1} {l2}")
            ai_cap = (data.get("caption") or "").strip()
            ai_fc = (data.get("first_comment") or "").strip()
            return {"line1": l1, "line2": l2, "mood": mood, "caption": ai_cap, "first_comment": ai_fc}
        except Exception as e:
            _mark_model_err(model, e)
            logger.warning("extract_verbatim_quote %s fail: %s", model, str(e)[:120])
    return None


def _ordered_models(client):
    """Prioritize last working Gemini flash model; cap to 3 models to prevent timeout loops."""
    now = time.time()
    all_m = [
        m for m in get_text_models(client)
        if m not in _DEAD_MODELS and _COOLDOWN_UNTIL.get(m, 0) <= now
    ]
    if not all_m:
        all_m = [m for m in get_text_models(client) if m not in _DEAD_MODELS][:3]
    # Prefer lightweight flash models over slow heavy/thinking models
    all_m.sort(key=lambda s: (
        0 if s == _PREFERRED_MODEL else (1 if "flash" in s.lower() else 2),
        1 if "pro" in s.lower() or "thinking" in s.lower() else 0,
    ))
    return all_m[:3]


def _mark_model_ok(model):
    global _PREFERRED_MODEL
    _PREFERRED_MODEL = model
    _COOLDOWN_UNTIL.pop(model, None)


def _mark_model_err(model, err):
    msg = str(err).lower()
    if "404" in msg or "not_found" in msg or "no longer available" in msg:
        _DEAD_MODELS.add(model)
    elif "429" in msg or "503" in msg or "resource_exhausted" in msg or "unavailable" in msg:
        _COOLDOWN_UNTIL[model] = time.time() + 45.0


def _sanitize_caption_tags(caption):
    """Strip spam hashtags and enforce max 5 targeted niche hashtags."""
    tags = re.findall(r"#[A-Za-z0-9_]+", caption or "")
    body = re.sub(r"#[A-Za-z0-9_]+", "", caption or "").strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    clean_tags = []
    for t in tags:
        tl = t.lower()
        if tl in _SPAM_GENERIC_TAGS or tl.lstrip("#") in BANNED_TAGS:
            continue
        if tl not in [c.lower() for c in clean_tags]:
            clean_tags.append(t)
    if len(clean_tags) < 3:
        for fb in ("#hindishayari", "#hindiquotes", "#deepquotes", "#kadwasach", "#silentmindset"):
            if fb not in [c.lower() for c in clean_tags]:
                clean_tags.append(fb)
            if len(clean_tags) >= 5:
                break
    return f"{body}\n\n{' '.join(clean_tags[:5])}".strip()


def generate_ai_caption_for_quote(line1, line2, mood="dark"):
    """Generate fresh @lensbysatendra caption & natural Hinglish first_comment WITHOUT altering the quote."""
    try:
        client = get_client()
        prompt = (
            f'Write an engaging Instagram Reels caption for @lensbysatendra for this exact quote (DO NOT change the quote):\n'
            f'Quote: "{line1} {line2}"\nMood: {mood}\n\n'
            f'Requirements:\n'
            f'- Line 1 MUST hook emotionally under {CAPTION_CFG.get("hook_under_chars", 105)} chars (Roman Hinglish, zero clichés like "Stay positive" or "Attitude is everything")\n'
            f'- Body: 1-2 tight Hinglish lines weaving natural search terms (`hindi shayari`, `deep quotes`, `zindagi`) + ONE natural Share/Save nudge\n'
            f'- End with EXACTLY 5 niche hashtags (never use #viral #fyp #trending #lifestyle #vibes or {", ".join(BANNED_TAGS)})\n'
            f'- `first_comment`: natural 1-line Hinglish prompt viewers reply to quickly (no corporate/HR English questions)\n\n'
            f'Output strict JSON ONLY: {{"caption": "...", "first_comment": "..."}}'
        )
        for model in _ordered_models(client):
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={
                        "temperature": GEMINI_CFG["creative_temperature"],
                        "top_p": GEMINI_CFG["creative_top_p"],
                        "response_mime_type": "application/json",
                    },
                )
                _mark_model_ok(model)
                d = json.loads(resp.text)
                if isinstance(d, list) and d:
                    d = d[0]
                cap = _sanitize_caption_tags((d.get("caption") or "").strip())
                fc = (d.get("first_comment") or "").strip()
                if cap and not DEVANAGARI_RE.search(cap) and passes_safety(cap):
                    return cap[:2100], fc[:300]
            except Exception as e:
                _mark_model_err(model, e)
                continue
    except Exception:
        pass

    return (
        f"Jo baat dil par lagti hai, wahi sabse gehri hoti hai.\n"
        f"Unhe bhejo jo bina bole samajh jaate hain.\n\n"
        f"#hindishayari #hindiquotes #deepquotes #kadwasach #{mood}quotes",
        "Sach batao — kis kis ke saath ye ho chuka hai? Haan ya na 👇",
    )


def _save_bgm_cache(db, cache_key, bgm_bytes, dur_sec, cfg=None):
    """Store extracted competitor BGM bytes safely in SQLite (and optional Cloudinary backup)."""
    cloud_pid = ""
    cloud_url = ""
    db.execute(
        "INSERT OR REPLACE INTO competitor_bgm_cache(cache_key, bgm_bytes, duration_sec, cloudinary_public_id, cloudinary_url, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (cache_key, bgm_bytes, float(dur_sec), cloud_pid, cloud_url, _utcnow_iso()),
    )
    return cache_key


def _pick_from_page(cfg, db, token, handle, want_count, cfg_comp):
    """Scan one competitor page and return up to `want_count` vetted exact-quote items."""
    picks = []
    try:
        raw_reels = fetch_page_reels_discovery(cfg, token, handle, limit=int(cfg_comp.get("scan_media_limit", 60)))
    except Exception as e:
        logger.warning("competitor scan fail @%s: %s", handle, str(e)[:180])
        return picks

    ranked = score_and_rank_reels(raw_reels, cfg_comp)
    cooldown_days = int(cfg_comp.get("quote_cooldown_days", 60))
    max_try = int(cfg_comp.get("max_candidates_per_page", 10))
    tried = 0

    for item in ranked:
        if len(picks) >= want_count or tried >= max_try:
            break
        mid = str(item.get("id") or "")
        cap = item.get("caption") or ""
        murl = (item.get("media_url") or "").strip()

        if mid and is_media_on_cooldown(db, mid, cooldown_days=cooldown_days):
            continue
        tried += 1

        dur_sec = None
        bgm_bytes = None
        frames = []
        with tempfile.TemporaryDirectory() as td:
            if murl:
                try:
                    dur_sec, frames, bgm_bytes = download_and_extract_assets(murl, td, cfg_comp)
                except Exception as e:
                    logger.info("skip @%s media %s asset extract: %s", handle, mid, str(e)[:120])
                    if not cap.strip():
                        continue
            elif not cap.strip():
                continue

            q = extract_verbatim_quote(cap, frame_paths=frames)
            if not q:
                continue

            clean_l1 = clean_quote_punctuation(q["line1"])
            clean_l2 = clean_quote_punctuation(q["line2"])
            ok_fit, reason = validate_quote_fit(clean_l1, clean_l2, cfg_comp)
            if not ok_fit:
                logger.info("reject @%s quote %s (%s)", handle, mid, reason)
                continue

            if is_quote_on_cooldown(db, mid, clean_l1, clean_l2, cooldown_days=cooldown_days):
                logger.info("cooldown skip @%s media %s", handle, mid)
                continue

            ai_caption = _sanitize_caption_tags((q.get("caption") or "").strip())
            first_comment = (q.get("first_comment") or "").strip()
            if not ai_caption or DEVANAGARI_RE.search(ai_caption) or not passes_safety(ai_caption):
                ai_caption, first_comment = generate_ai_caption_for_quote(clean_l1, clean_l2, mood=q["mood"])
            else:
                ai_caption = ai_caption[:2100]
                first_comment = first_comment[:300] or "Sach batao — agree ya disagree? 👇"
            cache_key = ""
            bgm_label = ""
            if bgm_bytes and dur_sec:
                cache_key = f"comp_{handle}_{mid}_{hashlib.sha1(murl.encode()).hexdigest()[:6]}"
                _save_bgm_cache(db, cache_key, bgm_bytes, dur_sec, cfg=cfg)
                bgm_label = f"comp_{handle}.mp3"

            record_used_quote(db, handle, mid, clean_l1, clean_l2)
            # Add smart format diversity: ~25% crisp 'split' contrast reels when 2-part lines are strong
            fmt_choice = "standard"
            if len(clean_l1.split()) >= 4 and len(clean_l2.split()) >= 4 and (tried % 4 == 0):
                fmt_choice = "split"
            tdna = assign_template_dna(q["mood"], fmt_choice)
            logger.info(
                "picked @%s media %s (tier=%s ratio=%s dur=%ss fmt=%s bgm=%s): %s / %s",
                handle, mid, item.get("_tier"), item.get("_ratio"), dur_sec,
                fmt_choice, "exact" if cache_key else "pool", clean_l1, clean_l2,
            )
            picks.append({
                "line1": clean_l1,
                "line2": clean_l2,
                "caption": ai_caption,
                "first_comment": first_comment,
                "reel_format": fmt_choice,
                "template_dna": tdna if tdna in TEMPLATE_DNAS else "obsidian_minimal",
                "tag_type": "DEEP LINE",
                "_topic": f"@{handle}",
                "_mood": q["mood"],
                "target_duration": dur_sec,
                "competitor_source": f"@{handle}:{mid}",
                "bgm_cache_key": cache_key,
                "bgm_file": bgm_label,
                "_tier": item.get("_tier"),
                "_ratio": item.get("_ratio"),
            })
    return picks


def collect_day_competitor_quotes(cfg, db, token, need_count, cfg_comp=None):
    """Collect quotes for one day using Page #A (2 quotes) + Page #B (2 quotes) rolling cursor."""
    cfg_comp = cfg_comp or load_competitor_config()
    if not cfg_comp or not cfg_comp.get("enabled") or not cfg_comp.get("pages"):
        return []

    pages = cfg_comp["pages"]
    n_pages = len(pages)
    per_page = int(cfg_comp.get("quotes_per_page_per_day", 2))
    cursor = int(db_mod.kv_get(db, "competitor_page_cursor", "0") or 0) % n_pages

    idx_a = cursor
    idx_b = (cursor + 1) % n_pages
    out = []

    want_a = min(per_page, need_count)
    if want_a > 0:
        out.extend(_pick_from_page(cfg, db, token, pages[idx_a], want_a, cfg_comp))

    want_b = min(per_page, max(0, need_count - len(out)))
    if want_b > 0:
        out.extend(_pick_from_page(cfg, db, token, pages[idx_b], want_b, cfg_comp))

    # Reserve scan ONLY if Page A or Page B yielded fewer than needed (e.g. private/failed page)
    step = 2
    while len(out) < need_count and step < min(n_pages, 4):
        r_idx = (cursor + step) % n_pages
        extra = _pick_from_page(cfg, db, token, pages[r_idx], need_count - len(out), cfg_comp)
        out.extend(extra)
        step += 1

    # Always advance pair cursor by 2 (wraps cleanly at end: Last + Page #01)
    next_cursor = (cursor + 2) % n_pages
    db_mod.kv_set(db, "competitor_page_cursor", str(next_cursor))
    db.commit()
    return out[:need_count]
