"""LinkedIn Mindset Carousel PDF Exporter & Publisher (#0513)."""
import os
import tempfile
from PIL import Image
import requests

import engine.typography as tp
import engine.config_loader as cl
from .base import BasePublisher, PlatformAdapter


def export_linkedin_carousel_pdf(quotes, out_pdf):
    """Render top quotes into a clean multi-page dark-luxury PDF carousel deck."""
    if not quotes:
        return None
    frames = []
    with tempfile.TemporaryDirectory() as td:
        for i, q in enumerate(quotes[:6], 1):
            p = os.path.join(td, f"li_{i}.png")
            mood = (q.get("mood") or "dark").lower()
            palette = cl.MOOD_PALETTES.get(mood, cl.MOOD_PALETTES["dark"])
            tp.create_quote_image(
                q.get("line1", ""), q.get("line2", ""), p,
                tag_text=f"MINDSET #{i:02d}", palette=palette, show_line2=True,
                template_dna="obsidian_minimal",
            )
            frames.append(Image.open(p).convert("RGB"))
        if not frames:
            return None
        os.makedirs(os.path.dirname(out_pdf) or ".", exist_ok=True)
        frames[0].save(out_pdf, "PDF", resolution=100.0, save_all=True, append_images=frames[1:])
        for fr in frames:
            fr.close()
    return out_pdf if os.path.exists(out_pdf) else None


class LinkedInPublisher(BasePublisher):
    platform = "linkedin"

    def is_configured(self, cfg):
        return bool(
            (cfg.get("linkedin_access_token") or os.environ.get("LINKEDIN_ACCESS_TOKEN"))
            and (cfg.get("linkedin_author_urn") or os.environ.get("LINKEDIN_AUTHOR_URN"))
        )

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        tok = cfg.get("linkedin_access_token") or os.environ.get("LINKEDIN_ACCESS_TOKEN")
        urn = cfg.get("linkedin_author_urn") or os.environ.get("LINKEDIN_AUTHOR_URN")
        meta = PlatformAdapter.adapt(row, cfg, "linkedin")
        res = requests.post(
            "https://api.linkedin.com/v2/ugcPosts",
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Restli-Protocol-Version": "2.0.0",
                "Content-Type": "application/json",
            },
            json={
                "author": urn,
                "lifecycleState": "PUBLISHED",
                "specificContent": {
                    "com.linkedin.ugc.ShareContent": {
                        "shareCommentary": {"text": meta["text"]},
                        "shareMediaCategory": "NONE",
                    }
                },
                "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
            },
            timeout=30,
        )
        res.raise_for_status()
        pid = res.headers.get("x-restli-id") or res.json().get("id", "")
        return {"ok": True, "remote_id": pid, "permalink": f"https://www.linkedin.com/feed/update/{pid}"}
