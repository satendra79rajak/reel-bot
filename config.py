"""Configuration for reel-bot v10-autopilot.

Backward-compatible: every existing GitHub Secret / Variable keeps working
(IG_ACCESS_TOKEN, IG_USER_ID, CLOUDINARY_*, GEMINI_API_KEY, TELEGRAM_*,
MINI_APP_URL, GOOGLE_SHEET_*, TIMEZONE, REEL_SLOTS, ...). New optional keys
are additive and default sensibly.

New keys (#157 env.example sync, #99/#150 reach-drop & engagement-decay
thresholds, #40 BRAND_HANDLE centralization, #90 rate-limit guard, #110
TELEGRAM_ADMIN_IDS, #179 DISCORD_WEBHOOK_URL fallback):
  BRAND_HANDLE, TIMEZONE, REEL_SLOTS, JITTER_MINUTES, MAX_LATE_MINUTES,
  DAYS_AHEAD, WEEKEND_SLOTS, IG_API_VERSION, TOKEN_REFRESH_DAYS,
  IG_API_HOST, RETENTION_DAYS, EARLY_VIRAL_VIEWS, AUTO_REPLY_COMMENTS,
  MAX_PER_TICK, CLOUDINARY_*, GEMINI_API_KEY, TELEGRAM_BOT_TOKEN,
  TELEGRAM_CHAT_ID, TELEGRAM_ADMIN_IDS, TELEGRAM_BOT_USERNAME, MINI_APP_URL,
  GOOGLE_SHEET_CSV_URL, GOOGLE_SHEET_WEBHOOK_URL, NOTIFY_ON_POST,
  DISCORD_WEBHOOK_URL, LOCATION_ID, REACH_DROP_ALERT_PCT, ENGAGEMENT_DECAY_PCT,
  REACH_DROP_WINDOW_DAYS, REELBOT_LOG_LEVEL
"""
import datetime as dt
import json
import os

from logging_setup import logger

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

DEFAULT_SLOTS = [
    "10:30", "13:30", "19:00", "21:30",
]  # Peak-retention IST slots aligned to morning break, lunch, evening unwind, night reflection

DB_PATH = os.path.join("state", "schedule.db")
RETENTION_DAYS_KEY = "retention_days"

WEEKEND_SLOTS = [
    "11:00", "14:30", "19:30", "22:00",
]

ENV_MAP = {
    "IG_ACCESS_TOKEN": "ig_access_token",
    "IG_USER_ID": "ig_user_id",
    "CLOUDINARY_CLOUD_NAME": "cloudinary_cloud_name",
    "CLOUDINARY_API_KEY": "cloudinary_api_key",
    "CLOUDINARY_API_SECRET": "cloudinary_api_secret",
    "GEMINI_API_KEY": "gemini_api_key",
    "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
    "TELEGRAM_CHAT_ID": "telegram_chat_id",
    "TELEGRAM_ADMIN_IDS": "telegram_admin_ids",
    "TELEGRAM_BOT_USERNAME": "telegram_bot_username",
    "MINI_APP_URL": "mini_app_url",
    "GOOGLE_SHEET_CSV_URL": "google_sheet_csv_url",
    "GOOGLE_SHEET_WEBHOOK_URL": "google_sheet_webhook_url",
    "TIMEZONE": "timezone",
    "REEL_SLOTS": "slots",
    "WEEKEND_SLOTS": "weekend_slots",
    "JITTER_MINUTES": "jitter_minutes",
    "MAX_LATE_MINUTES": "max_late_minutes",
    "DAYS_AHEAD": "days_ahead",
    "IG_API_VERSION": "api_version",
    "TOKEN_REFRESH_DAYS": "token_refresh_days",
    "NOTIFY_ON_POST": "notify_on_post",
    "IG_API_HOST": "api_host",
    "RETENTION_DAYS": "retention_days",
    "EARLY_VIRAL_VIEWS": "early_viral_views",
    "AUTO_REPLY_COMMENTS": "auto_reply_comments",
    "MAX_PER_TICK": "max_per_tick",
    # #40 central brand handle
    "BRAND_HANDLE": "brand_handle",
    # #99 reach-drop early-warning threshold
    "REACH_DROP_ALERT_PCT": "reach_drop_alert_pct",
    # #150 engagement-rate decay alert threshold
    "ENGAGEMENT_DECAY_PCT": "engagement_decay_pct",
    "REACH_DROP_WINDOW_DAYS": "reach_drop_window_days",
    # #179 Discord/email fallback channel
    "DISCORD_WEBHOOK_URL": "discord_webhook_url",
    # #90 Meta hourly rate-limit guard
    "META_RATE_LIMIT_PCT": "meta_rate_limit_pct",
    # #88 Telegram loop flag
    "TELEGRAM_LOOP_PAGINATION": "telegram_loop_pagination",
    # #50 multi-account support
    "PROFILE_DIR": "profile_dir",
    # #29 optional geo location ID & #100 Telegram channel mirror
    "LOCATION_ID": "location_id",
    "TELEGRAM_CHANNEL_ID": "telegram_channel_id",
    "REELBOT_LOG_LEVEL": "reelbot_log_level",
    # Phase 4 optional multi-platform credentials
    "YT_CLIENT_ID": "yt_client_id",
    "YT_CLIENT_SECRET": "yt_client_secret",
    "YT_REFRESH_TOKEN": "yt_refresh_token",
    "FB_PAGE_ID": "fb_page_id",
    "FB_PAGE_TOKEN": "fb_page_token",
    "THREADS_USER_ID": "threads_user_id",
    "THREADS_TOKEN": "threads_token",
    "PINTEREST_TOKEN": "pinterest_token",
    "PINTEREST_BOARD_ID": "pinterest_board_id",
    "LINKEDIN_ACCESS_TOKEN": "linkedin_access_token",
    "LINKEDIN_AUTHOR_URN": "linkedin_author_urn",
    "R2_ENDPOINT": "r2_endpoint",
    "R2_BUCKET": "r2_bucket",
    "R2_PUBLIC_URL": "r2_public_url",
}


def _parse_bool(val, default=True):
    if val is None:
        return default
    return str(val).strip().lower() not in ("0", "false", "no", "off")


def load_env_file(path=".env"):
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError as e:
        logger.warning(".env load error: %s", e)


def load_config():
    load_env_file()
    cfg = {}
    if os.path.exists("config.json"):
        try:
            with open("config.json", "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("config.json load error: %s", e)

    for env, key in ENV_MAP.items():
        if os.environ.get(env, "").strip():
            cfg[key] = os.environ[env].strip()

    cfg.setdefault("timezone", "Asia/Kolkata")
    cfg.setdefault("api_version", "v26.0")
    cfg["jitter_minutes"] = float(cfg.get("jitter_minutes", 22))  # #171 widen jitter
    cfg["max_late_minutes"] = int(cfg.get("max_late_minutes", 180))
    cfg["days_ahead"] = int(cfg.get("days_ahead", 3))  # #133 3-day buffer
    cfg["token_refresh_days"] = int(cfg.get("token_refresh_days", 30))
    cfg["max_per_tick"] = int(cfg.get("max_per_tick", 2))  # #87 lower to avoid timeout
    cfg["retention_days"] = int(cfg.get("retention_days", 120))
    cfg["early_viral_views"] = int(cfg.get("early_viral_views", 1500))
    cfg["notify_on_post"] = _parse_bool(cfg.get("notify_on_post", "true"))
    cfg["auto_reply_comments"] = _parse_bool(cfg.get("auto_reply_comments", "true"))
    cfg["telegram_loop_pagination"] = _parse_bool(
        cfg.get("telegram_loop_pagination", "true")
    )  # #88
    cfg["brand_handle"] = cfg.get("brand_handle", "@lensbysatendra")  # #40
    cfg["reach_drop_alert_pct"] = float(
        cfg.get("reach_drop_alert_pct", 60.0)
    )  # #99
    cfg["engagement_decay_pct"] = float(
        cfg.get("engagement_decay_pct", 35.0)
    )  # #150
    cfg["reach_drop_window_days"] = int(
        cfg.get("reach_drop_window_days", 7)
    )
    cfg["meta_rate_limit_pct"] = int(
        cfg.get("meta_rate_limit_pct", 75)
    )  # #90
    cfg["discord_webhook_url"] = cfg.get("discord_webhook_url", "")
    cfg["profile_dir"] = cfg.get("profile_dir", "state")  # #50
    cfg["location_id"] = cfg.get("location_id", "")  # #29
    cfg["telegram_channel_id"] = cfg.get("telegram_channel_id", "")  # #100

    if cfg.get("reelbot_log_level"):
        import logging
        lvl = getattr(logging, str(cfg["reelbot_log_level"]).upper(), None)
        if isinstance(lvl, int):
            logger.setLevel(lvl)
            for h in logger.handlers:
                h.setLevel(lvl)

    slots = cfg.get("slots") or DEFAULT_SLOTS
    if isinstance(slots, str):
        slots = [s.strip() for s in slots.split(",") if s.strip()]
    for s in slots:
        dt.datetime.strptime(s, "%H:%M")
    cfg["slots"] = slots

    weekend = cfg.get("weekend_slots") or WEEKEND_SLOTS
    if isinstance(weekend, str):
        weekend = [s.strip() for s in weekend.split(",") if s.strip()]
    for s in weekend:
        dt.datetime.strptime(s, "%H:%M")
    cfg["weekend_slots"] = weekend

    if cfg.get("gemini_api_key"):
        os.environ["GEMINI_API_KEY"] = cfg["gemini_api_key"]
    return cfg


def require(cfg, keys):
    missing = [
        k for k in keys if not str(cfg.get(k, "")).strip() or "PASTE" in str(cfg.get(k))
    ]
    if missing:
        logger.error("Missing settings: %s", ", ".join(missing))
        raise SystemExit(1)
