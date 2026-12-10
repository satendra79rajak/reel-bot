"""YouTube Shorts Auto-Publisher via YouTube Data API v3 (#0501)."""
import json
import os
import requests

from .base import BasePublisher, PlatformAdapter


class YouTubeShortsPublisher(BasePublisher):
    platform = "youtube"

    def is_configured(self, cfg):
        return bool(
            (cfg.get("yt_client_id") or os.environ.get("YT_CLIENT_ID"))
            and (cfg.get("yt_client_secret") or os.environ.get("YT_CLIENT_SECRET"))
            and (cfg.get("yt_refresh_token") or os.environ.get("YT_REFRESH_TOKEN"))
        )

    def _get_access_token(self, cfg):
        r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": cfg.get("yt_client_id") or os.environ.get("YT_CLIENT_ID"),
                "client_secret": cfg.get("yt_client_secret") or os.environ.get("YT_CLIENT_SECRET"),
                "refresh_token": cfg.get("yt_refresh_token") or os.environ.get("YT_REFRESH_TOKEN"),
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
        r.raise_for_status()
        return r.json()["access_token"]

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        if not local_video_path or not os.path.exists(local_video_path):
            return {"ok": False, "error": "Local MP4 path required for YouTube resumable upload"}
        meta = PlatformAdapter.adapt(row, cfg, "youtube")
        access_token = self._get_access_token(cfg)
        init_res = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            data=json.dumps({
                "snippet": {
                    "title": meta["title"],
                    "description": meta["description"],
                    "tags": meta["tags"],
                    "categoryId": "22",
                },
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            }),
            timeout=30,
        )
        init_res.raise_for_status()
        upload_url = init_res.headers["Location"]
        with open(local_video_path, "rb") as vf:
            up = requests.put(
                upload_url,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "video/mp4"},
                data=vf,
                timeout=300,
            )
        up.raise_for_status()
        vid = up.json().get("id")
        return {"ok": True, "remote_id": vid, "permalink": f"https://youtube.com/shorts/{vid}"}
