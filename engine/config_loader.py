"""Shared configuration, dataclasses, and asset preflight for reel-bot engine (#0803)."""
from dataclasses import dataclass, field
import json
import os
from typing import Optional

import imageio_ffmpeg
from PIL import ImageFont

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _res_path(rel):
    if not rel:
        return rel
    if os.path.exists(rel):
        return rel
    cand = os.path.join(ROOT_DIR, rel)
    return cand if os.path.exists(cand) else rel


with open(_res_path("brand_config.json"), "r", encoding="utf-8") as _bf:
    BRAND = json.load(_bf)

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


def _pick_font(primary, *fallbacks):
    for p in (primary, *fallbacks):
        rp = _res_path(p)
        if rp and os.path.exists(rp):
            return rp
    return _res_path(primary)


FONT_REG = _pick_font(BRAND["fonts"]["regular"], BRAND["fonts"]["medium"])
FONT_MED = _pick_font(BRAND["fonts"]["medium"], BRAND["fonts"]["regular"])
FONT_BOLD = _pick_font(BRAND["fonts"]["bold"], BRAND["fonts"]["medium"], BRAND["fonts"]["regular"])

EMOJI_CANDIDATES = [_res_path(p) for p in BRAND["fonts"]["emoji_candidates"]]
EMOJI_FONT_PATH = next((p for p in EMOJI_CANDIDATES if p and os.path.exists(p)), "")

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

TEMPLATE_DNAS = BRAND.get("template_dnas") or [
    "obsidian_minimal",
    "broll_cinema",
    "glass_card",
    "notes_typewriter",
    "chat_midnight",
    "split_contrast",
    "listicle_3pt",
    "lens_viewfinder",
]

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
_ASSETS_CHECKED = False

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


@dataclass
class QuoteSpec:
    line1: str
    line2: str
    caption: str = ""
    first_comment: str = ""
    reel_format: str = "standard"
    template_dna: str = "obsidian_minimal"
    tag_type: str = "REMINDER"
    hook_archetype: str = "Unspoken Rule"
    topic: str = ""
    mood: str = "dark"
    voiceover_script: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class RenderResult:
    ok: bool
    output_mp4: str
    audio_path: str
    duration_sec: float = 0.0
    cover_jpg: Optional[str] = None
    template_dna: str = "obsidian_minimal"


def detect_mood(topic):
    t = (topic or "").lower()
    for mood, kws in MOOD_KEYWORDS.items():
        if any(k in t for k in kws):
            return mood
    return "dark"


def validate_safezone(x1, y1, x2, y2):
    """Assert bounding box sits inside IG 2026 UI safe zone (#0106)."""
    return x1 >= 60 and y1 >= 340 and x2 <= (W - 100) and y2 <= 1560


def _check_assets(raise_on_error=True):
    """Preflight verification for required typography fonts, BGM & configs (#0101)."""
    global _ASSETS_CHECKED
    errors = []
    font_map = {
        "bold": BRAND["fonts"]["bold"],
        "medium": BRAND["fonts"]["medium"],
        "regular": BRAND["fonts"]["regular"],
    }
    for role, rel in font_map.items():
        path = _res_path(rel)
        if not path or not os.path.exists(path):
            errors.append(f"Missing {role} font: {rel}")
            continue
        try:
            ImageFont.truetype(path, 32)
        except Exception as e:
            errors.append(f"Unreadable {role} font ({rel}): {e}")

    bgm_dir = _res_path("bgm")
    has_bgm = (
        os.path.isdir(bgm_dir)
        and any(f.lower().endswith(".mp3") for f in os.listdir(bgm_dir))
    ) or os.path.exists(_res_path("bgm.mp3"))
    if not has_bgm:
        errors.append("No BGM .mp3 files found in bgm/ or bgm.mp3")

    if errors and raise_on_error:
        raise FileNotFoundError("Asset preflight failed: " + "; ".join(errors))
    if not errors:
        _ASSETS_CHECKED = True
    return errors
