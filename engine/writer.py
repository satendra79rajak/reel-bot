"""AI Writer, 12-Archetype Hook Engine & Adversary Critic Pass (#0001-#0020, #0803)."""
import json
import os
import random
import re
import time

from .config_loader import (
    CAPTION_CFG,
    FORMAT_CFG,
    GEMINI_CFG,
    HOOKS_CFG,
    SAFETY_CFG,
    SEO_CFG,
    TEMPLATE_DNAS,
)

_client = None
_discovered_models = None

DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
BANNED_TAGS = set(SEO_CFG.get("banned_tags", []))
AVOID_RECENT = 15

HOOK_ARCHETYPES_12 = [
    "Pattern-Interrupt",
    "Contrarian Truth",
    "Unspoken Rule",
    "Confession",
    "Nostalgia",
    "Micro-story",
    "Hot Take",
    "Question",
    "Dark Mirror",
    "2 AM Truth",
    "Before-vs-After",
    "Hard Pill",
]

CRITIC_PROMPT = """
You are a ruthless viral content critic for @lensbysatendra Instagram Reels.
Rate each quote strictly on: hook strength (0-10), retention potential (0-10),
emotional punch (0-10), originality (0-10), shareability (0-10). Penalize clichés.
Return ONLY JSON:
[{"index": 0, "scores": {"hook": 8, "retention": 7, "punch": 9, "originality": 6, "share": 8}, "total": 38}]
"""


def get_text_models(client=None):
    """Return configured text models plus live generateContent models as fallback."""
    global _discovered_models
    configured = list(GEMINI_CFG.get("text_models") or [])
    for m in GEMINI_CFG.get("fallback_models") or []:
        if m not in configured:
            configured.append(m)
    if _discovered_models is None and client is not None:
        found = []
        try:
            for m in client.models.list():
                name = getattr(m, "name", "") or ""
                if name.startswith("models/"):
                    name = name[len("models/"):]
                actions = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
                if actions and "generateContent" not in actions:
                    continue
                low = name.lower()
                if "gemini" not in low:
                    continue
                if any(bad in low for bad in ("embedding", "tts", "image", "imagen", "veo", "live", "audio", "robotics", "computer-use")):
                    continue
                found.append(name)
        except Exception:
            found = []
        found.sort(key=lambda s: (
            0 if "hydrogen" in s.lower() else (1 if "flash" in s.lower() else (2 if "neon" in s.lower() else 3)),
            s,
        ))
        _discovered_models = found
    merged = list(configured)
    for m in (_discovered_models or []):
        if m not in merged:
            merged.append(m)
    return merged


def get_client():
    global _client
    if _client is None:
        from google import genai
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key and os.path.exists("api_key.txt"):
            with open("api_key.txt", "r", encoding="utf-8") as f:
                key = f.read().strip()
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set.")
        _client = genai.Client(api_key=key)
    return _client


def passes_safety(text):
    lower = (text or "").lower()
    for kw in SAFETY_CFG.get("self_harm_keywords", []):
        if kw in lower:
            return False
    return True


def _valid(item):
    if not isinstance(item, dict):
        return False
    line1 = str(item.get("line1", "")).strip()
    line2 = str(item.get("line2", "")).strip()
    caption = str(item.get("caption", "")).strip()
    if not (line1 and line2 and caption):
        return False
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
    if DEVANAGARI_RE.search(line1) or DEVANAGARI_RE.search(line2):
        return False
    if not passes_safety(line1) or not passes_safety(line2) or not passes_safety(caption):
        return False
    return True


def run_critic_pass(quotes):
    """Score batch with Gemini critic (or return top 12 on graceful fallback)."""
    if len(quotes) <= 12:
        return quotes
    try:
        client = get_client()
        summary = "\n".join(
            f"{i}: {q['line1']} / {q['line2']} (Archetype: {q.get('hook_archetype', '?')})"
            for i, q in enumerate(quotes)
        )
        models = get_text_models(client)
        scores = None
        for model in models:
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=f"{CRITIC_PROMPT}\nQuotes:\n{summary}",
                    config={
                        "temperature": GEMINI_CFG["critic_temperature"],
                        "top_p": GEMINI_CFG["critic_top_p"],
                        "response_mime_type": "application/json",
                    },
                )
                scores = json.loads(resp.text)
                if scores:
                    break
            except Exception:
                continue
        if not scores:
            return quotes[:12]
        score_map = {}
        if isinstance(scores, list):
            for s in scores:
                if isinstance(s, dict):
                    idx = s.get("index")
                    if isinstance(idx, int) and 0 <= idx < len(quotes):
                        score_map[idx] = s.get("total", 0)
        scored = [(q, score_map.get(i, 0)) for i, q in enumerate(quotes)]
        scored.sort(key=lambda x: x[1], reverse=True)
        return [q for q, _ in scored[:12]]
    except Exception:
        return quotes[:12]


def pick_hashtags(topic, mood, format_type):
    tiers = SEO_CFG["hashtag_tiers"]
    per = SEO_CFG["per_reel"]
    picked = []
    for tier in ("broad", "mid", "niche"):
        pool = [h for h in tiers[tier] if h not in BANNED_TAGS]
        random.shuffle(pool)
        picked.extend(pool[:per[tier]])
    if format_type == "carousel5":
        picked.append("carousel")
    if mood:
        picked.append(mood)
    return " ".join(f"#{h}" for h in picked[:7])


def build_voiceover_ssml(line1, line2):
    """Build SSML script with 600ms dramatic silence before punchline (#0314)."""
    clean1 = re.sub(r"[^\w\s,.?!'-]", "", str(line1 or "")).strip()
    clean2 = re.sub(r"[^\w\s,.?!'-]", "", str(line2 or "")).strip()
    return f"<speak>{clean1}<break time='600ms'/>{clean2}</speak>"


def assign_template_dna(mood="dark", reel_format="standard", explicit=None):
    """Select an appropriate visual template DNA from the 8 Phase-2 templates."""
    if explicit and explicit in TEMPLATE_DNAS:
        return explicit
    fmt_map = {
        "split": "split_contrast",
        "list3": "listicle_3pt",
        "question": "chat_midnight",
        "carousel5": "notes_typewriter",
    }
    if reel_format in fmt_map and fmt_map[reel_format] in TEMPLATE_DNAS:
        return fmt_map[reel_format]
    mood_defaults = {
        "dark": ["obsidian_minimal", "lens_viewfinder", "broll_cinema"],
        "motivation": ["obsidian_minimal", "glass_card", "broll_cinema"],
        "sad": ["notes_typewriter", "broll_cinema", "glass_card"],
        "heartbreak": ["chat_midnight", "notes_typewriter", "broll_cinema"],
        "peace": ["glass_card", "broll_cinema", "obsidian_minimal"],
    }
    pool = mood_defaults.get(mood or "dark", TEMPLATE_DNAS)
    return random.choice(pool)


def get_12_quotes(topic, avoid=None, winner_hooks=None, occasion=None, word_range=None):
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
            f"  - \"{h.get('line1', '')}\" / \"{h.get('line2', '')}\" "
            f"(Topic: {h.get('topic', '')}, Viral: {h.get('viral_score', 0)})"
            for h in winner_hooks[:3]
        )
        winner_text = (
            "WINNING HOOKS (clone emotion/rhythm/style for 33% of batch):\n"
            f"{hooks_str}\n"
        )

    occasion_text = ""
    if occasion:
        occasion_text = (
            f"SPECIAL OCCASION: {occasion.get('name', '')} — {occasion.get('prompt_hint', '')}\n"
        )

    archetypes = list(dict.fromkeys(list(HOOKS_CFG.get("archetypes", [])) + HOOK_ARCHETYPES_12))
    random.shuffle(archetypes)
    batch_archetypes = archetypes[:6]

    word_guidance = "10-18 (standard)"
    if isinstance(word_range, (list, tuple)) and len(word_range) == 2:
        word_guidance = f"{word_range[0]}-{word_range[1]} (historically optimal on this page)"

    prompt = f"""
Topic: "{topic}"
{occasion_text}{winner_text}{avoid_text}
Instagram page @lensbysatendra — generate 16 viral Hindi/Hinglish quotes (Roman script, NO Devanagari).
Each quote must have EXACTLY these fields (strict JSON):
- line1: Setup (3-8 words, strong 0.3s pattern-interrupt hook, optional emoji like 🚩 ⚜️ 🗿)
- line2: Punchline (3-8 words, emotional payoff / twist)
- caption: Line 1 hook MUST be < {CAPTION_CFG.get('hook_under_chars', 105)} chars (raw emotional insight, no clichés). Body: 1-2 tight Roman Hinglish lines with searchable keywords (`hindi shayari`, `deep quotes`, `zindagi`) + ONE natural Share/Save nudge. Include EXACTLY 5 niche hashtags (never use banned or generic spam tags).
- first_comment: Authentic 1-line Hinglish debate/confession/tag-a-friend prompt people actually reply to (no robotic English survey phrasing).
- reel_format: one of {list(FORMAT_CFG.keys())} per distribution.
- template_dna: one of {TEMPLATE_DNAS}.
- tag_type: "REMINDER" | "LIFE RULE" | "DEEP LINE"
- hook_archetype: assigned per quote from {batch_archetypes}
- series_tag: optional episodic tag like "SILENT RULE 04/30" (#61)
- polarizing: true/false (20% true for hot takes #67)

Constraints:
- Total words {word_guidance}, 5-8 (micro format #189)
- NO Devanagari script (#114)
- NO banned hashtags: {", ".join(BANNED_TAGS)}
- Distinct emotional tone per quote
- Micro-story captions on 40% of reels (#66)

Output ONLY valid JSON array. No markdown, no explanations.
"""
    client = get_client()
    models = get_text_models(client)
    collected = []
    for attempt in range(3):
        for model in models:
            try:
                print(f"  Generating quotes with {model} (attempt {attempt + 1})...")
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={
                        "temperature": GEMINI_CFG["creative_temperature"],
                        "top_p": GEMINI_CFG["creative_top_p"],
                        "response_mime_type": "application/json",
                    },
                )
                data = json.loads(resp.text)
                for q in data:
                    if _valid(q):
                        if q.get("template_dna") not in TEMPLATE_DNAS:
                            q["template_dna"] = assign_template_dna(reel_format=q.get("reel_format", "standard"))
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

    final = run_critic_pass(collected)
    print(f"  Critic selected {len(final)} quotes from {len(collected)} candidates")
    return final


def remix_quote(line1, line2, topic=""):
    prompt = f"""
Remix this viral quote for @lensbysatendra (fresh wording, same punch):
Line 1: {line1}
Line 2: {line2}
Topic: {topic or "Mindset"}

Output strict JSON with: line1, line2, caption, first_comment, reel_format, template_dna, tag_type.
Roman script only. Total words 10-18.
"""
    client = get_client()
    for model in get_text_models(client):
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
            item = json.loads(resp.text)
            if isinstance(item, list):
                item = item[0]
            if _valid(item):
                if item.get("template_dna") not in TEMPLATE_DNAS:
                    item["template_dna"] = assign_template_dna(reel_format=item.get("reel_format", "standard"))
                return item
        except Exception as e:
            print(f"  remix {model} fail: {str(e)[:120]}")
            time.sleep(1)
    raise RuntimeError("Remix generation failed.")
