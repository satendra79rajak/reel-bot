#!/usr/bin/env python3
"""Automated Beat-Drop Energy Peak Detector for bgm/ tracks (#0306)."""
import json
import math
import os
import struct
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.config_loader import AUDIO_CFG, FFMPEG_PATH, _res_path


def detect_beat_drop_ms(audio_path, search_min_sec=1.0, search_max_sec=4.0):
    """Find strongest RMS energy jump in [search_min_sec, search_max_sec] via FFmpeg PCM."""
    cmd = [
        FFMPEG_PATH, "-v", "error", "-i", audio_path,
        "-ac", "1", "-ar", "8000", "-t", "6.0", "-f", "s16le", "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=30)
    if res.returncode != 0 or len(res.stdout) < 16000:
        return 2000
    samples = struct.unpack("<" + "h" * (len(res.stdout) // 2), res.stdout[: len(res.stdout) - (len(res.stdout) % 2)])
    win = 800  # 100ms window at 8kHz
    energies = []
    for i in range(0, len(samples) - win, win):
        rms = math.sqrt(sum(s * s for s in samples[i : i + win]) / win)
        energies.append((i / 8000.0, rms))
    best_t = 2.0
    best_delta = -1.0
    for idx in range(1, len(energies)):
        t_sec, rms = energies[idx]
        if not (search_min_sec <= t_sec <= search_max_sec):
            continue
        delta = rms - energies[idx - 1][1]
        if delta > best_delta:
            best_delta = delta
            best_t = t_sec
    return int(round(best_t * 1000))


def analyze_all(bgm_dir="bgm"):
    bdir = _res_path(bgm_dir)
    meta_path = _res_path(AUDIO_CFG.get("bgm_meta_file", "bgm/bgm_meta.json"))
    meta = {}
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            meta = {}
    updated = 0
    for root, _, files in os.walk(bdir):
        for fname in sorted(files):
            if not fname.lower().endswith(".mp3"):
                continue
            fpath = os.path.join(root, fname)
            drop_ms = detect_beat_drop_ms(fpath)
            cur = meta.get(fname, {})
            cur["beat_drop_ms"] = drop_ms
            cur.setdefault("best_start_sec", 0.0)
            meta[fname] = cur
            updated += 1
    os.makedirs(os.path.dirname(meta_path) or ".", exist_ok=True)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    print(f"Analyzed {updated} BGM track(s) -> {meta_path}")
    return meta


if __name__ == "__main__":
    analyze_all()
