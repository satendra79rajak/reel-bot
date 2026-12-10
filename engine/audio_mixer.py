"""Audio Engine: BGM Pool, Smart Slicing, -14 LUFS Mastering, Edge-TTS & Ducking (#0301-#0340, #0803)."""
import asyncio
import json
import os
import random
import re

from .config_loader import AUDIO_CFG, _res_path, detect_mood


def _all_mp3s(bgm_dir="bgm"):
    bdir = _res_path(bgm_dir)
    if not os.path.isdir(bdir):
        return []
    found = []
    for root, _, files in os.walk(bdir):
        for f in sorted(files):
            if f.lower().endswith(".mp3"):
                found.append(os.path.join(root, f))
    return sorted(found)


def pick_bgm(topic="", mood=None, exclude_bgm=None, bgm_dir="bgm"):
    """Pick mood-matched BGM track avoiding repeat tracks (#0301)."""
    mood = (mood or detect_mood(topic)).lower()
    all_mp3 = _all_mp3s(bgm_dir)
    candidates = []
    if all_mp3:
        # Support both nested bgm/<mood>/*.mp3 and flat bgm/<mood>_*.mp3 (#0301)
        mood_matches = [
            p for p in all_mp3
            if mood in os.path.basename(p).lower() or mood in os.path.basename(os.path.dirname(p)).lower()
        ]
        # Trending subfolder priority when available (#0311)
        trending = [p for p in all_mp3 if "trending" in os.path.dirname(p).lower()]
        pool = trending or mood_matches or all_mp3
        if exclude_bgm:
            excl_set = set(exclude_bgm) if isinstance(exclude_bgm, (list, tuple, set)) else {str(exclude_bgm)}
            excl_names = {os.path.basename(x) for x in excl_set if x}
            filtered = [p for p in pool if os.path.basename(p) not in excl_names]
            if filtered:
                pool = filtered
        candidates = pool

    if candidates:
        return random.choice(candidates)
    fb = _res_path("bgm.mp3")
    return fb if os.path.exists(fb) else ""


def load_bgm_meta():
    meta_path = _res_path(AUDIO_CFG.get("bgm_meta_file", "bgm/bgm_meta.json"))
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
    entry = meta.get(fname, {})
    if "beat_drop_ms" in entry:
        return int(entry["beat_drop_ms"])
    if "beat_drop_sec" in entry:
        return int(round(float(entry["beat_drop_sec"]) * 1000))
    return 2000


def pick_bgm_start_sec(bgm_path):
    """Select smart random segment slice timestamp for long tracks (#0307)."""
    if not AUDIO_CFG.get("random_start_offset", True):
        return 0.0
    meta = load_bgm_meta()
    entry = meta.get(os.path.basename(bgm_path), {})
    slices = entry.get("hook_slices_sec") or []
    if slices:
        return float(random.choice(slices))
    return float(entry.get("best_start_sec", 0.0))


def bgm_meta_has():
    """Populate missing entries in bgm/bgm_meta.json (#127)."""
    meta_path = _res_path(AUDIO_CFG.get("bgm_meta_file", "bgm/bgm_meta.json"))
    meta = load_bgm_meta()
    all_mp3 = [p for p in _all_mp3s("bgm") if os.path.basename(p) not in meta]
    if all_mp3:
        new_meta = {}
        for path in all_mp3:
            fname = os.path.basename(path)
            drop_ms = 2000
            m = re.search(r"(\d+)ms", fname)
            if m:
                drop_ms = int(m.group(1))
            elif "beat1" in fname.lower():
                drop_ms = 1000
            new_meta[fname] = {"beat_drop_ms": drop_ms, "best_start_sec": 0.0}
        meta.update(new_meta)
        os.makedirs(os.path.dirname(meta_path) or ".", exist_ok=True)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)


def synthesize_voiceover(line1, line2, out_mp3, mood="dark"):
    """Optional Edge-TTS deep cinema narrator (#0303, #0314). Safe no-op if disabled."""
    if os.environ.get("ENABLE_VOICEOVER", "").lower() not in ("1", "true", "yes"):
        return None
    try:
        import edge_tts
    except ImportError:
        return None

    voice = os.environ.get("VOICEOVER_VOICE") or ("en-IN-PrabhatNeural" if mood in ("dark", "motivation") else "hi-IN-MadhurNeural")
    rate = "-6%" if mood in ("dark", "sad", "heartbreak") else "-2%"
    pitch = "-3Hz"
    clean_text = f"{(line1 or '').strip()} ... {(line2 or '').strip()}"
    clean_text = re.sub(r"[^\w\s,.?!'-]", "", clean_text).strip()
    if not clean_text:
        return None

    async def _run():
        comm = edge_tts.Communicate(clean_text, voice=voice, rate=rate, pitch=pitch)
        await comm.save(out_mp3)

    try:
        asyncio.run(_run())
        return out_mp3 if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 512 else None
    except Exception:
        return None


def build_audio_filter(input_idx, dur, t_drop, voiceover_idx=None, tempo_shift=1.0):
    """Build studio -14 LUFS mastering + EQ + logarithmic fade + optional sidechain ducking (#0302, #0304, #0309, #0310)."""
    fade_in = AUDIO_CFG.get("fade_in_duration", 0.15)
    fade_out = AUDIO_CFG.get("fade_out_duration", 0.35)
    fade_out_st = max(0.1, dur - fade_out)
    loudnorm = AUDIO_CFG.get("loudnorm", "I=-14:TP=-1.0:LRA=11")
    tempo_filter = f",atempo={tempo_shift:.3f}" if abs(tempo_shift - 1.0) > 1e-4 else ""

    eq_chain = "highpass=f=45,equalizer=f=110:t=q:w=1.2:g=2.5,equalizer=f=10000:t=q:w=1.0:g=1.2"

    if voiceover_idx is not None:
        return (
            f"[{input_idx}:a]atrim=duration={dur:.2f},asetpts=PTS-STARTPTS{tempo_filter},"
            f"afade=t=in:st=0:d={fade_in},volume='if(lt(t,{t_drop:.3f}),0.78,1.02)':eval=frame[bgm_raw];"
            f"[{voiceover_idx}:a]highpass=f=80,equalizer=f=180:t=q:w=1.2:g=3,equalizer=f=3200:t=q:w=1.2:g=2.5,"
            f"apad=whole_dur={dur:.2f},atrim=duration={dur:.2f},asetpts=PTS-STARTPTS,asplit=2[vo_sc][vo_mix];"
            f"[bgm_raw][vo_sc]sidechaincompress=threshold=0.04:ratio=6:attack=25:release=350[bgm_ducked];"
            f"[bgm_ducked][vo_mix]amix=inputs=2:duration=first:weights=0.65 1.15,"
            f"{eq_chain},loudnorm={loudnorm},aresample=44100,"
            f"afade=t=out:st={fade_out_st:.2f}:d={fade_out}:curve=log[aout]"
        )

    return (
        f"[{input_idx}:a]atrim=duration={dur:.2f},asetpts=PTS-STARTPTS{tempo_filter},"
        f"afade=t=in:st=0:d={fade_in},"
        f"{eq_chain},loudnorm={loudnorm},aresample=44100,"
        f"volume='if(lt(t,{t_drop:.3f}),0.82,1.05)':eval=frame,"
        f"afade=t=out:st={fade_out_st:.2f}:d={fade_out}:curve=log[aout]"
    )
