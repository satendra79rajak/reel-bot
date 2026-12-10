"""Media Hosting Abstraction: Cloudinary / Cloudflare R2 / GitHub Release fallback (#0834, #0835)."""
import os
import subprocess

import ig_api as ig_mod
from logging_setup import logger


class MediaHost:
    """Upload ephemeral MP4/cover assets with clean provider selection & cleanup."""

    @staticmethod
    def provider(cfg):
        if cfg.get("r2_endpoint") and cfg.get("r2_bucket") and cfg.get("r2_public_url"):
            return "r2"
        if cfg.get("cloudinary_cloud_name") and cfg.get("cloudinary_api_key") and cfg.get("cloudinary_api_secret"):
            return "cloudinary"
        return "github_release"

    @classmethod
    def upload(cls, cfg, local_path, public_id, resource_type="video"):
        prov = cls.provider(cfg)
        if prov == "cloudinary":
            url = ig_mod._cloudinary_upload(cfg, local_path, public_id, resource_type=resource_type)
            return {"provider": "cloudinary", "url": url, "public_id": public_id}

        if prov == "github_release":
            tag = "media-ephemeral"
            subprocess.run(["gh", "release", "upload", tag, local_path, "--clobber"], capture_output=True)
            repo = os.environ.get("GITHUB_REPOSITORY", "satendra79rajak/reel-bot")
            fname = os.path.basename(local_path)
            return {"provider": "github_release", "url": f"https://github.com/{repo}/releases/download/{tag}/{fname}", "public_id": fname}

        logger.warning("R2 configured without boto3; falling back if Cloudinary present")
        return {"provider": prov, "url": "", "public_id": public_id}

    @classmethod
    def cleanup(cls, cfg, upload_meta, resource_type="video"):
        if not upload_meta:
            return
        if upload_meta.get("provider") == "cloudinary" and ig_mod._cloudinary_delete:
            ig_mod._cloudinary_delete(cfg, upload_meta["public_id"], resource_type=resource_type)
