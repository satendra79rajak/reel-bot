"""Modular reel-bot Phase 2 engine package (#0803)."""
from .config_loader import (
    BRAND, W, H, FPS, SAFE_TOP, SAFE_BOTTOM, MARGIN_LEFT, MARGIN_RIGHT, MAX_TEXT_W,
    BG_COLOR, WHITE, GREY, PEACH, DARK_TAG_BG,
    FONT_REG, FONT_MED, FONT_BOLD, EMOJI_FONT_PATH,
    MOOD_PALETTES, RENDER_CFG, AUDIO_CFG, VIDEO_CFG, FORMAT_CFG, SEO_CFG,
    CAPTION_CFG, GEMINI_CFG, BGM_POOLS, SAFETY_CFG, OUTPUT_CFG, HOOKS_CFG,
    TEMPLATE_DNAS, FFMPEG_PATH, QuoteSpec, RenderResult,
    _res_path, _check_assets, detect_mood, validate_safezone,
)
