"""Phase 2 tests: modular engine, 8 Template DNAs, audio mastering, and real FFmpeg render."""
import os
import sys
import tempfile
import unittest

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import make_reels_1 as mr
from engine.config_loader import TEMPLATE_DNAS, QuoteSpec, RenderResult


class TestPhase2Engine(unittest.TestCase):
    def test_template_dnas_render_1080x1920(self):
        self.assertEqual(len(TEMPLATE_DNAS), 8)
        with tempfile.TemporaryDirectory() as td:
            for dna in TEMPLATE_DNAS:
                out = os.path.join(td, f"{dna}.png")
                ok = mr.create_quote_image(
                    "🗿 Log tumhe tab yaad rakhenge,",
                    "jab tum khud ko nahi bhoologe.",
                    out, tag_text="SILENT RULE #01", template_dna=dna,
                )
                self.assertTrue(ok)
                with Image.open(out) as im:
                    self.assertEqual(im.size, (1080, 1920))

            cov = os.path.join(td, "cover.jpg")
            mr.create_cover_image("Line one", "Line two highlight", cov)
            self.assertTrue(os.path.exists(cov))

    def test_audio_filter_and_ssml_helpers(self):
        af_music = mr.build_audio_filter(2, 7.5, 2.0)
        self.assertIn("loudnorm=I=-14:TP=-1.0", af_music)
        self.assertIn("curve=log", af_music)
        af_duck = mr.build_audio_filter(2, 7.5, 2.0, voiceover_idx=3)
        self.assertIn("sidechaincompress", af_duck)

        ssml = mr.build_voiceover_ssml("Line 1!", "Line 2!")
        self.assertIn("<break time='600ms'/>", ssml)
        spec = QuoteSpec(line1="A", line2="B")
        res = RenderResult(ok=True, output_mp4="out.mp4", audio_path="bgm/dark_1.mp3")
        self.assertEqual(spec.reel_format, "standard")
        self.assertTrue(res.ok)

    def test_render_full_reel_real_mp4(self):
        with tempfile.TemporaryDirectory() as td:
            mp4 = os.path.join(td, "test_reel.mp4")
            cov = os.path.join(td, "cover.jpg")
            out_mp4, used_audio = mr.render_full_reel(
                "🗿 Khamoshi kamzori nahi hoti,",
                "ye sahi waqt ka intezaar hota hai.",
                mp4, topic="Stoicism", mood="dark",
                tag_text="REMINDER #01", reel_format="standard",
                template_dna="lens_viewfinder", cover_out=cov,
            )
            self.assertTrue(os.path.exists(out_mp4))
            self.assertTrue(os.path.exists(cov))
            self.assertTrue(used_audio)
            self.assertTrue(mr._probe_duration(out_mp4))


if __name__ == "__main__":
    unittest.main()
