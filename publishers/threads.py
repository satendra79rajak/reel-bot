"""Meta Threads Auto-Publisher (#0503)."""
import os
import requests

from .base import BasePublisher, PlatformAdapter


class ThreadsPublisher(BasePublisher):
    platform = "threads"

    def is_configured(self, cfg):
        return bool(
            (cfg.get("threads_user_id") or os.environ.get("THREADS_USER_ID"))
            and (cfg.get("threads_token") or os.environ.get("THREADS_TOKEN"))
        )

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        uid = cfg.get("threads_user_id") or os.environ.get("THREADS_USER_ID")
        tok = cfg.get("threads_token") or os.environ.get("THREADS_TOKEN")
        meta = PlatformAdapter.adapt(row, cfg, "threads")

        payload = {"media_type": "VIDEO" if media_url else "TEXT", "text": meta["text"], "access_token": tok}
        if media_url:
            payload["video_url"] = media_url
        c = requests.post(f"https://graph.threads.net/v1.0/{uid}/threads", data=payload, timeout=30)
        c.raise_for_status()
        creation_id = c.json()["id"]

        pub = requests.post(
            f"https://graph.threads.net/v1.0/{uid}/threads_publish",
            data={"creation_id": creation_id, "access_token": tok},
            timeout=30,
        )
        pub.raise_for_status()
        pid = pub.json().get("id")
        return {"ok": True, "remote_id": pid, "permalink": f"https://www.threads.net/t/{pid}"}
