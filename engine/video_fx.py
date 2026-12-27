"""Video Effects, BT.709 H.264 Encoding, FFprobe Validation & Render Orchestrator (#0201-#0240, #0803)."""
import json
import os
import re
import shutil
import subprocess
import tempfile

from .audio_mixer import (
    build_audio_filter,
    get_beat_drop_offset,
    pick_bgm,
    pick_bgm_start_sec,
    synthesize_voiceover,
)
from .config_loader import (
    AUDIO_CFG,
    FFMPEG_PATH,
    FORMAT_CFG,
    FPS,
    MOOD_PALETTES,
    OUTPUT_CFG,
    RENDER_CFG,
    VIDEO_CFG,
    W,
    H,
    _ASSETS_CHECKED,
    _check_assets,
)
from .typography import create_cover_image, create_quote_image, create_split_slide_image


def calc_duration(line1, line2, fmt):
    words = len(f"{line1} {line2}".split())
    dr = FORMAT_CFG.get(fmt, {}).get("duration_range", [6, 11])
    base = dr[0] + (words - 10) * 0.15
    return round(max(dr[0], min(base, dr[1])), 2)


def _video_codec_flags():
    flags = [
        "-c:v", VIDEO_CFG.get("codec", "libx264"),
        "-preset", VIDEO_CFG.get("preset", "veryfast"),
        "-crf", str(VIDEO_CFG.get("crf", 20)),
        "-pix_fmt", VIDEO_CFG.get("pix_fmt", "yuv420p"),
    ]
    if VIDEO_CFG.get("profile"):
        flags.extend(["-profile:v", VIDEO_CFG["profile"]])
    if VIDEO_CFG.get("level"):
        flags.extend(["-level:v", str(VIDEO_CFG["level"])])
    if VIDEO_CFG.get("color_space") == "bt709":
        flags.extend(["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"])
    return flags


def _progress_bar_filter(dur, mood="dark"):
    """Minimalist 4px completion progress bar cleanly above watermark (#0113)."""
    accent_hex = MOOD_PALETTES.get(mood, MOOD_PALETTES["dark"]).get("accent_hex", "#D61F3A").lstrip("#")
    safe_dur = max(0.5, float(dur))
    y_pos = int((RENDER_CFG.get("tension_cue") or {}).get("y_position", 1395))
    return f",drawbox=x=96:y={y_pos}:w='(888)*t/{safe_dur:.2f}':h=4:color=0x{accent_hex}@0.82:t=fill"


def _build_filter_single(buildup_path, full_path, dur, bgm_path, beat_ms, mood="dark", voiceover_idx=None, tempo_shift=1.0):
    # Hit punchline before the ~2.5s swipe-away cliff (1.1s - 1.85s max)
    t0 = min(beat_ms / 1000.0, 1.85, max(0.9, dur * 0.34))
    t1 = max(dur - t0, 1.8)
    n0 = max(1, int(round(t0 * FPS)))
    n1 = max(1, int(round(t1 * FPS)))
    # Continuous smooth camera push across buildup + impulse punch & slow cinema push on reveal
    zoom_expr = (
        f"if(lt(on,{n0}),"
        f"{RENDER_CFG['zoom_start_scale']}-"
        f"({RENDER_CFG['zoom_start_scale']}-{RENDER_CFG['zoom_end_scale']})*on/{n0},"
        f"{RENDER_CFG['zoom_end_scale']})"
    )
    punch_expr = f"1.00+0.028*exp(-pow(on/10,2))+0.045*min(1,on/{n1})"
    pbar = _progress_bar_filter(dur, mood=mood)

    vf = (
        f"[0:v]zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},"
        f"trim=duration={t0:.3f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]zoompan=z='{punch_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},"
        f"trim=duration={t1:.3f},setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0,"
        f"vignette=angle='PI/5':eval=init,"
        f"noise=alls={RENDER_CFG['noise_level']}:allf=t+u"
        f"{pbar}[vout]"
    )
    af = build_audio_filter(2, dur, t0, voiceover_idx=voiceover_idx, tempo_shift=tempo_shift)
    return vf, af


def _build_filter_split(p1_path, p2_path, dur, bgm_path, beat_ms, mood="dark", voiceover_idx=None, tempo_shift=1.0):
    half = dur / 2.0
    nh = max(1, int(round(half * FPS)))
    pbar = _progress_bar_filter(dur, mood=mood)
    z_expr = f"1.01+0.045*min(1,on/{nh})"
    vf = (
        f"[0:v]zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},trim=duration={half:.2f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},trim=duration={half:.2f},setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0,"
        f"vignette=angle='PI/5':eval=init,"
        f"noise=alls={RENDER_CFG['noise_level']}:allf=t+u{pbar}[vout]"
    )
    af = build_audio_filter(2, dur, half, voiceover_idx=voiceover_idx, tempo_shift=tempo_shift)
    return vf, af


def _run_ffmpeg(cmd):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        print(f"  FFmpeg error: {result.stderr[-500:]}")
        return False
    return True


def _probe_duration(mp4_path):
    """Comprehensive FFprobe stream, resolution, audio & duration check (#49, #0209)."""
    min_dur = OUTPUT_CFG.get("min_duration", 4.0)
    req_audio = OUTPUT_CFG.get("require_audio_stream", True)
    if not os.path.exists(mp4_path) or os.path.getsize(mp4_path) < 32 * 1024:
        return False
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            r = subprocess.run([
                ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,duration", "-of", "json", mp4_path,
            ], capture_output=True, text=True, timeout=30)
            data = json.loads(r.stdout)
            stream = data.get("streams", [{}])[0]
            w = int(stream.get("width", 0))
            h = int(stream.get("height", 0))
            d = float(stream.get("duration", 0))
            r2 = subprocess.run([
                ffprobe_bin, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_name", "-of", "json", mp4_path,
            ], capture_output=True, text=True, timeout=30)
            has_audio = len(json.loads(r2.stdout).get("streams", [])) > 0
            return w == W and h == H and d >= min_dur and (has_audio or not req_audio)
        except Exception:
            return False
    try:
        r = subprocess.run([FFMPEG_PATH, "-i", mp4_path], capture_output=True, text=True, timeout=30)
        info = r.stderr or ""
        m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
        d = (int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))) if m_dur else 0.0
        m_res = re.search(r"Video:.*?\b(\d{3,4})x(\d{3,4})\b", info)
        w = int(m_res.group(1)) if m_res else 0
        h = int(m_res.group(2)) if m_res else 0
        has_audio = "Audio:" in info
        return w == W and h == H and d >= min_dur and (has_audio or not req_audio)
    except Exception:
        return False


def make_reel_mp4(buildup_path, full_path, audio_path, output_mp4, dur, beat_ms=2000, mood="dark", voiceover_path=None, start_sec=0.0):
    vo_idx = 3 if (voiceover_path and os.path.exists(voiceover_path)) else None
    vf, af = _build_filter_single(buildup_path, full_path, dur, audio_path, beat_ms, mood=mood, voiceover_idx=vo_idx)
    t0 = min(beat_ms / 1000.0, 1.85, max(0.9, dur * 0.34))
    t1 = max(dur - t0, 1.8)
    cmd = [
        FFMPEG_PATH, "-y",
        "-framerate", str(FPS), "-loop", "1", "-t", f"{t0:.3f}", "-i", buildup_path,
        "-framerate", str(FPS), "-loop", "1", "-t", f"{t1:.3f}", "-i", full_path,
        "-ss", f"{max(0.0, float(start_sec)):.2f}", "-stream_loop", "-1", "-i", audio_path,
    ]
    if vo_idx is not None:
        cmd.extend(["-i", voiceover_path])
    cmd.extend([
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        *_video_codec_flags(),
        "-r", str(FPS), "-t", f"{dur:.2f}",
        "-c:a", "aac", "-b:a", AUDIO_CFG["bitrate"],
        "-maxrate", AUDIO_CFG["maxrate"], "-bufsize", AUDIO_CFG["bufsize"],
        "-movflags", VIDEO_CFG["movflags"],
        "-threads", str(VIDEO_CFG["threads"]),
        "-shortest", output_mp4,
    ])
    ok = _run_ffmpeg(cmd)
    if ok and OUTPUT_CFG.get("ffprobe_validation", True):
        ok = _probe_duration(output_mp4)
    return ok


def make_split_reel_mp4(p1_path, p2_path, audio_path, output_mp4, dur, beat_ms=None, mood="dark", start_sec=0.0):
    vf, af = _build_filter_split(p1_path, p2_path, dur, audio_path, beat_ms or 0, mood=mood)
    half = dur / 2.0
    cmd = [
        FFMPEG_PATH, "-y",
        "-framerate", str(FPS), "-loop", "1", "-t", f"{half:.2f}", "-i", p1_path,
        "-framerate", str(FPS), "-loop", "1", "-t", f"{half:.2f}", "-i", p2_path,
        "-ss", f"{max(0.0, float(start_sec)):.2f}", "-stream_loop", "-1", "-i", audio_path,
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        *_video_codec_flags(),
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


def make_list3_reel_mp4(slide_paths, audio_path, output_mp4, dur, mood="dark", start_sec=0.0):
    n = len(slide_paths)
    per_slide = dur / n
    inputs = []
    filters = []
    for i, p in enumerate(slide_paths):
        inputs.extend(["-framerate", str(FPS), "-loop", "1", "-t", f"{per_slide:.2f}", "-i", p])
        filters.append(
            f"[{i}:v]scale={W}:{H}:flags=lanczos,"
            f"zoompan=z='1.03':d=1:s={W}x{H}:fps={FPS},"
            f"trim=duration={per_slide:.2f},setpts=PTS-STARTPTS[v{i}]"
        )
    concat_in = "".join(f"[v{i}]" for i in range(n))
    pbar = _progress_bar_filter(dur, mood=mood)
    vf = (
        ";".join(filters)
        + f";{concat_in}concat=n={n}:v=1:a=0,"
        + f"vignette=angle='PI/5':eval=init,noise=alls={RENDER_CFG['noise_level']}:allf=t+u{pbar}[vout]"
    )
    af = build_audio_filter(n, dur, per_slide)
    cmd = [
        FFMPEG_PATH, "-y", *inputs, "-ss", f"{max(0.0, float(start_sec)):.2f}", "-stream_loop", "-1", "-i", audio_path,
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        *_video_codec_flags(),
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


def make_carousel5_mp4(slide_paths, audio_path, output_mp4, dur, mood="dark", start_sec=0.0):
    return make_list3_reel_mp4(slide_paths, audio_path, output_mp4, dur, mood=mood, start_sec=start_sec)


def render_full_reel(
    line1, line2, output_mp4, topic="", mood=None, bgm_path=None,
    tag_text="REMINDER #01", reel_format="standard", template_dna=None, cover_out=None,
    target_duration=None, custom_bgm_start_sec=None,
):
    """Main render entry supporting all formats + 8 Template DNAs + cover.jpg (#0105, #0803)."""
    if not _ASSETS_CHECKED:
        _check_assets(raise_on_error=True)
    mood_key = (mood or "dark").lower()
    if mood_key not in MOOD_PALETTES:
        mood_key = "dark"
    audio = bgm_path or pick_bgm(topic=topic, mood=mood_key)
    if not audio or not os.path.exists(audio):
        raise RuntimeError("BGM audio file not found.")
    palette = MOOD_PALETTES.get(mood_key, MOOD_PALETTES["dark"])
    beat_ms = get_beat_drop_offset(audio)
    start_sec = float(custom_bgm_start_sec) if custom_bgm_start_sec is not None else pick_bgm_start_sec(audio)
    dna = template_dna or ("split_contrast" if reel_format == "split" else ("listicle_3pt" if reel_format == "list3" else "obsidian_minimal"))

    def _resolve_dur(fmt_key):
        max_static = float(RENDER_CFG.get("max_static_duration_sec", 8.5))
        min_dur = float(OUTPUT_CFG.get("min_duration", 4.0))
        if target_duration is not None and float(target_duration) > 0:
            return round(max(min_dur, min(float(target_duration), max_static)), 2)
        return round(min(calc_duration(line1, line2, fmt_key), max_static), 2)

    with tempfile.TemporaryDirectory() as td:
        vo_path = synthesize_voiceover(line1, line2, os.path.join(td, "vo.mp3"), mood=mood_key)
        if reel_format == "split":
            p1 = os.path.join(td, "p1.png")
            p2 = os.path.join(td, "p2.png")
            create_split_slide_image("Part 1: What people see", line1, p1, tag_text, palette, highlight=False)
            create_split_slide_image("Part 2: What actually happens", line2, p2, tag_text, palette, highlight=True)
            dur = _resolve_dur("split")
            ok = make_split_reel_mp4(p1, p2, audio, output_mp4, dur, beat_ms, mood=mood_key, start_sec=start_sec)

        elif reel_format == "list3":
            bullets = [b.strip() for b in re.split(r"[\n|]", line2) if b.strip()][:3]
            if len(bullets) < 3:
                bullets += ["Stay consistent.", "Trust the process.", "Results will follow."][: 3 - len(bullets)]
            slide_paths = []
            for i, b in enumerate(bullets):
                p = os.path.join(td, f"slide{i}.png")
                create_split_slide_image(f"Rule {i + 1}", b, p, tag_text, palette, highlight=(i == 0))
                slide_paths.append(p)
            dur = _resolve_dur("list3")
            ok = make_list3_reel_mp4(slide_paths, audio, output_mp4, dur, mood=mood_key, start_sec=start_sec)

        elif reel_format == "carousel5":
            bullets = [line1, line2, "Consistency beats intensity.", "Silence the noise.", "Your future self is watching."]
            slide_paths = []
            for i, b in enumerate(bullets[:5]):
                p = os.path.join(td, f"slide{i}.png")
                create_split_slide_image(f"Slide {i + 1}", b, p, tag_text, palette, highlight=(i == 0))
                slide_paths.append(p)
            dur = _resolve_dur("carousel5")
            ok = make_carousel5_mp4(slide_paths, audio, output_mp4, dur, mood=mood_key, start_sec=start_sec)

        elif reel_format == "question":
            p = os.path.join(td, "q.png")
            create_quote_image(line1, "[  _ _ _ _ _  ]", p, tag_text, palette, show_line2=True, template_dna=dna)
            dur = _resolve_dur("question")
            ok = make_reel_mp4(p, p, audio, output_mp4, dur, beat_ms, mood=mood_key, voiceover_path=vo_path, start_sec=start_sec)

        else:
            dur = _resolve_dur(reel_format or "standard")
            buildup = os.path.join(td, "buildup.png")
            full_img = os.path.join(td, "full.png")
            create_quote_image(line1, line2, buildup, tag_text, palette, show_line2=False, frame_idx=0, total_frames=int(dur * FPS), template_dna=dna)
            create_quote_image(line1, line2, full_img, tag_text, palette, show_line2=True, frame_idx=int(beat_ms / 1000 * FPS), total_frames=int(dur * FPS), template_dna=dna)
            ok = make_reel_mp4(buildup, full_img, audio, output_mp4, dur, beat_ms, mood=mood_key, voiceover_path=vo_path, start_sec=start_sec)

        if cover_out:
            create_cover_image(line1, line2, cover_out, tag_text=tag_text, palette=palette)

        if not ok:
            raise RuntimeError("FFmpeg render failed.")
    return output_mp4, audio
