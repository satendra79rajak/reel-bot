#!/usr/bin/env python3
"""
main.py  -  @lensbysatendra  Autonomous Reels Growth & Control Engine (v9-autopilot)

Har 'tick' (GitHub Actions / cron har 15 min) me ye sab chalta hai:
  1. Telegram 2-Way Command Center poll (/pause, /resume, /postnow, /status, /settoken, /remix)
  2. Instagram token refresh + 50th-day (<=10 days left) expiry warning
  3. Smart Occasion Calendar (calendar_events.json) + Google Sheets Live CMS + difflib 65% dedup
  4. AI Self-Learning Loop (Sunday night top-3 viral hooks -> 33.33% clone next week)
  5. Render (retention hacks + multi-BGM mood) -> Cloudinary -> Instagram Publish + First Comment
  6. Auto-Retry Queue (30-min retry on API failure) + 60-Day Evergreen Repost (new BGM)
  7. Live + 24h + 7d Analytics & Followers Delta + Viral Score + 6h Auto-Story Share
  8. 15-min Reply-to-Comment Automation + 12h Posting Health Check
  9. Export state/analytics_data.json + state/quotes_backup.json -> push to 'state' branch
 10. Weekly Sunday Telegram Cloud Backup (schedule.db + analytics_data.json + quotes_backup.json)
"""
import argparse
import base64
import csv
import datetime as dt
import difflib
import hashlib
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

VERSION = "v9-autopilot"
DB_PATH = os.path.join("state", "schedule.db")
ANALYTICS_JSON_PATH = os.path.join("state", "analytics_data.json")
QUOTES_BACKUP_PATH = os.path.join("state", "quotes_backup.json")
CALENDAR_EVENTS_PATH = "calendar_events.json"
LOCK_PATH = os.path.join("data", ".lock")

DEFAULT_SLOTS = [
    "07:30", "09:00", "10:30", "12:00", "13:30", "15:00",
    "16:30", "18:00", "19:00", "20:00", "21:00", "22:00",
]

SLEEP = time.sleep


# =====================================================================
# Config  (env > .env > config.json)
# =====================================================================
def load_env_file(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


ENV_MAP = {
    "IG_ACCESS_TOKEN": "ig_access_token",
    "IG_USER_ID": "ig_user_id",
    "CLOUDINARY_CLOUD_NAME": "cloudinary_cloud_name",
    "CLOUDINARY_API_KEY": "cloudinary_api_key",
    "CLOUDINARY_API_SECRET": "cloudinary_api_secret",
    "GEMINI_API_KEY": "gemini_api_key",
    "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
    "TELEGRAM_CHAT_ID": "telegram_chat_id",
    "TELEGRAM_BOT_USERNAME": "telegram_bot_username",
    "MINI_APP_URL": "mini_app_url",
    "GOOGLE_SHEET_CSV_URL": "google_sheet_csv_url",
    "GOOGLE_SHEET_WEBHOOK_URL": "google_sheet_webhook_url",
    "TIMEZONE": "timezone",
    "REEL_SLOTS": "slots",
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
}


def load_config():
    load_env_file()
    cfg = {}
    if os.path.exists("config.json"):
        with open("config.json", "r", encoding="utf-8") as f:
            cfg = json.load(f)
    for env, key in ENV_MAP.items():
        if os.environ.get(env, "").strip():
            cfg[key] = os.environ[env].strip()

    cfg.setdefault("timezone", "Asia/Kolkata")
    cfg.setdefault("api_version", "v26.0")
    cfg["jitter_minutes"] = float(cfg.get("jitter_minutes", 7))
    cfg["max_late_minutes"] = int(cfg.get("max_late_minutes", 180))
    cfg["days_ahead"] = int(cfg.get("days_ahead", 1))
    cfg["token_refresh_days"] = int(cfg.get("token_refresh_days", 30))
    cfg["max_per_tick"] = int(cfg.get("max_per_tick", 4))
    cfg["retention_days"] = int(cfg.get("retention_days", 120))
    cfg["early_viral_views"] = int(cfg.get("early_viral_views", 1500))
    cfg["notify_on_post"] = str(cfg.get("notify_on_post", "true")).strip().lower() not in ("0", "false", "no", "off")
    cfg["auto_reply_comments"] = str(cfg.get("auto_reply_comments", "true")).strip().lower() not in ("0", "false", "no", "off")

    slots = cfg.get("slots") or DEFAULT_SLOTS
    if isinstance(slots, str):
        slots = [s.strip() for s in slots.split(",") if s.strip()]
    for s in slots:
        dt.datetime.strptime(s, "%H:%M")
    cfg["slots"] = slots
    if cfg.get("gemini_api_key"):
        os.environ["GEMINI_API_KEY"] = cfg["gemini_api_key"]
    return cfg


def require(cfg, keys):
    missing = [k for k in keys if not str(cfg.get(k, "")).strip() or "PASTE" in str(cfg.get(k))]
    if missing:
        print("ERROR: ye settings missing hain:", ", ".join(missing))
        sys.exit(1)


# =====================================================================
# Time Helpers
# =====================================================================
def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def to_iso(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def from_iso(s):
    return dt.datetime.fromisoformat(s)


def fmt_local(s, tz):
    return from_iso(s).astimezone(tz).strftime("%d %b %H:%M")


def fmt_date_ddmmyyyy(day_iso):
    try:
        y, m, d = day_iso.split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return day_iso or ""


# =====================================================================
# Database (SQLite) + Safe v9 Migration
# =====================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS reels(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT, slot TEXT,
  line1 TEXT, line2 TEXT, caption TEXT,
  publish_at TEXT,
  status TEXT DEFAULT 'pending',
  attempts INTEGER DEFAULT 0,
  container_id TEXT, media_id TEXT, error TEXT, updated_at TEXT,
  UNIQUE(day, slot)
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS replied_comments(
  comment_id TEXT PRIMARY KEY,
  media_id TEXT,
  replied_at TEXT
);
"""

V9_COLUMNS = [
    ("posted_at", "TEXT"),
    ("followers_before", "INTEGER"),
    ("topic", "TEXT"),
    ("mood", "TEXT"),
    ("bgm_file", "TEXT"),
    ("exclude_bgm", "TEXT"),
    ("reel_format", "TEXT"),
    ("tag_text", "TEXT"),
    ("first_comment", "TEXT"),
    ("first_comment_id", "TEXT"),
    ("retry_after", "TEXT"),
    ("story_shared_at", "TEXT"),
    ("evergreen_reposted_at", "TEXT"),
    ("source_reel_id", "INTEGER"),
    ("permalink", "TEXT"),
    # Live metrics (updated before 24h lock)
    ("views_live", "INTEGER"),
    ("likes_live", "INTEGER"),
    ("comments_live", "INTEGER"),
    ("shares_live", "INTEGER"),
    ("saved_live", "INTEGER"),
    ("reach_live", "INTEGER"),
    ("followers_live", "INTEGER"),
    ("followers_gain_live", "INTEGER"),
    ("live_tracked_at", "TEXT"),
    # 24h snapshot
    ("views_24h", "INTEGER"),
    ("likes_24h", "INTEGER"),
    ("comments_24h", "INTEGER"),
    ("shares_24h", "INTEGER"),
    ("saved_24h", "INTEGER"),
    ("reach_24h", "INTEGER"),
    ("followers_24h", "INTEGER"),
    ("followers_gain_24h", "INTEGER"),
    ("viral_score_24h", "INTEGER"),
    ("tracked_24h_at", "TEXT"),
    # 7d snapshot
    ("views_7d", "INTEGER"),
    ("likes_7d", "INTEGER"),
    ("comments_7d", "INTEGER"),
    ("shares_7d", "INTEGER"),
    ("saved_7d", "INTEGER"),
    ("reach_7d", "INTEGER"),
    ("followers_7d", "INTEGER"),
    ("followers_gain_7d", "INTEGER"),
    ("viral_score_7d", "INTEGER"),
    ("tracked_7d_at", "TEXT"),
]


def _migrate_db(db):
    existing = {r["name"] for r in db.execute("PRAGMA table_info(reels)").fetchall()}
    added = False
    for col, col_type in V9_COLUMNS:
        if col not in existing:
            db.execute(f"ALTER TABLE reels ADD COLUMN {col} {col_type}")
            added = True
    if added:
        db.commit()


def open_db(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    _migrate_db(db)
    return db


def kv_get(db, key, default=None):
    r = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(db, key, value):
    if kv_get(db, key) == value:
        return
    db.execute(
        "INSERT INTO kv(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


def set_status(db, rid, status, **fields):
    fields["status"] = status
    fields["updated_at"] = to_iso(utcnow())
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE reels SET {cols} WHERE id=?", (*fields.values(), rid))
    db.commit()


def calc_viral_score(views, likes, comments, shares, saved, followers_gain):
    return int(
        (views or 0)
        + (likes or 0) * 3
        + (comments or 0) * 6
        + (shares or 0) * 10
        + (saved or 0) * 8
        + max(0, followers_gain or 0) * 25
    )


# =====================================================================
# Telegram Alerts, Documents & 2-Way Command Center
# =====================================================================
def notify(cfg, text, attach_analytics_btn=False):
    text = f"{text}\n(main.py {VERSION})"
    print("[ALERT]", text)
    tok, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if not tok or not chat:
        return
    payload = {"chat_id": chat, "text": text[:4000]}
    mini_url = (cfg.get("mini_app_url") or "").strip()
    if attach_analytics_btn and mini_url.startswith("https://"):
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": "📊 View Analytics", "web_app": {"url": mini_url}}]]
        }
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json=payload, timeout=20)
        if r.status_code >= 400:
            print("  (Telegram API error:", r.text[:200], ")")
    except Exception as e:
        print("  (Telegram bhejne me error:", str(e)[:100], ")")


def send_telegram_document(cfg, file_path, caption=""):
    tok, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if not tok or not chat or not os.path.exists(file_path):
        return False
    try:
        with open(file_path, "rb") as f:
            r = requests.post(
                f"https://api.telegram.org/bot{tok}/sendDocument",
                data={"chat_id": chat, "caption": caption[:1000]},
                files={"document": (os.path.basename(file_path), f)},
                timeout=45,
            )
        return r.status_code < 400
    except Exception as e:
        print("  (Telegram document error:", str(e)[:120], ")")
        return False


def _token_days_left(db):
    at = kv_get(db, "ig_token_at")
    if not at:
        return None
    try:
        age = (utcnow() - from_iso(at)).days
        return max(0, 60 - age)
    except Exception:
        return None


def _schedule_remix_reel(cfg, db, source_id):
    """Kisi winning reel ko Gemini se remix karke agle week ke next free slot me schedule karo."""
    row = db.execute("SELECT * FROM reels WHERE id=?", (source_id,)).fetchone()
    if not row:
        return f"Reel #{source_id} database me nahi mili."
    import make_reels_1 as mr
    remixed = mr.remix_quote(row["line1"], row["line2"], topic=row["topic"] or "")
    tz = ZoneInfo(cfg["timezone"])
    today = utcnow().astimezone(tz).date()
    for d_off in range(1, 15):
        day = (today + dt.timedelta(days=d_off)).isoformat()
        for slot in cfg["slots"]:
            if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day, slot)).fetchone():
                h, m = map(int, slot.split(":"))
                when = dt.datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=tz)
                db.execute(
                    "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
                    "topic,mood,reel_format,tag_text,first_comment,source_reel_id) "
                    "VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?)",
                    (
                        day, slot, remixed["line1"].strip(), remixed["line2"].strip(),
                        remixed["caption"].strip(), to_iso(when), to_iso(utcnow()),
                        row["topic"] or "Remix", mr.detect_mood(row["topic"] or ""),
                        remixed.get("reel_format", "standard"),
                        f"{remixed.get('tag_type', 'REMINDER')} #{source_id}R",
                        remixed.get("first_comment", ""),
                        source_id,
                    ),
                )
                db.commit()
                return (
                    f"♻️ Remix scheduled for {fmt_date_ddmmyyyy(day)} {slot}!\n"
                    f"New Quote: {remixed['line1']} / {remixed['line2']}"
                )
    return "Agle 14 dino me koi khali slot nahi mila."


def poll_telegram_commands(cfg, db, dry=False):
    """2-Way Command Center: /pause, /resume, /postnow, /status, /settoken, /remix."""
    tok, chat = cfg.get("telegram_bot_token"), str(cfg.get("telegram_chat_id") or "").strip()
    if not tok or not chat or dry:
        return
    offset = int(kv_get(db, "tg_update_offset", "0"))
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{tok}/getUpdates",
            params={"offset": offset + 1, "timeout": 2, "limit": 20},
            timeout=15,
        )
        data = r.json()
    except Exception as e:
        print("  (Telegram getUpdates skip:", str(e)[:100], ")")
        return

    if not data.get("ok"):
        return

    tz = ZoneInfo(cfg["timezone"])
    max_uid = offset
    for upd in data.get("result", []):
        uid = upd.get("update_id", 0)
        if uid > max_uid:
            max_uid = uid
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id", "")) != chat:
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            continue

        cmd_parts = text.split(maxsplit=1)
        cmd = cmd_parts[0].lower().split("@")[0]
        arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

        if cmd == "/pause":
            kv_set(db, "paused", "1")
            notify(cfg, "⏸️ Autopilot PAUSED. Ab koi nayi reel post nahi hogi. Wapas chalu karne ke liye /resume bhejo.")
        elif cmd == "/resume":
            kv_set(db, "paused", "0")
            notify(cfg, "▶️ Autopilot RESUMED! Scheduled reels apne time par post hongi.")
        elif cmd == "/postnow":
            nxt = db.execute("SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1").fetchone()
            if nxt:
                kv_set(db, "paused", "0")
                db.execute("UPDATE reels SET publish_at=?, retry_after=NULL WHERE id=?", (to_iso(utcnow()), nxt["id"]))
                db.commit()
                notify(cfg, f"🚀 Reel #{nxt['id']} ko turant queue ke top par la diya hai — isi tick me post ho rahi hai!")
            else:
                notify(cfg, "Queue me koi pending reel nahi hai.")
        elif cmd == "/status":
            paused = kv_get(db, "paused", "0") == "1"
            nxt = db.execute("SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1").fetchone()
            q_left = db.execute("SELECT COUNT(*) n FROM reels WHERE status='pending'").fetchone()["n"]
            db_kb = round(os.path.getsize(DB_PATH) / 1024, 1) if os.path.exists(DB_PATH) else 0
            days_left = _token_days_left(db)
            tok_txt = f"Valid ({days_left}d left)" if days_left is not None else "Active"
            nxt_txt = fmt_local(nxt["publish_at"], tz) if nxt else "None"
            notify(
                cfg,
                f"🩺 System Status ({'PAUSED' if paused else 'ACTIVE'})\n"
                f"Next Reel: {nxt_txt} | Queue Left: {q_left} reels\n"
                f"DB Size: {db_kb} KB | IG Token: {tok_txt}",
                attach_analytics_btn=True,
            )
        elif cmd == "/settoken":
            if len(arg) < 20:
                notify(cfg, "Usage: /settoken NAYA_INSTAGRAM_TOKEN")
            else:
                kv_set(db, "ig_token_enc", _fernet(cfg).encrypt(arg.encode()).decode())
                kv_set(db, "ig_token_at", to_iso(utcnow()))
                kv_set(db, "api_host_fp", "")
                notify(cfg, "🔑 Naya Instagram token DB me encrypted save ho gaya! 60-day timer reset.")
        elif cmd == "/remix" or (cmd == "/start" and arg.startswith("remix_")):
            raw_id = arg.replace("remix_", "").strip()
            if raw_id.isdigit():
                try:
                    res = _schedule_remix_reel(cfg, db, int(raw_id))
                    notify(cfg, res, attach_analytics_btn=True)
                except Exception as e:
                    notify(cfg, f"Remix fail hua: {str(e)[:200]}")
            else:
                notify(cfg, "Usage: /remix <reel_id>")

    if max_uid > offset:
        kv_set(db, "tg_update_offset", str(max_uid))


# =====================================================================
# Token Storage (Encrypted in DB) + Auto-Refresh + 50th-Day Alert
# =====================================================================
def _fernet(cfg):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(cfg["cloudinary_api_secret"].encode()).digest())
    return Fernet(key)


def current_token(cfg, db):
    env = cfg.get("ig_access_token", "")
    fp = hashlib.sha256(env.encode()).hexdigest()[:12]
    if env and kv_get(db, "env_token_fp") != fp:
        kv_set(db, "ig_token_enc", _fernet(cfg).encrypt(env.encode()).decode())
        kv_set(db, "ig_token_at", to_iso(utcnow()))
        kv_set(db, "env_token_fp", fp)
        return env
    enc = kv_get(db, "ig_token_enc")
    if enc:
        try:
            return _fernet(cfg).decrypt(enc.encode()).decode()
        except Exception:
            pass
    return env


class TokenError(Exception):
    pass


def resolve_host(cfg, db, token, dry=False):
    forced = (cfg.get("api_host") or "").strip()
    if forced:
        return forced
    fp = hashlib.sha256(token.encode()).hexdigest()[:12]
    if kv_get(db, "api_host_fp") == fp and kv_get(db, "api_host"):
        return kv_get(db, "api_host")
    if dry or not token:
        return "graph.instagram.com"
    ver, ig_id = cfg["api_version"], cfg.get("ig_user_id")
    for host, node in (("graph.instagram.com", "me"), ("graph.facebook.com", ig_id or "me")):
        try:
            r = requests.get(
                f"https://{host}/{ver}/{node}",
                params={"fields": "id"},
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            if r.status_code < 400 and "error" not in r.json():
                kv_set(db, "api_host", host)
                kv_set(db, "api_host_fp", fp)
                return host
        except Exception:
            pass
    return "graph.instagram.com"


def maybe_refresh_token(cfg, db, dry=False):
    at = kv_get(db, "ig_token_at")
    if not at or dry:
        return
    age = (utcnow() - from_iso(at)).days
    days_left = max(0, 60 - age)

    # 50th day (<=10 days left) par Telegram warning + 1-click /settoken prompt
    if days_left <= 10:
        today = utcnow().date().isoformat()
        if kv_get(db, "token_warn_day") != today:
            kv_set(db, "token_warn_day", today)
            notify(
                cfg,
                f"⚠️ IG Token Expiry Warning: Sirf {days_left} din bache hain!\n"
                "Bina GitHub khole update karne ke liye yahan bhejo:\n/settoken NAYA_TOKEN",
                attach_analytics_btn=True,
            )

    if cfg.get("_host") != "graph.instagram.com" or age < cfg["token_refresh_days"]:
        return
    tok = current_token(cfg, db)
    try:
        r = requests.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": tok},
            timeout=30,
        )
        data = r.json()
        if r.status_code >= 400 or "access_token" not in data:
            raise RuntimeError(json.dumps(data)[:300])
        kv_set(db, "ig_token_enc", _fernet(cfg).encrypt(data["access_token"].encode()).decode())
        kv_set(db, "ig_token_at", to_iso(utcnow()))
        notify(cfg, f"🔑 Instagram token auto-refresh ho gaya (pichla {age} din purana tha). Aage 60 din chalega.")
    except Exception as e:
        today = utcnow().date().isoformat()
        if kv_get(db, "token_alert_day") != today:
            kv_set(db, "token_alert_day", today)
            notify(
                cfg,
                f"TOKEN REFRESH FAIL ({age} din purana): {str(e)[:200]}\n"
                "Naya token bhejne ke liye Telegram me likho: /settoken NAYA_TOKEN",
            )


# =====================================================================
# Instagram + Cloudinary + Analytics + Story + Comments API
# =====================================================================
class IgApiError(RuntimeError):
    def __init__(self, message, code=None, subcode=None):
        super().__init__(message)
        self.code = code
        self.subcode = subcode


def ig_request(method, cfg, token, path, api_version=None, **kw):
    host = cfg.get("_host", "graph.instagram.com")
    ver = cfg["api_version"] if api_version is None else api_version
    prefix = f"{ver}/" if ver else ""
    url = f"https://{host}/{prefix}{path}"
    r = requests.request(method, url, headers={"Authorization": f"Bearer {token}"}, timeout=60, **kw)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"Instagram bad response: {r.text[:300]}")
    if r.status_code >= 400 or "error" in data:
        err = data.get("error", data)
        if isinstance(err, dict):
            code = err.get("code")
            subcode = err.get("error_subcode")
            if code == 190:
                raise TokenError(json.dumps(err)[:300])
            raise IgApiError(f"Instagram error: {json.dumps(err)[:400]}", code=code, subcode=subcode)
        raise IgApiError(f"Instagram error: {json.dumps(err)[:400]}")
    return data


def fetch_followers_count(cfg, token):
    ig_id = cfg.get("ig_user_id") or "me"
    try:
        data = ig_request("GET", cfg, token, f"{ig_id}", params={"fields": "followers_count"})
        val = data.get("followers_count")
        return int(val) if val is not None else None
    except TokenError:
        raise
    except Exception as e:
        print("  (followers_count fetch fail:", str(e)[:120], ")")
        return None


def _to_int(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if s:
            try:
                return int(float(s))
            except ValueError:
                return None
    if isinstance(val, dict):
        if "value" in val:
            return _to_int(val["value"])
        nums = [_to_int(v) for v in val.values()]
        nums = [n for n in nums if n is not None]
        return sum(nums) if nums else None
    return None


def _extract_insight_val(item):
    for entry in item.get("values") or []:
        if isinstance(entry, dict):
            v = _to_int(entry.get("value"))
            if v is not None:
                return v
    tv = item.get("total_value") or {}
    if isinstance(tv, dict):
        v = _to_int(tv.get("value"))
        if v is not None:
            return v
        bds = tv.get("breakdowns") or []
        total, found = 0, False
        for bd in bds:
            for res in (bd.get("results") or []):
                rv = _to_int(res.get("value"))
                if rv is not None:
                    total += rv
                    found = True
        if found:
            return total
    return _to_int(item.get("value"))


def _is_permission_error(err):
    if isinstance(err, IgApiError) and err.code in (10, 200):
        return True
    msg = str(err).lower()
    return any(k in msg for k in ("permission", "manage_insights", "capability", "advanced access"))


def fetch_media_metrics(cfg, token, media_id):
    out = {
        "views": None, "likes": None, "comments": None,
        "shares": None, "saved": None, "reach": None,
        "permalink": None, "insights_error": None,
    }
    try:
        m = ig_request("GET", cfg, token, f"{media_id}", params={"fields": "like_count,comments_count,permalink"})
        if m.get("like_count") is not None:
            out["likes"] = int(m["like_count"])
        if m.get("comments_count") is not None:
            out["comments"] = int(m["comments_count"])
        if m.get("permalink"):
            out["permalink"] = m["permalink"]
    except TokenError:
        raise
    except Exception as e:
        print(f"  (media fields fail {media_id}: {str(e)[:160]})")

    cur_ver = cfg["api_version"]
    host = cfg.get("_host", "graph.instagram.com")
    # 1. Views: try modern 'views' first, then period/version fallbacks and legacy Reel play metrics
    candidates = [
        (cur_ver, "views", {}),
        (cur_ver, "views", {"period": "lifetime"}),
    ]
    if cur_ver != "v22.0":
        candidates.append(("v22.0", "views", {}))
    if host == "graph.instagram.com":
        candidates.append(("", "views", {}))
    candidates.extend([
        (cur_ver, "plays", {}),
        ("v21.0", "plays", {}),
        ("v21.0", "ig_reels_aggregated_all_plays_count", {}),
    ])
    seen_attempts = set()
    views_err = None
    perm_blocked = False
    for api_ver, v_metric, extra in candidates:
        key = (api_ver, v_metric, tuple(sorted(extra.items())))
        if key in seen_attempts:
            continue
        seen_attempts.add(key)
        try:
            params = {"metric": v_metric, **extra}
            ins = ig_request("GET", cfg, token, f"{media_id}/insights", api_version=api_ver, params=params)
            for item in ins.get("data", []):
                val = _extract_insight_val(item)
                if val is not None:
                    out["views"] = val
                    break
            if out["views"] is not None:
                views_err = None
                break
        except TokenError:
            raise
        except Exception as e:
            if views_err is None:
                views_err = str(e)[:260]
            print(f"  (insights '{v_metric}'@{api_ver or 'unver'} fail {media_id}: {str(e)[:180]})")
            if _is_permission_error(e):
                perm_blocked = True
                break

    # Last-resort fallback: check media node's view_count if insights yielded nothing
    if out["views"] is None and not perm_blocked:
        try:
            mv = ig_request("GET", cfg, token, f"{media_id}", params={"fields": "view_count"})
            vc = _to_int(mv.get("view_count"))
            if vc is not None:
                out["views"] = vc
                views_err = None
        except TokenError:
            raise
        except Exception:
            pass

    # 2. Secondary metrics (reach, saved, shares): combined first, then per-metric fallback
    if not perm_blocked:
        try:
            ins = ig_request("GET", cfg, token, f"{media_id}/insights", params={"metric": "reach,saved,shares"})
            for item in ins.get("data", []):
                val = _extract_insight_val(item)
                if val is not None and item.get("name") in ("reach", "saved", "shares"):
                    out[item["name"]] = val
        except TokenError:
            raise
        except Exception as e:
            print(f"  (insights secondary fail {media_id}: {str(e)[:180]})")
            if not _is_permission_error(e):
                for s_metric in ("reach", "saved", "shares"):
                    try:
                        ins = ig_request("GET", cfg, token, f"{media_id}/insights", params={"metric": s_metric})
                        for item in ins.get("data", []):
                            val = _extract_insight_val(item)
                            if val is not None:
                                out[s_metric] = val
                                break
                    except TokenError:
                        raise
                    except Exception:
                        pass

    if out["views"] is None and views_err:
        out["insights_error"] = views_err
    return out


def post_first_comment(cfg, db, token, row, media_id):
    """Reel post hote hi controversial / split-opinion pehla comment post karo."""
    msg = (row["first_comment"] or "").strip()
    if not msg or not media_id or media_id == "already-published":
        return
    try:
        res = ig_request("POST", cfg, token, f"{media_id}/comments", json={"message": msg[:2000]})
        cid = res.get("id", "")
        db.execute("UPDATE reels SET first_comment_id=? WHERE id=?", (cid, row["id"]))
        db.commit()
        print(f"  First comment posted on #{row['id']}: {msg[:60]}")
    except Exception as e:
        print(f"  (first comment skip #{row['id']}: {str(e)[:120]})")


AUTO_REPLY_TEMPLATES = [
    "Bilkul sahi kaha bhai 🙌 aapki baat me dum hai!",
    "100% relatable 💯 isi liye ye line sabko hit karti hai.",
    "True words 🔥 save kar lena jab bhi yaad aaye!",
    "Respect 🗿 bahut kam log itni sachai samajh paate hain.",
    "Exactly! Aapka perspective kamaal ka hai 👇✨",
]


def auto_reply_comments(cfg, db, dry=False):
    """Recent 48h reels ke naye comments par 15 min ke andar auto-reply bhejo."""
    if dry or not cfg.get("auto_reply_comments", True):
        return 0
    cutoff = to_iso(utcnow() - dt.timedelta(hours=48))
    rows = db.execute(
        "SELECT id, media_id FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' AND posted_at >= ? "
        "ORDER BY posted_at DESC LIMIT 8",
        (cutoff,),
    ).fetchall()
    if not rows:
        return 0
    token = current_token(cfg, db)
    replied = 0
    for r in rows:
        if replied >= 6:
            break
        try:
            data = ig_request("GET", cfg, token, f"{r['media_id']}/comments", params={"fields": "id,text,username,from"})
            for c in data.get("data", []):
                cid = str(c.get("id", ""))
                uname = (c.get("username") or (c.get("from") or {}).get("username") or "").lower()
                if not cid or uname == "lensbysatendra":
                    continue
                if db.execute("SELECT 1 FROM reels WHERE first_comment_id=?", (cid,)).fetchone():
                    continue
                if db.execute("SELECT 1 FROM replied_comments WHERE comment_id=?", (cid,)).fetchone():
                    continue
                reply_text = random.choice(AUTO_REPLY_TEMPLATES)
                ig_request("POST", cfg, token, f"{cid}/replies", json={"message": reply_text})
                db.execute(
                    "INSERT OR IGNORE INTO replied_comments(comment_id, media_id, replied_at) VALUES(?,?,?)",
                    (cid, r["media_id"], to_iso(utcnow())),
                )
                db.commit()
                replied += 1
                print(f"  Auto-replied to @{uname} on reel #{r['id']}")
                if replied >= 6:
                    break
        except TokenError:
            raise
        except Exception as e:
            print(f"  (comment reply skip #{r['id']}: {str(e)[:100]})")
    return replied


def _maybe_auto_story_share(cfg, db, token, row, live_views):
    """6 ghante ke andar early viral signal par Story share + Telegram alert."""
    if row["story_shared_at"] or live_views is None:
        return
    avg_row = db.execute("SELECT AVG(views_24h) a FROM reels WHERE views_24h IS NOT NULL").fetchone()
    avg_v = avg_row["a"] if avg_row and avg_row["a"] else 0
    threshold = max(int(avg_v * 1.5), cfg["early_viral_views"])
    if live_views < threshold:
        return

    story_caption = f"🔥 Ye line abhi sabse zyada resonate kar rahi hai...\n{row['line1']} {row['line2']}\nTap to watch full Reel 👆 @lensbysatendra"
    shared_ok = False
    # Best-effort Instagram Story API (requires video/image URL; if unavailable, notify with ready caption)
    try:
        ig_id = cfg.get("ig_user_id") or "me"
        with tempfile.TemporaryDirectory() as td:
            import make_reels_1 as mr
            png = os.path.join(td, "story.png")
            mr.create_quote_image(row["line1"], row["line2"], png, tag_text="TRENDING NOW 🔥")
            pub_id = f"lensstory_{row['id']}_{int(time.time())}"
            img_url = cloud_upload_image(cfg, png, pub_id)
            try:
                sc = ig_request("POST", cfg, token, f"{ig_id}/media", json={"media_type": "STORIES", "image_url": img_url})["id"]
                wait_finished(cfg, token, sc)
                ig_request("POST", cfg, token, f"{ig_id}/media_publish", json={"creation_id": sc})
                shared_ok = True
            finally:
                cloud_delete_image(cfg, pub_id)
    except Exception as e:
        print(f"  (Auto-Story API fallback #{row['id']}: {str(e)[:120]})")

    db.execute("UPDATE reels SET story_shared_at=? WHERE id=?", (to_iso(utcnow()), row["id"]))
    db.commit()
    link = row["permalink"] or ""
    status_line = "✅ Automatically Instagram Story par share kar diya!" if shared_ok else "⚡ Story API available nahi thi — neeche ready Story caption hai:"
    notify(
        cfg,
        f"🔥 Early Viral Signal on Reel #{row['id']} ({live_views:,} views in <6h)!\n"
        f"{status_line}\n\nReady Story Caption:\n{story_caption}\n{link}",
        attach_analytics_btn=True,
    )


def _save_mode_metrics(db, row, mode, m, f_after, f_gain, now_iso):
    suf = mode  # "live", "24h", or "7d"
    eff = lambda k: m[k] if m[k] is not None else row[f"{k}_{suf}"]
    vscore = calc_viral_score(eff("views"), eff("likes"), eff("comments"), eff("shares"), eff("saved"), f_gain)
    if mode == "live":
        extra_cols = ", live_tracked_at=?"
        extra_vals = (now_iso,)
    else:
        extra_cols = f", viral_score_{suf}=?, tracked_{suf}_at=COALESCE(tracked_{suf}_at, ?)"
        extra_vals = (vscore, now_iso)
    db.execute(
        f"UPDATE reels SET views_{suf}=COALESCE(?, views_{suf}), likes_{suf}=COALESCE(?, likes_{suf}), "
        f"comments_{suf}=COALESCE(?, comments_{suf}), shares_{suf}=COALESCE(?, shares_{suf}), "
        f"saved_{suf}=COALESCE(?, saved_{suf}), reach_{suf}=COALESCE(?, reach_{suf}), "
        f"followers_{suf}=?, followers_gain_{suf}=?{extra_cols}, "
        "permalink=COALESCE(?, permalink), updated_at=? WHERE id=?",
        (
            m["views"], m["likes"], m["comments"], m["shares"], m["saved"], m["reach"],
            f_after, f_gain, *extra_vals, m["permalink"], now_iso, row["id"],
        ),
    )
    db.commit()
    return vscore


def track_analytics(cfg, db, dry=False):
    """Live (<24h), 24h, aur 7d metrics + followers_count delta + viral_score + 6h viral story funnel."""
    if dry:
        return 0
    now = utcnow()
    token = current_token(cfg, db)
    current_followers = fetch_followers_count(cfg, token)
    if current_followers is not None:
        kv_set(db, "latest_followers_count", str(current_followers))
        kv_set(db, "latest_followers_at", to_iso(now))

    rows = db.execute(
        "SELECT * FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' "
        "AND (tracked_7d_at IS NULL OR (views_24h IS NULL AND tracked_24h_at IS NOT NULL) "
        "OR (views_7d IS NULL AND tracked_7d_at IS NOT NULL)) "
        "ORDER BY publish_at DESC"
    ).fetchall()

    jobs_24h = []
    jobs_7d = []
    jobs_live = []
    jobs_backfill = []
    for row in rows:
        ref_ts = row["posted_at"] or row["publish_at"]
        if not ref_ts:
            continue
        age_hours = (now - from_iso(ref_ts)).total_seconds() / 3600.0
        if row["tracked_24h_at"] is None and age_hours >= 24.0:
            jobs_24h.append((row, "24h", age_hours))
        elif row["tracked_7d_at"] is None and age_hours >= 168.0:
            jobs_7d.append((row, "7d", age_hours))
        elif row["tracked_24h_at"] is None and age_hours >= 0.2:
            # Live metrics before 24h lock (so Mini App never stays stuck on '--')
            jobs_live.append((row, "live", age_hours))
        elif (
            (row["tracked_24h_at"] is not None and row["views_24h"] is None and age_hours <= 168.0)
            or (row["tracked_7d_at"] is not None and row["views_7d"] is None and age_hours <= 336.0)
        ):
            # Backfill missing views/insights (e.g., after Meta 24-48h delay or insights fix), cooldown 2h
            last_upd = row["updated_at"]
            if not last_upd or (now - from_iso(last_upd)).total_seconds() >= 7200:
                mode = "7d" if (row["tracked_7d_at"] is not None and row["views_7d"] is None) else "24h"
                jobs_backfill.append((row, mode, age_hours))

    # Prioritize 24h & 7d snapshots so live reels never starve them; update untracked/stalest live reels next
    jobs_live.sort(key=lambda t: (0 if t[0]["views_live"] is None else 1, t[0]["live_tracked_at"] or ""))
    jobs = jobs_24h + jobs_7d + jobs_live + jobs_backfill

    # Non-overlapping follower window per reel:
    # Reel #N ka gain = (Next posted reel ka followers_before) - (Reel #N ka followers_before)
    # Sirf latest posted reel ke liye = current_followers - followers_before
    # Isse ek hi follower change multiple reels par double-count nahi hota!
    ordered_posted = db.execute(
        "SELECT id, followers_before FROM reels WHERE status='done' AND followers_before IS NOT NULL "
        "ORDER BY COALESCE(posted_at, publish_at) ASC, id ASC"
    ).fetchall()
    next_followers_map = {}
    for idx, pr in enumerate(ordered_posted):
        if idx + 1 < len(ordered_posted):
            next_followers_map[pr["id"]] = int(ordered_posted[idx + 1]["followers_before"])
        elif current_followers is not None:
            next_followers_map[pr["id"]] = int(current_followers)

    updated = 0
    any_views_ok = False
    last_ins_err = None
    for row, mode, age_hours in jobs[:24]:
        try:
            m = fetch_media_metrics(cfg, token, row["media_id"])
        except TokenError:
            raise
        except Exception as e:
            print(f"  (analytics skip #{row['id']} {mode}: {str(e)[:120]})")
            continue

        if m["views"] is not None or m["reach"] is not None:
            any_views_ok = True
        elif m.get("insights_error") and not last_ins_err:
            last_ins_err = m["insights_error"]

        f_before = row["followers_before"]
        f_after = next_followers_map.get(row["id"])
        f_gain = (f_after - int(f_before)) if (f_after is not None and f_before is not None) else None
        vscore = _save_mode_metrics(db, row, mode, m, f_after, f_gain, to_iso(now))
        if mode == "live" and 1.0 <= age_hours <= 6.0 and m["views"] is not None:
            _maybe_auto_story_share(cfg, db, token, row, m["views"])
        updated += 1
        print(f"ANALYTICS [{mode}] #{row['id']}: views={m['views']} likes={m['likes']} f_gain={f_gain} viral={vscore}")
        # Sync views back to Google Sheet if webhook configured
        if mode in ("24h", "7d") and m["views"] is not None and row["topic"]:
            _sheet_webhook_update(cfg, row["topic"], "Used", m["views"])

    if any_views_ok:
        kv_set(db, "last_insights_error", "")
    elif last_ins_err:
        kv_set(db, "last_insights_error", last_ins_err)
        today = now.date().isoformat()
        if kv_get(db, "insights_alert_day") != today:
            kv_set(db, "insights_alert_day", today)
            notify(
                cfg,
                "⚠️ Instagram Views/Insights fetch fail ho raha hai (Likes/Comments/Followers aa rahe hain).\n"
                f"API Error: {last_ins_err[:260]}\n"
                "Check karo ki IG token me 'instagram_business_manage_insights' (ya 'instagram_manage_insights') permission enabled hai.",
                attach_analytics_btn=True,
            )
    return updated


# =====================================================================
# Cloudinary Helpers (Video + Story Image)
# =====================================================================
def _sign(params, secret):
    s = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.sha1((s + secret).encode()).hexdigest()


def cloud_upload(cfg, path, public_id):
    ts = str(int(time.time()))
    params = {"public_id": public_id, "timestamp": ts}
    url = f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/video/upload"
    with open(path, "rb") as f:
        r = requests.post(
            url,
            data={**params, "api_key": cfg["cloudinary_api_key"], "signature": _sign(params, cfg["cloudinary_api_secret"])},
            files={"file": f},
            timeout=300,
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudinary upload error: {r.text[:300]}")
    return r.json()["secure_url"]


def cloud_delete(cfg, public_id):
    try:
        ts = str(int(time.time()))
        params = {"public_id": public_id, "timestamp": ts}
        requests.post(
            f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/video/destroy",
            data={**params, "api_key": cfg["cloudinary_api_key"], "signature": _sign(params, cfg["cloudinary_api_secret"])},
            timeout=60,
        )
    except Exception:
        pass


def cloud_upload_image(cfg, path, public_id):
    ts = str(int(time.time()))
    params = {"public_id": public_id, "timestamp": ts}
    url = f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/image/upload"
    with open(path, "rb") as f:
        r = requests.post(
            url,
            data={**params, "api_key": cfg["cloudinary_api_key"], "signature": _sign(params, cfg["cloudinary_api_secret"])},
            files={"file": f},
            timeout=120,
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudinary image upload error: {r.text[:200]}")
    return r.json()["secure_url"]


def cloud_delete_image(cfg, public_id):
    try:
        ts = str(int(time.time()))
        params = {"public_id": public_id, "timestamp": ts}
        requests.post(
            f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/image/destroy",
            data={**params, "api_key": cfg["cloudinary_api_key"], "signature": _sign(params, cfg["cloudinary_api_secret"])},
            timeout=60,
        )
    except Exception:
        pass


# =====================================================================
# Smart Calendar, Google Sheets CMS, AI Self-Learning & 65% Smart Dedup
# =====================================================================
def norm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def is_similar_quote(candidate_text, existing_norm_list, threshold=0.65):
    """difflib similarity check: agar naya quote purane kisi quote se >=65% match kare to reject."""
    c = norm(candidate_text)
    if not c:
        return True
    for old in existing_norm_list:
        if c == old:
            return True
        if difflib.SequenceMatcher(None, c, old).ratio() >= threshold:
            return True
    return False


def get_active_occasion(tz):
    """calendar_events.json se aaj ka festival, exam season, ya Sunday/Monday mood detect karo."""
    if not os.path.exists(CALENDAR_EVENTS_PATH):
        return None
    try:
        with open(CALENDAR_EVENTS_PATH, "r", encoding="utf-8") as f:
            cal = json.load(f)
    except Exception:
        return None

    local = utcnow().astimezone(tz)
    mm_dd = local.strftime("%m-%d")
    for item in cal.get("fixed_dates", []):
        if item.get("mm_dd") == mm_dd:
            return item
    for item in cal.get("date_ranges", []):
        if item.get("start_mm_dd", "") <= mm_dd <= item.get("end_mm_dd", ""):
            return item
    for item in cal.get("weekly_moods", []):
        if item.get("weekday") == local.weekday():
            min_h = item.get("min_hour", 0)
            max_h = item.get("max_hour", 23)
            if min_h <= local.hour <= max_h:
                return item
    return None


def _fetch_sheet_topics(cfg):
    """Google Sheet published CSV (Topic, Status, Views) se unused topics laao."""
    url = (cfg.get("google_sheet_csv_url") or "").strip()
    if not url:
        return []
    try:
        r = requests.get(url, timeout=20)
        if r.status_code >= 400:
            return []
        reader = csv.DictReader(io.StringIO(r.text))
        topics = []
        for row in reader:
            topic = (row.get("Topic") or row.get("topic") or "").strip()
            status = (row.get("Status") or row.get("status") or "").strip().lower()
            if topic and status not in ("used", "done"):
                topics.append(topic)
        return topics
    except Exception as e:
        print("  (Google Sheet CSV skip:", str(e)[:120], ")")
        return []


def _sheet_webhook_update(cfg, topic, status="Used", views=None):
    url = (cfg.get("google_sheet_webhook_url") or "").strip()
    if not url:
        return
    try:
        requests.post(url, json={"topic": topic, "status": status, "views": views}, timeout=10)
    except Exception:
        pass


def read_topics(cfg):
    sheet_topics = _fetch_sheet_topics(cfg)
    if sheet_topics:
        return sheet_topics, True
    if not os.path.exists("Topics.txt"):
        return [], False
    with open("Topics.txt", "r", encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip()], False


def run_sunday_learning(cfg, db, dry=False):
    """Har Sunday raat top 3 highest viral_score reels (last 7 days) ko save karo for 33.33% auto-prompt injection."""
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = utcnow().astimezone(tz)
    week_key = local.strftime("%Y-W%W")
    if local.weekday() != 6 or local.hour < 20 or kv_get(db, "learning_week") == week_key:
        return

    cutoff = to_iso(utcnow() - dt.timedelta(days=7))
    top3 = db.execute(
        "SELECT id, line1, line2, topic, COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND posted_at >= ? ORDER BY vs DESC LIMIT 3",
        (cutoff,),
    ).fetchall()
    if not top3:
        return

    hooks = [
        {"id": r["id"], "line1": r["line1"], "line2": r["line2"], "topic": r["topic"] or "", "viral_score": r["vs"]}
        for r in top3
    ]
    kv_set(db, "winner_hooks_json", json.dumps(hooks, ensure_ascii=False))
    kv_set(db, "learning_week", week_key)
    summary = "\n".join(f"• #{h['id']} (Score {h['viral_score']}): {h['line1']} / {h['line2']}" for h in hooks)
    notify(
        cfg,
        f"🧠 AI Self-Learning Loop Updated ({week_key}):\n"
        f"Top 3 viral hooks agle week ke 33.33% quotes me clone honge:\n{summary}",
        attach_analytics_btn=True,
    )


def fetch_quotes(cfg, db, need, quotes_file=None):
    existing = db.execute("SELECT line1, line2 FROM reels ORDER BY id DESC LIMIT 500").fetchall()
    existing_norm = [norm(f"{r['line1']} {r['line2']}") for r in existing]
    avoid = [f"{r['line1']} / {r['line2']}" for r in existing[:40]]
    out = []

    def take(items, topic_name, mood_name):
        for q in items:
            full_text = f"{q['line1']} {q['line2']}"
            if not is_similar_quote(full_text, existing_norm, threshold=0.65):
                existing_norm.append(norm(full_text))
                q["_topic"] = topic_name
                q["_mood"] = mood_name
                out.append(q)

    if quotes_file:
        with open(quotes_file, "r", encoding="utf-8") as f:
            take(json.load(f), "Custom", "dark")
        return out[:need]

    import make_reels_1 as mr
    tz = ZoneInfo(cfg["timezone"])
    occasion = get_active_occasion(tz)
    winner_hooks = []
    raw_hooks = kv_get(db, "winner_hooks_json")
    if raw_hooks:
        try:
            winner_hooks = json.loads(raw_hooks)
        except Exception:
            pass

    topics, from_sheet = read_topics(cfg)
    if not topics and not occasion:
        raise RuntimeError("Topics.txt aur Google Sheet dono khali hain.")

    tried_occasion = False
    for _ in range(need // 12 + 3):
        if len(out) >= need:
            break
        if occasion and not tried_occasion:
            tried_occasion = True
            topic = occasion["name"]
            mood = occasion.get("mood") or mr.detect_mood(topic)
            print(f"Occasion Detected: {topic} ({mood})")
            take(mr.get_12_quotes(topic, avoid=avoid, winner_hooks=winner_hooks, occasion=occasion), topic, mood)
            continue
        if not topics:
            break

        idx = int(kv_get(db, "topic_idx", "0"))
        topic = topics[idx % len(topics)]
        kv_set(db, "topic_idx", str(idx + 1))
        mood = mr.detect_mood(topic)
        print(f"Topic: {topic} (mood={mood})")
        batch = mr.get_12_quotes(topic, avoid=avoid, winner_hooks=winner_hooks)
        take(batch, topic, mood)
        if from_sheet:
            _sheet_webhook_update(cfg, topic, status="Used")
    return out[:need]


def fill_schedule(cfg, db, quotes_file=None):
    tz = ZoneInfo(cfg["timezone"])
    now = utcnow()
    today = now.astimezone(tz).date()
    jitter = cfg["jitter_minutes"]

    todo = []
    for d in range(cfg["days_ahead"] + 1):
        day = today + dt.timedelta(days=d)
        for slot in cfg["slots"]:
            if db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day.isoformat(), slot)).fetchone():
                continue
            h, m = map(int, slot.split(":"))
            base = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            when = base + dt.timedelta(minutes=random.uniform(-jitter, jitter))
            if when <= now + dt.timedelta(minutes=3):
                continue
            todo.append((day.isoformat(), slot, when))

    if not todo:
        return 0
    todo.sort(key=lambda t: t[2])
    quotes = fetch_quotes(cfg, db, len(todo), quotes_file)
    if len(quotes) < len(todo):
        notify(cfg, f"Sirf {len(quotes)}/{len(todo)} naye unique quotes mile (65% dedup active).")

    next_tag_num = int(kv_get(db, "reminder_counter", "1"))
    for (day, slot, when), q in zip(todo, quotes):
        tag_type = (q.get("tag_type") or "REMINDER").upper()
        tag_text = f"{tag_type} #{next_tag_num:02d}" if tag_type in ("REMINDER", "LIFE RULE") else "Deep line"
        next_tag_num += 1
        db.execute(
            "INSERT OR IGNORE INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
            "topic,mood,reel_format,tag_text,first_comment) VALUES(?,?,?,?,?,?, 'pending', ?,?,?,?,?,?)",
            (
                day, slot, q["line1"].strip(), q["line2"].strip(), q["caption"].strip(),
                to_iso(when), to_iso(now),
                q.get("_topic", ""), q.get("_mood", "dark"),
                q.get("reel_format", "standard"), tag_text, q.get("first_comment", ""),
            ),
        )
    kv_set(db, "reminder_counter", str(next_tag_num))
    db.commit()
    print(f"{min(len(quotes), len(todo))} nayi reels schedule hui.")
    return min(len(quotes), len(todo))


def queue_evergreen_reposts(cfg, db, dry=False):
    """60-Day Rule: 60+ din purani 10k+ views ya 20+ followers gain wali reels ko naye BGM ke saath queue karo."""
    if dry:
        return 0
    cutoff = to_iso(utcnow() - dt.timedelta(days=60))
    winners = db.execute(
        "SELECT * FROM reels WHERE status='done' AND posted_at <= ? "
        "AND evergreen_reposted_at IS NULL "
        "AND (COALESCE(views_7d, views_24h, 0) >= 10000 OR COALESCE(followers_gain_7d, followers_gain_24h, 0) >= 20) "
        "ORDER BY COALESCE(views_7d, views_24h, 0) DESC LIMIT 1",
        (cutoff,),
    ).fetchall()
    if not winners:
        return 0

    tz = ZoneInfo(cfg["timezone"])
    today = utcnow().astimezone(tz).date()
    queued = 0
    for w in winners:
        placed = False
        for d_off in range(1, 7):
            day = (today + dt.timedelta(days=d_off)).isoformat()
            for slot in cfg["slots"]:
                if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day, slot)).fetchone():
                    h, m = map(int, slot.split(":"))
                    when = dt.datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=tz)
                    db.execute(
                        "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
                        "topic,mood,exclude_bgm,reel_format,tag_text,first_comment,source_reel_id) "
                        "VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?)",
                        (
                            day, slot, w["line1"], w["line2"], w["caption"], to_iso(when), to_iso(utcnow()),
                            w["topic"], w["mood"], w["bgm_file"], w["reel_format"] or "standard",
                            w["tag_text"] or "REMINDER", w["first_comment"] or "", w["id"],
                        ),
                    )
                    db.execute("UPDATE reels SET evergreen_reposted_at=? WHERE id=?", (to_iso(utcnow()), w["id"]))
                    db.commit()
                    notify(cfg, f"♻️ 60-Day Evergreen Repost queued: Reel #{w['id']} -> {fmt_date_ddmmyyyy(day)} {slot} (naye BGM ke saath)")
                    queued += 1
                    placed = True
                    break
            if placed:
                break
    return queued


# =====================================================================
# Render + Publish + Auto-Retry Queue
# =====================================================================
def render_reel(row, out_dir):
    import make_reels_1 as mr
    mp4 = os.path.join(out_dir, "reel.mp4")
    bgm = mr.pick_bgm(topic=row["topic"] or "", mood=row["mood"], exclude_bgm=row["exclude_bgm"])
    mp4_path, used_bgm = mr.render_full_reel(
        row["line1"],
        row["line2"],
        mp4,
        topic=row["topic"] or "",
        mood=row["mood"],
        bgm_path=bgm,
        tag_text=row["tag_text"] or f"REMINDER #{row['id']:02d}",
        reel_format=row["reel_format"] or "standard",
    )
    return mp4_path, os.path.basename(used_bgm)


def wait_finished(cfg, token, container):
    for _ in range(30):
        SLEEP(10)
        st = ig_request("GET", cfg, token, container, params={"fields": "status_code"})["status_code"]
        if st in ("FINISHED", "PUBLISHED"):
            return st
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container status: {st}")
    raise RuntimeError("Video processing 5 min me complete nahi hui.")


def post_reel(cfg, db, token, row):
    ig_id = cfg.get("ig_user_id") or "me"
    if cfg.get("_host") == "graph.facebook.com" and ig_id == "me":
        raise RuntimeError("IG_USER_ID secret zaroori hai.")

    cid = row["container_id"]
    used_bgm = row["bgm_file"] or "bgm.mp3"
    if cid:
        try:
            st = ig_request("GET", cfg, token, cid, params={"fields": "status_code"})["status_code"]
            if st == "PUBLISHED":
                # Recover real media_id from recent media by caption match if possible
                try:
                    recent = ig_request("GET", cfg, token, f"{ig_id}/media", params={"fields": "id,caption", "limit": 10})
                    want_cap = (row["caption"] or "").strip()[:120]
                    for item in recent.get("data", []):
                        if want_cap and (item.get("caption") or "").strip()[:120] == want_cap:
                            return item["id"], used_bgm
                except TokenError:
                    raise
                except Exception:
                    pass
                return "already-published", used_bgm
            if st == "FINISHED":
                mid = ig_request("POST", cfg, token, f"{ig_id}/media_publish", json={"creation_id": cid})["id"]
                return mid, used_bgm
        except TokenError:
            raise
        except Exception:
            pass

    public_id = f"lensreel_{row['id']}_{int(time.time())}"
    with tempfile.TemporaryDirectory() as td:
        mp4, used_bgm = render_reel(row, td)
        url = cloud_upload(cfg, mp4, public_id)
    try:
        container = ig_request(
            "POST", cfg, token, f"{ig_id}/media",
            json={"media_type": "REELS", "video_url": url, "caption": row["caption"][:2200]},
        )["id"]
        db.execute("UPDATE reels SET container_id=?, bgm_file=? WHERE id=?", (container, used_bgm, row["id"]))
        db.commit()
        wait_finished(cfg, token, container)
        mid = ig_request("POST", cfg, token, f"{ig_id}/media_publish", json={"creation_id": container})["id"]
        return mid, used_bgm
    finally:
        cloud_delete(cfg, public_id)


def publish_due(cfg, db, dry=False):
    if kv_get(db, "paused", "0") == "1":
        print("Autopilot PAUSED hai (/resume bhejo chalu karne ke liye).")
        return
    tz = ZoneInfo(cfg["timezone"])
    now = utcnow()
    now_iso = to_iso(now)
    max_late = dt.timedelta(minutes=cfg["max_late_minutes"])
    rows = db.execute(
        "SELECT * FROM reels WHERE status='pending' AND publish_at<=? "
        "AND (retry_after IS NULL OR retry_after<=?) ORDER BY publish_at",
        (now_iso, now_iso),
    ).fetchall()
    if not rows:
        return
    token = current_token(cfg, db)
    posted = 0
    for row in rows:
        when = from_iso(row["publish_at"])
        label = f"#{row['id']} ({fmt_local(row['publish_at'], tz)})"
        # Auto-Retry Queue: retry_after wale items ko late-skip mat karo jab tak attempts < 8
        if now - when > max_late and not row["retry_after"]:
            print(f"MISSED: {label}")
            if not dry:
                set_status(db, row["id"], "missed", error="bahut late (tick band tha)")
                notify(cfg, f"Reel {label} miss ho gayi (bahut late). Skip kar di.")
                export_analytics_json(cfg, db)
                state_push()
            continue
        if dry:
            print(f"[dry-run] post hoti: {label}  {row['line1']} / {row['line2']}")
            continue
        if posted >= cfg["max_per_tick"]:
            break

        followers_before = fetch_followers_count(cfg, token)
        if followers_before is not None:
            kv_set(db, "latest_followers_count", str(followers_before))
            kv_set(db, "latest_followers_at", to_iso(utcnow()))

        was_retry = bool(row["retry_after"])
        last_err = None
        for attempt in range(1, 3):
            set_status(db, row["id"], "processing", attempts=row["attempts"] + attempt)
            try:
                fresh = db.execute("SELECT * FROM reels WHERE id=?", (row["id"],)).fetchone()
                media, used_bgm = post_reel(cfg, db, token, fresh)
                posted_ts = to_iso(utcnow())
                set_status(
                    db, row["id"], "done",
                    media_id=str(media), bgm_file=used_bgm, error="",
                    posted_at=posted_ts, followers_before=followers_before, retry_after=None,
                )
                post_first_comment(cfg, db, token, fresh, str(media))
                print(f"DONE: {label} -> {media} (bgm={used_bgm})")
                export_analytics_json(cfg, db)
                state_push()
                if cfg.get("notify_on_post", True):
                    retry_tag = " (Auto-Retry Recovered 🔄)" if was_retry else ""
                    f_line = f"\nFollowers before: {followers_before:,}" if followers_before is not None else ""
                    notify(
                        cfg,
                        f"Posted ✅{retry_tag} {label}\n{row['line1']} / {row['line2']}{f_line}",
                        attach_analytics_btn=True,
                    )
                posted += 1
                last_err = None
                break
            except TokenError as e:
                set_status(db, row["id"], "pending", error=str(e)[:200])
                last = kv_get(db, "token_err_alert_at")
                if not last or utcnow() - from_iso(last) > dt.timedelta(hours=6):
                    kv_set(db, "token_err_alert_at", to_iso(utcnow()))
                    notify(cfg, f"🚨 INSTAGRAM TOKEN INVALID/EXPIRE: {str(e)[:250]}\nTelegram me bhejo: /settoken NAYA_TOKEN")
                return
            except Exception as e:
                last_err = e
                print(f"  koshish {attempt}/2 fail: {str(e)[:150]}")
                if attempt < 2:
                    SLEEP(20)

        if last_err is not None:
            total = db.execute("SELECT attempts FROM reels WHERE id=?", (row["id"],)).fetchone()["attempts"]
            if total >= 8:
                set_status(db, row["id"], "failed", error=str(last_err)[:300], retry_after=None)
                notify(cfg, f"❌ REEL FAIL (8 retries exhausted) {label}: {str(last_err)[:220]}")
            else:
                retry_at = to_iso(utcnow() + dt.timedelta(minutes=30))
                set_status(db, row["id"], "pending", error=str(last_err)[:300], retry_after=retry_at)
                notify(cfg, f"⏳ API Error on {label} — Auto-Retry Queue me daal diya (30 min baad dobara try hoga).")
        SLEEP(3)


# =====================================================================
# Analytics JSON + Quotes Backup Export + Weekly Telegram Cloud Backup
# =====================================================================
def export_analytics_json(cfg, db, out_path=None):
    out_path = out_path or ANALYTICS_JSON_PATH
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    rows = db.execute("SELECT * FROM reels ORDER BY day DESC, slot ASC, id ASC").fetchall()

    latest_f_raw = kv_get(db, "latest_followers_count")
    cur_f_int = int(latest_f_raw) if latest_f_raw and latest_f_raw.isdigit() else None
    ordered_f = db.execute(
        "SELECT id, followers_before FROM reels WHERE status='done' AND followers_before IS NOT NULL "
        "ORDER BY COALESCE(posted_at, publish_at) ASC, id ASC"
    ).fetchall()
    clean_f_gain = {}
    clean_f_after = {}
    for idx, pr in enumerate(ordered_f):
        fb = int(pr["followers_before"])
        fa = int(ordered_f[idx + 1]["followers_before"]) if (idx + 1 < len(ordered_f)) else cur_f_int
        if fa is not None:
            clean_f_after[pr["id"]] = fa
            clean_f_gain[pr["id"]] = fa - fb

    day_counters = {}
    reels_out = []
    backup_quotes = []
    last_post_at = None

    for r in rows:
        day = r["day"] or ""
        day_counters[day] = day_counters.get(day, 0) + 1
        rnum = day_counters[day]
        if r["posted_at"] and (not last_post_at or r["posted_at"] > last_post_at):
            last_post_at = r["posted_at"]

        reels_out.append({
            "id": r["id"],
            "day": day,
            "date_display": fmt_date_ddmmyyyy(day),
            "slot": r["slot"] or "",
            "reel_num": rnum,
            "reel_label": f"#{rnum:02d}",
            "line1": r["line1"] or "",
            "line2": r["line2"] or "",
            "topic": r["topic"] or "",
            "mood": r["mood"] or "",
            "bgm_file": r["bgm_file"] or "",
            "reel_format": r["reel_format"] or "standard",
            "status": r["status"] or "pending",
            "media_id": r["media_id"],
            "permalink": r["permalink"],
            "publish_at": r["publish_at"],
            "posted_at": r["posted_at"],
            "followers_before": r["followers_before"],
            "metrics_live": {
                "views": r["views_live"],
                "likes": r["likes_live"],
                "comments": r["comments_live"],
                "shares": r["shares_live"],
                "saved": r["saved_live"],
                "reach": r["reach_live"],
                "followers_after": clean_f_after.get(r["id"], r["followers_live"]),
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_live"]),
                "tracked_at": r["live_tracked_at"],
            },
            "metrics_24h": {
                "views": r["views_24h"] if r["tracked_24h_at"] else r["views_live"],
                "likes": r["likes_24h"] if r["tracked_24h_at"] else r["likes_live"],
                "comments": r["comments_24h"] if r["tracked_24h_at"] else r["comments_live"],
                "shares": r["shares_24h"] if r["tracked_24h_at"] else r["shares_live"],
                "saved": r["saved_24h"] if r["tracked_24h_at"] else r["saved_live"],
                "reach": r["reach_24h"] if r["tracked_24h_at"] else r["reach_live"],
                "followers_after": clean_f_after.get(r["id"], r["followers_24h"] if r["tracked_24h_at"] else r["followers_live"]),
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_24h"] if r["tracked_24h_at"] else r["followers_gain_live"]),
                "viral_score": r["viral_score_24h"],
                "is_live_preview": not bool(r["tracked_24h_at"]) and bool(r["live_tracked_at"]),
                "tracked_at": r["tracked_24h_at"] or r["live_tracked_at"],
            },
            "metrics_7d": {
                "views": r["views_7d"],
                "likes": r["likes_7d"],
                "comments": r["comments_7d"],
                "shares": r["shares_7d"],
                "saved": r["saved_7d"],
                "reach": r["reach_7d"],
                "followers_after": clean_f_after.get(r["id"], r["followers_7d"]) if r["tracked_7d_at"] else None,
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_7d"]) if r["tracked_7d_at"] else None,
                "viral_score": r["viral_score_7d"],
                "tracked_at": r["tracked_7d_at"],
            },
        })
        backup_quotes.append({
            "id": r["id"], "day": day, "topic": r["topic"],
            "line1": r["line1"], "line2": r["line2"], "caption": r["caption"],
            "status": r["status"], "views_24h": r["views_24h"], "views_7d": r["views_7d"],
        })

    latest_f = kv_get(db, "latest_followers_count")
    days_left = _token_days_left(db)
    ins_err = (kv_get(db, "last_insights_error", "") or "").strip() or None
    payload = {
        "version": VERSION,
        "account": "@lensbysatendra",
        "bot_username": (cfg.get("telegram_bot_username") or "").lstrip("@"),
        "timezone": cfg.get("timezone", "Asia/Kolkata"),
        "generated_at": to_iso(utcnow()),
        "last_post_at": last_post_at,
        "paused": kv_get(db, "paused", "0") == "1",
        "current_followers": int(latest_f) if latest_f and latest_f.isdigit() else None,
        "token_days_left": days_left,
        "token_expiry_warning": (days_left is not None and days_left <= 10),
        "insights_error": ins_err,
        "reels": reels_out,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    with open(QUOTES_BACKUP_PATH, "w", encoding="utf-8") as bf:
        json.dump(backup_quotes, bf, ensure_ascii=False, indent=2)

    print(f"Analytics JSON + quotes_backup.json export hue ({len(reels_out)} reels)")
    return out_path


def weekly_telegram_backup(cfg, db, dry=False):
    """Har Sunday state/schedule.db, analytics_data.json aur quotes_backup.json Telegram par bhejo."""
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = utcnow().astimezone(tz)
    week_key = local.strftime("%Y-W%W")
    if local.weekday() != 6 or local.hour < 21 or kv_get(db, "backup_week") == week_key:
        return
    export_analytics_json(cfg, db)
    send_telegram_document(cfg, DB_PATH, f"☁️ Weekly DB Backup ({week_key})")
    send_telegram_document(cfg, ANALYTICS_JSON_PATH, f"📊 Weekly Analytics JSON ({week_key})")
    send_telegram_document(cfg, QUOTES_BACKUP_PATH, f"📝 Weekly Quotes Backup ({week_key})")
    kv_set(db, "backup_week", week_key)


def check_posting_health(cfg, db, dry=False):
    """12 ghante se koi reel post nahi hui (aur paused nahi hai) to Red Alert bhejo."""
    if dry or kv_get(db, "paused", "0") == "1":
        return
    r = db.execute("SELECT MAX(posted_at) lp FROM reels WHERE status='done'").fetchone()
    if not r or not r["lp"]:
        return
    gap_h = (utcnow() - from_iso(r["lp"])).total_seconds() / 3600.0
    if gap_h >= 12.0:
        last_alert = kv_get(db, "health_alert_at")
        if not last_alert or (utcnow() - from_iso(last_alert)).total_seconds() >= 6 * 3600:
            kv_set(db, "health_alert_at", to_iso(utcnow()))
            notify(
                cfg,
                f"🚨 RED ALERT (Health Check): Pichle {gap_h:.1f} ghante se koi reel post nahi hui!\n"
                "GitHub Actions log ya /status check karo.",
                attach_analytics_btn=True,
            )


def daily_summary(cfg, db):
    tz = ZoneInfo(cfg["timezone"])
    local = utcnow().astimezone(tz)
    today = local.date().isoformat()
    if local.hour < 23 or kv_get(db, "summary_day") == today:
        return
    c = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) n FROM reels WHERE day=? GROUP BY status", (today,))}
    tomorrow = (local.date() + dt.timedelta(days=1)).isoformat()
    nxt = db.execute("SELECT COUNT(*) n FROM reels WHERE day=? AND status='pending'", (tomorrow,)).fetchone()["n"]
    cutoff_24h = to_iso(utcnow() - dt.timedelta(hours=24))
    agg = db.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(views_24h),0) v, COALESCE(SUM(likes_24h),0) l, "
        "COALESCE(SUM(comments_24h),0) cm, COALESCE(SUM(followers_gain_24h),0) fg "
        "FROM reels WHERE tracked_24h_at >= ?", (cutoff_24h,)
    ).fetchone()

    analytics_line = ""
    if agg and agg["n"] > 0:
        fg_sign = "+" if agg["fg"] >= 0 else ""
        analytics_line = (
            f"\n\n📊 24h Analytics ({agg['n']} reels):"
            f"\nViews: {agg['v']:,} | Likes: {agg['l']:,} | Comments: {agg['cm']:,} | Follow: {fg_sign}{agg['fg']}"
        )
    notify(
        cfg,
        f"Aaj ka summary ({fmt_date_ddmmyyyy(today)}):\n"
        f"Post hui: {c.get('done', 0)} | Fail: {c.get('failed', 0)} | Miss: {c.get('missed', 0)}\n"
        f"Kal ke liye schedule: {nxt} reels{analytics_line}",
        attach_analytics_btn=True,
    )
    kv_set(db, "summary_day", today)


def prune(db, retention_days=120):
    cutoff = to_iso(utcnow() - dt.timedelta(days=retention_days))
    n = db.execute(
        "DELETE FROM reels WHERE status IN ('done','missed','failed') AND publish_at<?",
        (cutoff,),
    ).rowcount
    db.commit()
    if n:
        print(f"{n} purani rows saaf.")


# =====================================================================
# State Branch Sync (schedule.db + analytics_data.json + quotes_backup.json)
# =====================================================================
STATE_BRANCH = "state"


def in_actions():
    return os.environ.get("GITHUB_ACTIONS") == "true" and os.path.isdir(".git")


def _git(*args, input=None):
    return subprocess.run(["git", *args], capture_output=True, input=input)


def state_pull():
    if not in_actions():
        return
    r = _git("fetch", "--depth=1", "origin", f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}")
    if r.returncode != 0:
        return
    r = _git("show", f"refs/remotes/origin/{STATE_BRANCH}:schedule.db")
    if r.returncode == 0 and r.stdout:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        with open(DB_PATH, "wb") as f:
            f.write(r.stdout)


def state_push():
    if not in_actions() or not os.path.exists(DB_PATH):
        return True
    err = b""
    files = [
        ("schedule.db", DB_PATH),
        ("analytics_data.json", ANALYTICS_JSON_PATH),
        ("quotes_backup.json", QUOTES_BACKUP_PATH),
    ]
    for _ in range(3):
        entries = []
        for name, fpath in files:
            if os.path.exists(fpath):
                blob = _git("hash-object", "-w", fpath).stdout.decode().strip()
                if blob:
                    entries.append((name, f"100644 blob {blob}\t{name}"))
        entries.sort(key=lambda x: x[0])
        tree = _git("mktree", input=("\n".join(e[1] for e in entries) + "\n").encode()).stdout.decode().strip()
        c = _git(
            "-c", "user.name=reels-bot", "-c", "user.email=reels-bot@users.noreply.github.com",
            "commit-tree", tree, "-m", f"state {to_iso(utcnow())}",
        )
        commit = c.stdout.decode().strip()
        if commit:
            p = _git("push", "--force", "origin", f"{commit}:refs/heads/{STATE_BRANCH}")
            if p.returncode == 0:
                return True
            err = p.stderr
        time.sleep(3)
    print("STATE SAVE FAIL:", err.decode(errors="ignore")[-300:])
    return False


# =====================================================================
# Lock & Commands
# =====================================================================
def acquire_lock():
    os.makedirs("data", exist_ok=True)
    if os.path.exists(LOCK_PATH) and time.time() - os.path.getmtime(LOCK_PATH) < 1800:
        return False
    with open(LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))
    return True


def release_lock():
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def run_tick(cfg, quotes_file=None, dry=False):
    path = DB_PATH
    if dry:
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "schedule.db")
        if os.path.exists(DB_PATH):
            shutil.copy(DB_PATH, path)
    if not dry:
        state_pull()
    db = open_db(path)
    try:
        db.execute("UPDATE reels SET status='pending' WHERE status='processing'")
        db.commit()
        poll_telegram_commands(cfg, db, dry)
        tok = current_token(cfg, db)
        cfg["_host"] = resolve_host(cfg, db, tok, dry)
        maybe_refresh_token(cfg, db, dry)
        run_sunday_learning(cfg, db, dry)
        queue_evergreen_reposts(cfg, db, dry)
        try:
            fill_schedule(cfg, db, quotes_file) if (quotes_file or not dry) else None
        except Exception as e:
            notify(cfg, f"Quotes generate nahi hue: {str(e)[:250]}")
        publish_due(cfg, db, dry)
        if not dry:
            try:
                track_analytics(cfg, db, dry=False)
            except TokenError as e:
                print(f"ANALYTICS TOKEN ERROR: {e}")
            except Exception as e:
                print(f"Analytics error: {str(e)[:200]}")
            try:
                auto_reply_comments(cfg, db, dry=False)
            except TokenError as e:
                print(f"COMMENT TOKEN ERROR: {e}")
            except Exception as e:
                print(f"Comment error: {str(e)[:200]}")
            check_posting_health(cfg, db, dry=False)
            daily_summary(cfg, db)
            weekly_telegram_backup(cfg, db, dry=False)
            prune(db, cfg["retention_days"])
            export_analytics_json(cfg, db)
    finally:
        db.close()
    if not dry and not state_push():
        notify(cfg, "STATE SAVE FAIL: 'state' branch par push nahi hua.")


def cmd_tick(args):
    print(f"main.py {VERSION}")
    cfg = load_config()
    require(cfg, ["cloudinary_api_secret"])
    if not args.dry_run:
        require(cfg, ["ig_access_token", "cloudinary_cloud_name", "cloudinary_api_key"])
    if not acquire_lock():
        print("Dusra tick chal raha hai, skip.")
        return
    try:
        run_tick(cfg, args.quotes, args.dry_run)
    finally:
        release_lock()


def cmd_loop(args):
    print("Loop chalu (har 5 min). Band karne ke liye Ctrl+C.")
    try:
        while True:
            cmd_tick(argparse.Namespace(quotes=None, dry_run=False))
            time.sleep(300)
    except KeyboardInterrupt:
        print("\nBand.")


def cmd_fill(args):
    cfg = load_config()
    require(cfg, ["cloudinary_api_secret"])
    db = open_db()
    fill_schedule(cfg, db, args.quotes)
    export_analytics_json(cfg, db)
    db.close()


def cmd_export(args):
    cfg = load_config()
    db = open_db()
    export_analytics_json(cfg, db)
    db.close()


def cmd_healthcheck(args):
    cfg = load_config()
    state_pull()
    db = open_db()
    check_posting_health(cfg, db, dry=False)
    db.close()


def cmd_status(args):
    cfg = load_config()
    tz = ZoneInfo(cfg["timezone"])
    db = open_db()
    counts = {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) n FROM reels GROUP BY status")}
    print("Status:", counts or "(khali)", "| Paused:", kv_get(db, "paused", "0") == "1")
    for r in db.execute("SELECT * FROM reels WHERE status='pending' ORDER BY publish_at LIMIT 8"):
        print(f"  {fmt_local(r['publish_at'], tz)}  #{r['id']}  {r['line1']} / {r['line2']}")
    db.close()


def cmd_check(args):
    cfg = load_config()
    require(cfg, ["ig_access_token", "cloudinary_api_secret"])
    db = open_db()
    token = current_token(cfg, db)
    cfg["_host"] = resolve_host(cfg, db, token)
    node = "me" if cfg["_host"] == "graph.instagram.com" else (cfg.get("ig_user_id") or "me")
    me = ig_request("GET", cfg, token, node, params={"fields": "id,username"})
    print("Instagram connected:", cfg["_host"], me, "| Followers:", fetch_followers_count(cfg, token))
    latest = db.execute(
        "SELECT id, media_id FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if latest:
        m = fetch_media_metrics(cfg, token, latest["media_id"])
        print(f"Latest reel #{latest['id']} metrics:", m)
    db.close()
    if cfg.get("telegram_bot_token"):
        notify(cfg, "Test: v9-autopilot Telegram Bot + Mini App ready!", attach_analytics_btn=True)


def main():
    p = argparse.ArgumentParser(description="Autonomous Instagram reels pipeline (v9-autopilot)")
    sub = p.add_subparsers(dest="cmd")
    t = sub.add_parser("tick"); t.add_argument("--dry-run", action="store_true"); t.add_argument("--quotes")
    t.set_defaults(fn=cmd_tick)
    sub.add_parser("loop").set_defaults(fn=cmd_loop)
    f = sub.add_parser("fill"); f.add_argument("--quotes"); f.set_defaults(fn=cmd_fill)
    sub.add_parser("export").set_defaults(fn=cmd_export)
    sub.add_parser("healthcheck").set_defaults(fn=cmd_healthcheck)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["tick"])
    args.fn(args)


if __name__ == "__main__":
    main()
