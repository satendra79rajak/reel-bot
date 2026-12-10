#!/usr/bin/env python3
"""Weekly Long-Form YouTube Compilation Builder (#0511)."""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.config_loader import FFMPEG_PATH


def build_compilation(clip_paths, output_mp4):
    """Concatenate multiple vertical/short reels into a weekly compilation MP4."""
    valid = [p for p in clip_paths if p and os.path.exists(p)]
    if not valid:
        return False
    os.makedirs(os.path.dirname(output_mp4) or ".", exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as lf:
        for p in valid:
            safe_p = os.path.abspath(p).replace("\\", "/").replace("'", "\\'")
            lf.write(f"file '{safe_p}'\n")
        list_path = lf.name
    try:
        res = subprocess.run(
            [FFMPEG_PATH, "-y", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", output_mp4],
            capture_output=True, text=True, timeout=300,
        )
        return res.returncode == 0 and os.path.exists(output_mp4)
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass
