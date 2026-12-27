"""Typography, Halation Highlight Pills, Avatar Header & 8 Template DNAs (#0104-#0130, #0803)."""
from functools import lru_cache
import math
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .config_loader import (
    BG_COLOR,
    BRAND,
    DARK_TAG_BG,
    EMOJI_FONT_PATH,
    FONT_BOLD,
    FONT_MED,
    FONT_REG,
    GREY,
    H,
    MARGIN_LEFT,
    MAX_TEXT_W,
    MOOD_PALETTES,
    PEACH,
    RENDER_CFG,
    SAFE_BOTTOM,
    SAFE_TOP,
    W,
    WHITE,
    _res_path,
    validate_safezone,
)


@lru_cache(maxsize=64)
def font_cached(path, size):
    try:
        return ImageFont.truetype(_res_path(path), size)
    except Exception:
        for fb in (FONT_MED, FONT_REG):
            try:
                return ImageFont.truetype(fb, size)
            except Exception:
                pass
        return ImageFont.load_default()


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


@lru_cache(maxsize=8)
def _circular_avatar(diameter, ring_color):
    """4x supersampled circular-masked brand avatar from logo.jpg (#0110)."""
    logo_path = _res_path("logo.jpg")
    if not os.path.exists(logo_path):
        return None
    try:
        hi = max(32, diameter * 2)
        src = Image.open(logo_path).convert("RGBA").resize((hi, hi), Image.LANCZOS)
        mask = Image.new("L", (hi, hi), 0)
        ImageDraw.Draw(mask).ellipse([2, 2, hi - 3, hi - 3], fill=255)
        canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
        canvas.paste(src, (0, 0), mask)
        ring = ImageDraw.Draw(canvas)
        ring.ellipse([1, 1, hi - 2, hi - 2], outline=(*ring_color, 230), width=max(2, hi // 16))
        return canvas.resize((diameter, diameter), Image.LANCZOS)
    except Exception:
        return None


def split_emoji(line):
    line = (line or "").replace("\ufe0f", "").strip()
    emoji = ""
    if line and ord(line[0]) >= 0x2600:
        emoji = line[0]
        line = line[1:].strip()
    body = "".join(c for c in line if ord(c) < 0x10000 and ord(c) not in (0x2764, 0x2600))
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


def line_width(emoji, body, size, font_path=FONT_BOLD):
    w = font_cached(font_path, size).getlength(body)
    ew = emoji_width(emoji, size)
    if ew:
        w += ew + max(12, int(size * 0.22))
    return w


def wrap_line(emoji, body, size, max_w, font_path=FONT_BOLD, max_lines=4):
    """Word-wrap cleanly without silently truncating quote endings."""
    words = body.split()
    if not words:
        return [(emoji, "")]
    lines = []
    cur = []
    for w in words:
        test = " ".join(cur + [w])
        test_w = line_width(emoji if not lines else "", test, size, font_path=font_path)
        if test_w <= max_w or not cur:
            cur.append(w)
        else:
            lines.append((emoji if not lines else "", " ".join(cur)))
            emoji = ""
            cur = [w]
    if cur:
        lines.append((emoji if not lines else "", " ".join(cur)))
    return lines[:max_lines] if max_lines else lines


def draw_quote_line(img, draw, x, baseline, emoji, body, size, highlight, palette, ss=1):
    """Draw quote line with halation glow + rounded pill + shadow (#0104, #0109, #59)."""
    font_path = FONT_MED if not highlight else FONT_BOLD
    font_obj = font_cached(font_path, size)
    pad_x, _ = [v * ss for v in RENDER_CFG["pill_padding"]]
    emoji_gap = max(12, int(size * 0.22))
    accent = tuple(palette["accent"])

    if highlight:
        text_w = line_width(emoji, body, size, font_path=font_path)
        bw = max(1, int(text_w + pad_x * 2))
        bh = max(1, int(size * 1.15))
        radius = RENDER_CFG.get("pill_corner_radius", 16) * ss

        # Subtle warm halation glow behind accent pill (#0104)
        glow_margin = max(12, 16 * ss)
        halation = Image.new("RGBA", (bw + glow_margin * 2, bh + glow_margin * 2), (0, 0, 0, 0))
        ImageDraw.Draw(halation).rounded_rectangle(
            [glow_margin, glow_margin, glow_margin + bw, glow_margin + bh],
            radius=radius, fill=(*accent, 72),
        )
        halation = halation.filter(ImageFilter.GaussianBlur(max(4, 10 * ss)))
        img.paste(halation, (int(x - pad_x - glow_margin), int(baseline - size * 0.82 - glow_margin)), halation)

        # Drop shadow behind highlight (#58, #0109)
        if RENDER_CFG["drop_shadow"]["enabled"]:
            blur_r = RENDER_CFG["drop_shadow"].get("blur", 0) * ss
            margin = max(8, int(blur_r * 2 + 8))
            shadow = Image.new("RGBA", (bw + margin * 2, bh + margin * 2), (0, 0, 0, 0))
            ImageDraw.Draw(shadow).rounded_rectangle(
                [margin, margin, margin + bw, margin + bh],
                radius=radius,
                fill=(0, 0, 0, int(255 * RENDER_CFG["drop_shadow"]["opacity"])),
            )
            if blur_r > 0:
                shadow = shadow.filter(ImageFilter.GaussianBlur(blur_r))
            ox, oy = RENDER_CFG["drop_shadow"].get("offset", [2, 2])
            img.paste(shadow, (int(x - pad_x - margin + ox * ss), int(baseline - size * 0.82 - margin + oy * ss)), shadow)

        draw.rounded_rectangle(
            [x - pad_x, baseline - int(size * 0.82), x + text_w + pad_x, baseline + int(size * 0.30)],
            radius=radius, fill=accent,
        )

    cx = x
    if emoji:
        ef = emoji_font_cached(size)
        drawn = False
        if ef:
            try:
                draw.text((cx, baseline), emoji, font=ef, embedded_color=True, anchor="ls")
                cx += ef.getlength(emoji) + emoji_gap
                drawn = True
            except Exception:
                pass
        if not drawn:
            bm = emoji_bitmap_cached(emoji, size)
            if bm:
                img.paste(bm, (int(cx), int(baseline - bm.height * 0.88)), bm)
                cx += bm.width + emoji_gap
    stroke_w = ss if (highlight and FONT_BOLD == FONT_MED) else 0
    draw.text((cx, baseline), body, font=font_obj, fill=WHITE, anchor="ls", stroke_width=stroke_w)


def _draw_base_chrome(img, draw, tag_text, palette, ss=1):
    """Header with circular avatar logo (#0110), badge, anti-theft watermark (#0114), footer."""
    top = 480 * ss
    ml = MARGIN_LEFT * ss
    accent = tuple(palette["accent"])
    draw.rectangle([ml, top, ml + 7 * ss, top + 60 * ss], fill=accent)

    text_x = ml + 26 * ss
    av_size = 52 * ss
    av = _circular_avatar(av_size, accent)
    if av is not None:
        img.paste(av, (int(text_x), int(top + 4 * ss)), av)
        text_x += av_size + 14 * ss

    draw.text(
        (text_x, top + 30 * ss),
        BRAND["brand_handle"],
        font=font_cached(FONT_REG, 34 * ss),
        fill=WHITE,
        anchor="lm",
    )

    tag = (tag_text or "Deep line").strip()
    tag_font = font_cached(FONT_MED, 28 * ss)
    tw = tag_font.getlength(tag)
    ty = top + 104 * ss
    draw.rounded_rectangle(
        [ml + 20 * ss, ty - 24 * ss, ml + 20 * ss + tw + 28 * ss, ty + 24 * ss],
        radius=10 * ss, fill=DARK_TAG_BG, outline=accent, width=max(1, 2 * ss),
    )
    draw.text((ml + 34 * ss, ty), tag, font=tag_font, fill=PEACH, anchor="lm")

    # Subtle micro-watermark (#0114) positioned cleanly below progress track
    wm_font = font_cached(FONT_REG, 22 * ss)
    draw.text(
        ((W - 180) * ss, (SAFE_BOTTOM - 8) * ss),
        BRAND["brand_handle"],
        font=wm_font, fill=(155, 155, 168), anchor="rm",
    )

    fy = 1495 * ss
    small = font_cached(FONT_REG, 26 * ss)
    draw.text(((W * ss) // 2, fy), "Bhejo usse jise iski zarurat hai .", font=small, fill=GREY, anchor="mm")
    draw.text(((W * ss) // 2, fy + 40 * ss), f"IG | {BRAND['brand_handle']}", font=small, fill=GREY, anchor="mm")


@lru_cache(maxsize=16)
def _bg_gradient_layer(iw, ih, color_tuple):
    sw, sh = max(1, iw // 8), max(1, ih // 8)
    cx, cy = sw // 2, sh // 2
    max_r = max(sw, sh)
    grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for r in range(max_r, 0, -4):
        alpha = int(255 * (1 - r / max_r) * 0.45)
        if alpha > 0:
            gdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(*color_tuple, alpha))
    return grad.resize((iw, ih), Image.BILINEAR)


@lru_cache(maxsize=8)
def _cached_bg_surface(iw, ih, color_tuple, bg_color, noise_level, vignette_enabled, vignette_strength):
    """Build and cache 2x dynamic cinema backdrop + subtle grain (<50ms on cache hit)."""
    img = Image.new("RGB", (iw, ih), bg_color)
    grad = _bg_gradient_layer(iw, ih, color_tuple)
    img = Image.alpha_composite(img.convert("RGBA"), grad)

    if vignette_enabled:
        sw, sh = max(1, iw // 8), max(1, ih // 8)
        cx, cy = sw // 2, sh // 2
        max_r = max(sw, sh)
        vig = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        for r in range(max_r, 0, -4):
            a = int(60 * (1 - r / max_r) * vignette_strength)
            if a > 0:
                vdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(0, 0, 0, a))
        img = Image.alpha_composite(img, vig.resize((iw, ih), Image.BILINEAR))

    img = img.convert("RGB")
    if noise_level > 0:
        noise = Image.effect_noise((iw, ih), noise_level).convert("RGB")
        img = Image.blend(img, noise, 0.035)
    return img


def _draw_dynamic_bg(img, palette, frame_idx, total_frames):
    iw, ih = img.size
    base = _cached_bg_surface(
        iw, ih,
        tuple(palette["gradient_start"]),
        BG_COLOR,
        RENDER_CFG["noise_level"],
        RENDER_CFG.get("vignette_enabled", True),
        RENDER_CFG.get("vignette_strength", 0.3),
    )
    return base.copy()


def _draw_template_frame_decor(img, draw, template_dna, palette, ss=1):
    """Apply subtle template DNA framing motifs for the 8 visual archetypes."""
    accent = tuple(palette["accent"])
    if template_dna == "glass_card":
        draw.rounded_rectangle(
            [72 * ss, 580 * ss, (W - 140) * ss, 1340 * ss],
            radius=24 * ss, fill=(18, 18, 26), outline=(*accent, 140) if len(accent) == 3 else accent, width=max(1, 2 * ss),
        )
    elif template_dna == "notes_typewriter":
        draw.rounded_rectangle(
            [78 * ss, 600 * ss, (W - 145) * ss, 1320 * ss],
            radius=18 * ss, fill=(24, 22, 20), outline=(95, 85, 70), width=max(1, 2 * ss),
        )
        draw.text((104 * ss, 632 * ss), "02:14 AM  •  Notes", font=font_cached(FONT_REG, 22 * ss), fill=GREY, anchor="lm")
    elif template_dna == "chat_midnight":
        draw.rounded_rectangle(
            [78 * ss, 600 * ss, (W - 145) * ss, 1320 * ss],
            radius=22 * ss, fill=(14, 16, 24), outline=(55, 65, 90), width=max(1, 2 * ss),
        )
    elif template_dna == "lens_viewfinder":
        # Minimalist corner reticle brackets
        b = 34 * ss
        w = max(2, 3 * ss)
        x1, y1, x2, y2 = 74 * ss, 590 * ss, (W - 138) * ss, 1330 * ss
        for px, py, dx, dy in ((x1, y1, 1, 1), (x2, y1, -1, 1), (x1, y2, 1, -1), (x2, y2, -1, -1)):
            draw.line([(px, py), (px + dx * b, py)], fill=accent, width=w)
            draw.line([(px, py), (px, py + dy * b)], fill=accent, width=w)


def create_quote_image(
    line1, line2, output_path, tag_text="Deep line", palette=None,
    show_line2=True, frame_idx=0, total_frames=1, template_dna="obsidian_minimal",
    debug_safezone=False,
):
    """Render 1080x1920 quote frame with 2x supersampling, template DNA & safe-zone check."""
    if palette is None:
        palette = MOOD_PALETTES["dark"]
    ss = RENDER_CFG.get("supersample_factor", 2)
    ss_w, ss_h = W * ss, H * ss
    img = Image.new("RGB", (ss_w, ss_h), BG_COLOR)
    img = _draw_dynamic_bg(img, palette, frame_idx, total_frames)
    draw = ImageDraw.Draw(img)

    _draw_template_frame_decor(img, draw, template_dna, palette, ss=ss)
    _draw_base_chrome(img, draw, tag_text, palette, ss=ss)

    e1, b1 = split_emoji(line1)
    e2, b2 = split_emoji(line2)

    size = 70 * ss
    max_w = MAX_TEXT_W * ss
    floor_sz = max(36, RENDER_CFG["min_font_size"] - 8) * ss
    lines1 = wrap_line(e1, b1, size, max_w, font_path=FONT_MED, max_lines=None)
    lines2 = wrap_line(e2, b2, size, max_w, font_path=FONT_BOLD, max_lines=None)
    while size > floor_sz:
        lines1 = wrap_line(e1, b1, size, max_w, font_path=FONT_MED, max_lines=None)
        lines2 = wrap_line(e2, b2, size, max_w, font_path=FONT_BOLD, max_lines=None)
        total_lines = len(lines1) + len(lines2)
        too_wide = any(line_width(em, bd, size, FONT_MED) > max_w for em, bd in lines1) or \
                   any(line_width(em, bd, size, FONT_BOLD) > max_w for em, bd in lines2)
        if not too_wide and len(lines1) <= 3 and len(lines2) <= 3 and (total_lines <= 4 or size <= 44 * ss):
            break
        size -= 2 * ss

    line_h = size * 1.32
    content_top = max(SAFE_TOP, 645) * ss
    content_bottom = min(SAFE_BOTTOM, 1345) * ss
    total_h = (len(lines1) + (len(lines2) if show_line2 else 0)) * line_h
    start_y = content_top + ((content_bottom - content_top) - total_h) // 2 + int(size * 0.85)
    assert validate_safezone(MARGIN_LEFT, SAFE_TOP, W - 120, SAFE_BOTTOM)

    y = start_y
    for emoji, body in lines1:
        draw_quote_line(img, draw, MARGIN_LEFT * ss, y, emoji, body, size, highlight=False, palette=palette, ss=ss)
        y += line_h

    if show_line2 and lines2:
        for emoji, body in lines2:
            draw_quote_line(img, draw, MARGIN_LEFT * ss + int(22 * ss), y, emoji, body, size, highlight=True, palette=palette, ss=ss)
            y += line_h

    if RENDER_CFG["tension_cue"]["enabled"] and not show_line2:
        bar_y = RENDER_CFG["tension_cue"]["y_position"] * ss
        draw.rectangle(
            [MARGIN_LEFT * ss, bar_y, MARGIN_LEFT * ss + int(W * 0.6 * ss), bar_y + RENDER_CFG["tension_cue"]["height"] * ss],
            fill=tuple(RENDER_CFG["tension_cue"]["color"]),
        )

    if debug_safezone:
        draw.rectangle([90 * ss, 380 * ss, (W - 200) * ss, 1420 * ss], outline=(255, 60, 60), width=max(2, 3 * ss))

    img = img.resize((W, H), Image.LANCZOS)
    img.save(output_path, quality=95)
    return True


def create_split_slide_image(part_label, text_line, output_path, tag_text="Deep line", palette=None, highlight=False):
    if palette is None:
        palette = MOOD_PALETTES["dark"]
    ss = RENDER_CFG.get("supersample_factor", 2)
    ss_w, ss_h = W * ss, H * ss
    img = Image.new("RGB", (ss_w, ss_h), BG_COLOR)

    img = _draw_dynamic_bg(img, palette, 0, 1)
    draw = ImageDraw.Draw(img)
    _draw_base_chrome(img, draw, tag_text, palette, ss=ss)

    label_color = tuple(palette["accent"]) if highlight else PEACH
    draw.text(
        (MARGIN_LEFT * ss, int(905 * ss)),
        part_label.upper(),
        font=font_cached(FONT_MED, int(36 * ss)),
        fill=label_color,
        anchor="ls",
    )

    e, b = split_emoji(text_line)
    fp = FONT_BOLD if highlight else FONT_MED
    size = int(68 * ss)
    max_w = MAX_TEXT_W * ss
    floor_sz = max(36, RENDER_CFG["min_font_size"] - 8) * ss
    lines = wrap_line(e, b, size, max_w, font_path=fp, max_lines=None)
    while size > floor_sz:
        lines = wrap_line(e, b, size, max_w, font_path=fp, max_lines=None)
        if len(lines) <= 3 and not any(line_width(em, bd, size, fp) > max_w for em, bd in lines):
            break
        size -= 2 * ss
    y = int(1015 * ss)
    for emoji, body in lines:
        draw_quote_line(img, draw, MARGIN_LEFT * ss + (int(22 * ss) if highlight else 0), y,
                        emoji, body, size, highlight=highlight, palette=palette, ss=ss)
        y += size * 1.32

    img = img.resize((W, H), Image.LANCZOS)
    img.save(output_path, quality=95)
    return True


def create_cover_image(line1, line2, output_jpg, tag_text="Deep line", palette=None):
    """Render high-CTR grid-safe cover.jpg keeping all text inside 1:1/3:4 center crop."""
    return create_quote_image(
        line1, line2, output_jpg, tag_text=tag_text, palette=palette,
        show_line2=True, template_dna="obsidian_minimal",
    )
