"""Pinterest Evergreen Video/Image Pin Publisher (#0505)."""
import os
import requests

from .base import BasePublisher, PlatformAdapter


class PinterestPublisher(BasePublisher):
    platform = "pinterest"

    def is_configured(self, cfg):
        return bool(
            (cfg.get("pinterest_token") or os.environ.get("PINTEREST_TOKEN"))
            and (cfg.get("pinterest_board_id") or os.environ.get("PINTEREST_BOARD_ID"))
        )

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        tok = cfg.get("pinterest_token") or os.environ.get("PINTEREST_TOKEN")
        board_id = cfg.get("pinterest_board_id") or os.environ.get("PINTEREST_BOARD_ID")
        meta = PlatformAdapter.adapt(row, cfg, "pinterest")
        if not media_url:
            return {"ok": False, "error": "Public media URL required for Pinterest pin"}

        res = requests.post(
            "https://api.pinterest.com/v5/pins",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={
                "board_id": board_id,
                "title": meta["title"],
                "description": meta["description"],
                "media_source": {"source_type": "image_url", "url": media_url},
            },
            timeout=30,
        )
        res.raise_for_status()
        pid = res.json().get("id")
        return {"ok": True, "remote_id": pid, "permalink": f"https://www.pinterest.com/pin/{pid}/"}
