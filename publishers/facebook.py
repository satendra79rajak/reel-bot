"""Facebook Page Reels Auto-Publisher via Meta Graph API (#0502)."""
import os
import requests

from .base import BasePublisher, PlatformAdapter


class FacebookReelsPublisher(BasePublisher):
    platform = "facebook"

    def is_configured(self, cfg):
        return bool(
            (cfg.get("fb_page_id") or os.environ.get("FB_PAGE_ID"))
            and (cfg.get("fb_page_token") or os.environ.get("FB_PAGE_TOKEN"))
        )

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        page_id = cfg.get("fb_page_id") or os.environ.get("FB_PAGE_ID")
        token = cfg.get("fb_page_token") or os.environ.get("FB_PAGE_TOKEN")
        ver = cfg.get("api_version") or "v22.0"
        meta = PlatformAdapter.adapt(row, cfg, "facebook")

        start = requests.post(
            f"https://graph.facebook.com/{ver}/{page_id}/video_reels",
            params={"upload_phase": "start", "access_token": token},
            timeout=30,
        )
        start.raise_for_status()
        sjson = start.json()
        video_id = sjson["video_id"]
        upload_url = sjson["upload_url"]

        up = requests.post(
            upload_url,
            headers={"Authorization": f"OAuth {token}", "file_url": media_url},
            timeout=120,
        )
        up.raise_for_status()

        fin = requests.post(
            f"https://graph.facebook.com/{ver}/{page_id}/video_reels",
            params={
                "upload_phase": "finish",
                "video_id": video_id,
                "video_state": "PUBLISHED",
                "description": meta["description"],
                "access_token": token,
            },
            timeout=30,
        )
        fin.raise_for_status()
        return {"ok": True, "remote_id": video_id, "permalink": f"https://www.facebook.com/reel/{video_id}"}
