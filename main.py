#!/usr/bin/env python3
"""
main.py  -  @lensbysatendra  Autonomous Reels Pipeline (v8-analytics)

Ek 'tick' me ye sab hota hai (cron / GitHub Actions har 15-30 min me chalata hai):
  1. Instagram token refresh (expiry se pehle)
  2. Agle dino ke liye quotes generate + schedule (jitter ke saath)
  3. Jo reels ka time aa gaya unhe render -> Cloudinary -> Instagram publish
     (post se pehle current followers_count save hota hai)
  4. Publish ke baad Cloudinary se video delete + Telegram alert (📊 View Analytics Web App button)
  5. 24h aur 7d ke baad Instagram Insights (views, likes, comments, shares, saved, reach)
     aur followers_count delta (+followers gained) fetch karke DB me save
  6. state/analytics_data.json auto-export aur 'state' branch par push (Mini App live sync)
  7. Fail / token problem / daily analytics summary par Telegram alert

Commands:
  python main.py tick [--dry-run]     ek round chalao (cron isi ko chalata hai)
  python main.py loop                 PC par har 5 min me tick (Ctrl+C se band)
  python main.py check                keys / token / Telegram (+ Mini App button) test
  python main.py status               kitni reels pending/done + agli 8
  python main.py fill [--quotes f]    sirf schedule bharo (post nahi)
  python main.py export               state/analytics_data.json turant export karo
"""
import argparse
import base64
import datetime as dt
import hashlib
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

VERSION = "v8-analytics"
DB_PATH = os.path.join("state", "schedule.db")
ANALYTICS_JSON_PATH = os.path.join("state", "analytics_data.json")
LOCK_PATH = os.path.join("data", ".lock")

DEFAULT_SLOTS = ["07:30", "09:00", "10:30", "12:00", "13:30", "15:00",
                 "16:30", "18:00", "19:00", "20:00", "21:00", "22:00"]

SLEEP = time.sleep  # tests me override hota hai


# =====================================================================
# Config  (env  >  .env  >  config.json)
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
    "IG_ACCESS_TOKEN": "ig_access_token", "IG_USER_ID": "ig_user_id",
    "CLOUDINARY_CLOUD_NAME": "cloudinary_cloud_name",
    "CLOUDINARY_API_KEY": "cloudinary_api_key",
    "CLOUDINARY_API_SECRET": "cloudinary_api_secret",
    "GEMINI_API_KEY": "gemini_api_key",
    "TELEGRAM_BOT_TOKEN": "telegram_bot_token", "TELEGRAM_CHAT_ID": "telegram_chat_id",
    "MINI_APP_URL": "mini_app_url",
    "TIMEZONE": "timezone", "REEL_SLOTS": "slots", "JITTER_MINUTES": "jitter_minutes",
    "MAX_LATE_MINUTES": "max_late_minutes", "DAYS_AHEAD": "days_ahead",
    "IG_API_VERSION": "api_version", "TOKEN_REFRESH_DAYS": "token_refresh_days",
    "NOTIFY_ON_POST": "notify_on_post", "IG_API_HOST": "api_host",
    "RETENTION_DAYS": "retention_days",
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
    cfg["days_ahead"] = int(cfg.get("days_ahead", 1))          # aaj + itne din aage
    cfg["token_refresh_days"] = int(cfg.get("token_refresh_days", 30))
    cfg["max_per_tick"] = int(cfg.get("max_per_tick", 4))
    cfg["retention_days"] = int(cfg.get("retention_days", 90))
    # har successful post par Telegram message (band karna ho: NOTIFY_ON_POST=false)
    cfg["notify_on_post"] = str(cfg.get("notify_on_post", "true")).strip().lower() not in ("0", "false", "no", "off")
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
        print("       .env ya GitHub Secrets me bharo (SETUP_GUIDE.md dekho).")
        sys.exit(1)


# =====================================================================
# Time helpers  (DB me sab UTC me, dikhane me local timezone)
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
    """YYYY-MM-DD -> DD/MM/YYYY"""
    try:
        y, m, d = day_iso.split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return day_iso or ""


# =====================================================================
# Database (SQLite) + Safe v8 Analytics Migration
# =====================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS reels(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT, slot TEXT,
  line1 TEXT, line2 TEXT, caption TEXT,
  publish_at TEXT,
  status TEXT DEFAULT 'pending',   -- pending / processing / done / failed / missed
  attempts INTEGER DEFAULT 0,
  container_id TEXT, media_id TEXT, error TEXT, updated_at TEXT,
  posted_at TEXT,
  followers_before INTEGER,
  views_24h INTEGER, likes_24h INTEGER, comments_24h INTEGER,
  shares_24h INTEGER, saved_24h INTEGER, reach_24h INTEGER,
  followers_24h INTEGER, followers_gain_24h INTEGER, tracked_24h_at TEXT,
  views_7d INTEGER, likes_7d INTEGER, comments_7d INTEGER,
  shares_7d INTEGER, saved_7d INTEGER, reach_7d INTEGER,
  followers_7d INTEGER, followers_gain_7d INTEGER, tracked_7d_at TEXT,
  UNIQUE(day, slot)
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
"""

ANALYTICS_COLUMNS = [
    ("posted_at", "TEXT"),
    ("followers_before", "INTEGER"),
    ("views_24h", "INTEGER"),
    ("likes_24h", "INTEGER"),
    ("comments_24h", "INTEGER"),
    ("shares_24h", "INTEGER"),
    ("saved_24h", "INTEGER"),
    ("reach_24h", "INTEGER"),
    ("followers_24h", "INTEGER"),
    ("followers_gain_24h", "INTEGER"),
    ("tracked_24h_at", "TEXT"),
    ("views_7d", "INTEGER"),
    ("likes_7d", "INTEGER"),
    ("comments_7d", "INTEGER"),
    ("shares_7d", "INTEGER"),
    ("saved_7d", "INTEGER"),
    ("reach_7d", "INTEGER"),
    ("followers_7d", "INTEGER"),
    ("followers_gain_7d", "INTEGER"),
    ("tracked_7d_at", "TEXT"),
]


def _migrate_db(db):
    existing = {r["name"] for r in db.execute("PRAGMA table_info(reels)").fetchall()}
    added = False
    for col, col_type in ANALYTICS_COLUMNS:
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
    if kv_get(db, key) == value:      # same value par write nahi (git me faltu change na ho)
        return
    db.execute("INSERT INTO kv(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    db.commit()


def set_status(db, rid, status, **fields):
    fields["status"] = status
    fields["updated_at"] = to_iso(utcnow())
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE reels SET {cols} WHERE id=?", (*fields.values(), rid))
    db.commit()


# =====================================================================
# Telegram alerts + Inline Web App Button (📊 View Analytics)
# =====================================================================
def notify(cfg, text, attach_analytics_btn=False):
    text = f"{text}\n(main.py {VERSION})"
    print("[ALERT]", text)
    tok, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if not tok or not chat:
        return
    payload = {
        "chat_id": chat,
        "text": text[:4000],
    }
    mini_url = (cfg.get("mini_app_url") or "").strip()
    if attach_analytics_btn and mini_url.startswith("https://"):
        payload["reply_markup"] = {
            "inline_keyboard": [[
                {"text": "📊 View Analytics", "web_app": {"url": mini_url}}
            ]]
        }
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json=payload, timeout=20)
        if r.status_code >= 400:
            print("  (Telegram API error:", r.text[:200], ")")
    except Exception as e:
        print("  (Telegram bhejne me error:", str(e)[:100], ")")


# =====================================================================
# Token storage (DB me encrypted) + auto-refresh
# =====================================================================
def _fernet(cfg):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(cfg["cloudinary_api_secret"].encode()).digest())
    return Fernet(key)


def current_token(cfg, db):
    """Latest token: DB (refreshed) ya env. Naya token env me daalo to wo apne aap apna liya jata hai."""
    env = cfg.get("ig_access_token", "")
    fp = hashlib.sha256(env.encode()).hexdigest()[:12]
    if env and kv_get(db, "env_token_fp") != fp:       # user ne naya token diya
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
    """Token Instagram-login wala hai (graph.instagram.com) ya Facebook-type (graph.facebook.com)? Khud pata lagao."""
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
            r = requests.get(f"https://{host}/{ver}/{node}", params={"fields": "id"},
                             headers={"Authorization": f"Bearer {token}"}, timeout=30)
            if r.status_code < 400 and "error" not in r.json():
                kv_set(db, "api_host", host)
                kv_set(db, "api_host_fp", fp)
                print(f"Token {host} par chalta hai.")
                return host
        except Exception:
            pass
    return "graph.instagram.com"       # dono fail: asli error aage alert me dikhega


def maybe_refresh_token(cfg, db, dry=False):
    at = kv_get(db, "ig_token_at")
    if not at or cfg.get("_host") != "graph.instagram.com":    # Facebook-type token is endpoint se refresh nahi hota
        return
    age = (utcnow() - from_iso(at)).days
    if age < cfg["token_refresh_days"] or dry:
        return
    tok = current_token(cfg, db)
    try:
        r = requests.get("https://graph.instagram.com/refresh_access_token",
                         params={"grant_type": "ig_refresh_token", "access_token": tok}, timeout=30)
        data = r.json()
        if r.status_code >= 400 or "access_token" not in data:
            raise RuntimeError(json.dumps(data)[:300])
        kv_set(db, "ig_token_enc", _fernet(cfg).encrypt(data["access_token"].encode()).decode())
        kv_set(db, "ig_token_at", to_iso(utcnow()))
        notify(cfg, f"Instagram token refresh ho gaya (pichla {age} din purana tha). Aage 60 din chalega.")
    except Exception as e:
        today = utcnow().date().isoformat()
        if kv_get(db, "token_alert_day") != today:
            kv_set(db, "token_alert_day", today)
            notify(cfg, f"TOKEN REFRESH FAIL ({age} din purana token): {str(e)[:200]}\n"
                        "Meta dashboard se naya token generate karke IG_ACCESS_TOKEN update karo.")


# =====================================================================
# Instagram + Cloudinary + Analytics API Helpers
# =====================================================================
def ig_request(method, cfg, token, path, **kw):
    url = f"https://{cfg.get('_host', 'graph.instagram.com')}/{cfg['api_version']}/{path}"
    r = requests.request(method, url, headers={"Authorization": f"Bearer {token}"}, timeout=60, **kw)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"Instagram bad response: {r.text[:300]}")
    if r.status_code >= 400 or "error" in data:
        err = data.get("error", data)
        if isinstance(err, dict) and err.get("code") == 190:      # sirf ye asli "token kharab/expire" hai
            raise TokenError(json.dumps(err)[:300])
        raise RuntimeError(f"Instagram error: {json.dumps(err)[:400]}")
    return data


def fetch_followers_count(cfg, token):
    """Account ka current followers_count fetch karo (/{ig-user-id}?fields=followers_count)."""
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


def fetch_media_metrics(cfg, token, media_id):
    """Ek published Reel ke views, likes, comments, shares, saved, reach fetch karo."""
    out = {
        "views": None,
        "likes": None,
        "comments": None,
        "shares": None,
        "saved": None,
        "reach": None,
    }
    # 1. Basic media object se like_count aur comments_count (sabse reliable)
    try:
        m = ig_request("GET", cfg, token, f"{media_id}",
                       params={"fields": "like_count,comments_count"})
        if m.get("like_count") is not None:
            out["likes"] = int(m["like_count"])
        if m.get("comments_count") is not None:
            out["comments"] = int(m["comments_count"])
    except TokenError:
        raise
    except Exception as e:
        print(f"  (media fields fail {media_id}: {str(e)[:120]})")

    # 2. Insights endpoint (v22+ me 'views', purane endpoints me fallback 'plays')
    metric_sets = [
        "views,reach,saved,shares,likes,comments",
        "plays,reach,saved,shares",
    ]
    for metric_str in metric_sets:
        try:
            ins = ig_request("GET", cfg, token, f"{media_id}/insights",
                             params={"metric": metric_str})
            for item in ins.get("data", []):
                name = item.get("name")
                vals = item.get("values") or []
                val = vals[0].get("value") if vals else item.get("total_value", {}).get("value")
                if val is None:
                    continue
                val = int(val)
                if name in ("views", "plays"):
                    out["views"] = val
                elif name == "reach":
                    out["reach"] = val
                elif name == "saved":
                    out["saved"] = val
                elif name == "shares":
                    out["shares"] = val
                elif name == "likes" and out["likes"] is None:
                    out["likes"] = val
                elif name == "comments" and out["comments"] is None:
                    out["comments"] = val
            break
        except TokenError:
            raise
        except Exception as e:
            print(f"  (insights '{metric_str}' fail {media_id}: {str(e)[:120]})")
            continue

    return out


def track_analytics(cfg, db, dry=False):
    """24h aur 7d purani posted reels ke metrics + followers_count delta update karo."""
    if dry:
        return 0
    now = utcnow()
    rows = db.execute(
        "SELECT * FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' "
        "AND (tracked_24h_at IS NULL OR tracked_7d_at IS NULL) "
        "ORDER BY publish_at ASC"
    ).fetchall()

    due_jobs = []  # (row, window_key)
    for row in rows:
        ref_ts = row["posted_at"] or row["publish_at"]
        if not ref_ts:
            continue
        age_hours = (now - from_iso(ref_ts)).total_seconds() / 3600.0
        if row["tracked_24h_at"] is None and age_hours >= 24.0:
            due_jobs.append((row, "24h"))
        if row["tracked_7d_at"] is None and age_hours >= 168.0:
            due_jobs.append((row, "7d"))

    token = current_token(cfg, db)
    current_followers = fetch_followers_count(cfg, token)
    if current_followers is not None:
        kv_set(db, "latest_followers_count", str(current_followers))
        kv_set(db, "latest_followers_at", to_iso(now))

    if not due_jobs:
        return 0

    updated = 0
    for row, window in due_jobs[:10]:  # ek tick me max 10 reels track (rate-limit safe)
        try:
            metrics = fetch_media_metrics(cfg, token, row["media_id"])
        except TokenError:
            raise
        except Exception as e:
            print(f"  (analytics skip #{row['id']} {window}: {str(e)[:120]})")
            continue

        f_before = row["followers_before"]
        f_gain = None
        if current_followers is not None and f_before is not None:
            f_gain = current_followers - int(f_before)

        if window == "24h":
            db.execute(
                "UPDATE reels SET views_24h=?, likes_24h=?, comments_24h=?, "
                "shares_24h=?, saved_24h=?, reach_24h=?, followers_24h=?, "
                "followers_gain_24h=?, tracked_24h_at=?, updated_at=? WHERE id=?",
                (
                    metrics["views"], metrics["likes"], metrics["comments"],
                    metrics["shares"], metrics["saved"], metrics["reach"],
                    current_followers, f_gain, to_iso(now), to_iso(now), row["id"],
                ),
            )
        else:
            db.execute(
                "UPDATE reels SET views_7d=?, likes_7d=?, comments_7d=?, "
                "shares_7d=?, saved_7d=?, reach_7d=?, followers_7d=?, "
                "followers_gain_7d=?, tracked_7d_at=?, updated_at=? WHERE id=?",
                (
                    metrics["views"], metrics["likes"], metrics["comments"],
                    metrics["shares"], metrics["saved"], metrics["reach"],
                    current_followers, f_gain, to_iso(now), to_iso(now), row["id"],
                ),
            )
        db.commit()
        updated += 1
        print(
            f"ANALYTICS [{window}] #{row['id']}: views={metrics['views']} "
            f"likes={metrics['likes']} comments={metrics['comments']} followers_gain={f_gain}"
        )
    return updated


def _sign(params, secret):
    s = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.sha1((s + secret).encode()).hexdigest()


def cloud_upload(cfg, path, public_id):
    ts = str(int(time.time()))
    params = {"public_id": public_id, "timestamp": ts}
    url = f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/video/upload"
    with open(path, "rb") as f:
        r = requests.post(url, data={**params, "api_key": cfg["cloudinary_api_key"],
                                     "signature": _sign(params, cfg["cloudinary_api_secret"])},
                          files={"file": f}, timeout=300)
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudinary upload error: {r.text[:300]}")
    return r.json()["secure_url"]


def cloud_delete(cfg, public_id):
    """Best-effort: delete fail ho to reel post par asar nahi."""
    try:
        ts = str(int(time.time()))
        params = {"public_id": public_id, "timestamp": ts}
        requests.post(f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/video/destroy",
                      data={**params, "api_key": cfg["cloudinary_api_key"],
                            "signature": _sign(params, cfg["cloudinary_api_secret"])}, timeout=60)
    except Exception as e:
        print("  (Cloudinary delete fail:", str(e)[:100], ")")


# =====================================================================
# Quotes generate + schedule (jitter ke saath)
# =====================================================================
def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def read_topics():
    if not os.path.exists("Topics.txt"):
        return []
    with open("Topics.txt", "r", encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip()]


def fetch_quotes(cfg, db, need, quotes_file=None):
    """need jitni naye (non-duplicate) quotes laao."""
    existing = db.execute("SELECT line1, line2 FROM reels ORDER BY id DESC LIMIT 400").fetchall()
    seen = {norm(r["line1"] + r["line2"]) for r in existing}
    avoid = [f'{r["line1"]} / {r["line2"]}' for r in existing[:40]]
    out = []

    def take(items):
        for q in items:
            key = norm(q["line1"] + q["line2"])
            if key not in seen:
                seen.add(key)
                out.append(q)

    if quotes_file:
        with open(quotes_file, "r", encoding="utf-8") as f:
            take(json.load(f))
        return out[:need]

    import make_reels_1 as mr
    topics = read_topics()
    if not topics:
        raise RuntimeError("Topics.txt khali hai.")
    for _ in range(need // 12 + 3):
        if len(out) >= need:
            break
        idx = int(kv_get(db, "topic_idx", "0"))
        topic = topics[idx % len(topics)]
        kv_set(db, "topic_idx", str(idx + 1))
        print(f"Topic: {topic}")
        take(mr.get_12_quotes(topic, avoid=avoid))
    return out[:need]


def fill_schedule(cfg, db, quotes_file=None):
    tz = ZoneInfo(cfg["timezone"])
    now = utcnow()
    today = now.astimezone(tz).date()
    jitter = cfg["jitter_minutes"]

    todo = []     # (day, slot, publish_at_utc)
    for d in range(cfg["days_ahead"] + 1):
        day = today + dt.timedelta(days=d)
        for slot in cfg["slots"]:
            if db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day.isoformat(), slot)).fetchone():
                continue
            h, m = map(int, slot.split(":"))
            base = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            when = base + dt.timedelta(minutes=random.uniform(-jitter, jitter))
            if when <= now + dt.timedelta(minutes=3):       # nikal chuka slot, skip
                continue
            todo.append((day.isoformat(), slot, when))

    if not todo:
        return 0
    todo.sort(key=lambda t: t[2])
    quotes = fetch_quotes(cfg, db, len(todo), quotes_file)
    if len(quotes) < len(todo):
        notify(cfg, f"Sirf {len(quotes)}/{len(todo)} naye quotes mile. Baaki slots agle tick me bharenge.")
    for (day, slot, when), q in zip(todo, quotes):
        db.execute("INSERT OR IGNORE INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at) "
                   "VALUES(?,?,?,?,?,?, 'pending', ?)",
                   (day, slot, q["line1"].strip(), q["line2"].strip(), q["caption"].strip(),
                    to_iso(when), to_iso(now)))
    db.commit()
    print(f"{min(len(quotes), len(todo))} nayi reels schedule hui.")
    return min(len(quotes), len(todo))


# =====================================================================
# Render + publish
# =====================================================================
def render_reel(row, out_dir):
    import make_reels_1 as mr
    png = os.path.join(out_dir, "reel.png")
    mp4 = os.path.join(out_dir, "reel.mp4")
    mr.create_quote_image(row["line1"], row["line2"], png)
    if not mr.make_reel_mp4(png, "bgm.mp3", mp4, duration=5):
        raise RuntimeError("FFmpeg se video nahi bani.")
    return mp4


def wait_finished(cfg, token, container):
    for _ in range(30):                                   # max ~5 min
        SLEEP(10)
        st = ig_request("GET", cfg, token, container, params={"fields": "status_code"})["status_code"]
        if st in ("FINISHED", "PUBLISHED"):
            return st
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container status: {st}")
    raise RuntimeError("Video processing 5 min me complete nahi hui.")


def post_reel(cfg, db, token, row):
    """Ek reel publish karo. Retry me double-post na ho, isliye container_id yaad rakhte hain."""
    ig_id = cfg.get("ig_user_id") or "me"
    if cfg.get("_host") == "graph.facebook.com" and ig_id == "me":
        raise RuntimeError("IG_USER_ID secret zaroori hai (Instagram account ki numeric ID).")

    cid = row["container_id"]
    if cid:                                               # pichli koshish adhoori reh gayi thi
        try:
            st = ig_request("GET", cfg, token, cid, params={"fields": "status_code"})["status_code"]
            if st == "PUBLISHED":
                return "already-published"
            if st == "FINISHED":
                return ig_request("POST", cfg, token, f"{ig_id}/media_publish",
                                  json={"creation_id": cid})["id"]
        except TokenError:
            raise
        except Exception:
            pass                                          # naya container bana lenge

    public_id = f"lensreel_{row['id']}_{int(time.time())}"
    with tempfile.TemporaryDirectory() as td:
        mp4 = render_reel(row, td)
        url = cloud_upload(cfg, mp4, public_id)
    try:
        container = ig_request("POST", cfg, token, f"{ig_id}/media", json={
            "media_type": "REELS", "video_url": url, "caption": row["caption"][:2200]})["id"]
        db.execute("UPDATE reels SET container_id=? WHERE id=?", (container, row["id"]))
        db.commit()
        wait_finished(cfg, token, container)
        return ig_request("POST", cfg, token, f"{ig_id}/media_publish",
                          json={"creation_id": container})["id"]
    finally:
        cloud_delete(cfg, public_id)                      # success ho ya fail: free tier saaf


def publish_due(cfg, db, dry=False):
    tz = ZoneInfo(cfg["timezone"])
    now = utcnow()
    max_late = dt.timedelta(minutes=cfg["max_late_minutes"])
    rows = db.execute("SELECT * FROM reels WHERE status='pending' AND publish_at<=? "
                      "ORDER BY publish_at", (to_iso(now),)).fetchall()
    if not rows:
        return
    token = current_token(cfg, db)
    posted = 0
    for row in rows:
        when = from_iso(row["publish_at"])
        label = f"#{row['id']} ({fmt_local(row['publish_at'], tz)})"
        if now - when > max_late:
            print(f"MISSED: {label}")
            if not dry:
                set_status(db, row["id"], "missed", error="bahut late (tick/PC band tha)")
                notify(cfg, f"Reel {label} miss ho gayi (bahut late). Skip kar di.")
                export_analytics_json(cfg, db)
                state_push()
            continue
        if dry:
            print(f"[dry-run] post hoti: {label}  {row['line1']} / {row['line2']}")
            continue
        if posted >= cfg["max_per_tick"]:
            print("Is tick ka limit poora, baaki agle tick me.")
            break

        # Post karne se pehle current followers_count record karo
        followers_before = fetch_followers_count(cfg, token)
        if followers_before is not None:
            kv_set(db, "latest_followers_count", str(followers_before))
            kv_set(db, "latest_followers_at", to_iso(utcnow()))

        last_err = None
        for attempt in range(1, 4):                       # 3 retries + exponential backoff
            set_status(db, row["id"], "processing", attempts=row["attempts"] + attempt)
            try:
                fresh = db.execute("SELECT * FROM reels WHERE id=?", (row["id"],)).fetchone()
                media = post_reel(cfg, db, token, fresh)
                posted_ts = to_iso(utcnow())
                set_status(
                    db, row["id"], "done",
                    media_id=str(media),
                    error="",
                    posted_at=posted_ts,
                    followers_before=followers_before,
                )
                print(f"DONE: {label} -> {media} (followers_before={followers_before})")
                export_analytics_json(cfg, db)
                state_push()                              # turant save, taaki dobara post na ho
                if cfg.get("notify_on_post", True):
                    f_line = f"\nFollowers before post: {followers_before:,}" if followers_before is not None else ""
                    notify(
                        cfg,
                        f"Posted \u2705 {label}\n{row['line1']} / {row['line2']}{f_line}",
                        attach_analytics_btn=True,
                    )
                posted += 1
                last_err = None
                break
            except TokenError as e:
                set_status(db, row["id"], "pending", error=str(e)[:200])
                print(f"TOKEN ERROR: {e}")
                last = kv_get(db, "token_err_alert_at")
                if not last or utcnow() - from_iso(last) > dt.timedelta(hours=6):
                    kv_set(db, "token_err_alert_at", to_iso(utcnow()))
                    notify(cfg, "INSTAGRAM TOKEN INVALID/EXPIRE. Posting ruki hai.\n"
                                f"Instagram ka error: {str(e)[:300]}\n"
                                "Meta dashboard se naya token generate karke IG_ACCESS_TOKEN update karo.")
                return
            except Exception as e:
                last_err = e
                print(f"  koshish {attempt}/3 fail: {str(e)[:150]}")
                if attempt < 3:
                    SLEEP(20 * 3 ** (attempt - 1))        # 20s, 60s
        if last_err is not None:
            total = db.execute("SELECT attempts FROM reels WHERE id=?", (row["id"],)).fetchone()["attempts"]
            if total >= 6:
                set_status(db, row["id"], "failed", error=str(last_err)[:300])
                notify(cfg, f"REEL FAIL {label}: {str(last_err)[:250]}")
            else:
                set_status(db, row["id"], "pending", error=str(last_err)[:300])   # agle tick me phir
        SLEEP(3)


# =====================================================================
# Analytics JSON Export (Mini App zero-cost live data sync)
# =====================================================================
def export_analytics_json(cfg, db, out_path=None):
    """schedule.db se lightweight analytics_data.json banao (state branch par sync hota hai)."""
    out_path = out_path or ANALYTICS_JSON_PATH
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    rows = db.execute(
        "SELECT * FROM reels ORDER BY day DESC, slot ASC, id ASC"
    ).fetchall()

    # Har din ki reels ko #01, #02, #03... assign karo
    day_counters = {}
    reels_out = []

    tot_24h = {"views": 0, "likes": 0, "comments": 0, "followers_gain": 0, "tracked": 0}
    tot_7d = {"views": 0, "likes": 0, "comments": 0, "followers_gain": 0, "tracked": 0}
    posted_count = 0

    for r in rows:
        day = r["day"] or ""
        day_counters[day] = day_counters.get(day, 0) + 1
        rnum = day_counters[day]
        if r["status"] == "done":
            posted_count += 1

        if r["tracked_24h_at"]:
            tot_24h["tracked"] += 1
            tot_24h["views"] += r["views_24h"] or 0
            tot_24h["likes"] += r["likes_24h"] or 0
            tot_24h["comments"] += r["comments_24h"] or 0
            tot_24h["followers_gain"] += r["followers_gain_24h"] or 0

        if r["tracked_7d_at"]:
            tot_7d["tracked"] += 1
            tot_7d["views"] += r["views_7d"] or 0
            tot_7d["likes"] += r["likes_7d"] or 0
            tot_7d["comments"] += r["comments_7d"] or 0
            tot_7d["followers_gain"] += r["followers_gain_7d"] or 0

        reels_out.append({
            "id": r["id"],
            "day": day,
            "date_display": fmt_date_ddmmyyyy(day),
            "slot": r["slot"] or "",
            "reel_num": rnum,
            "reel_label": f"#{rnum:02d}",
            "line1": r["line1"] or "",
            "line2": r["line2"] or "",
            "status": r["status"] or "pending",
            "media_id": r["media_id"],
            "publish_at": r["publish_at"],
            "posted_at": r["posted_at"],
            "followers_before": r["followers_before"],
            "metrics_24h": {
                "views": r["views_24h"],
                "likes": r["likes_24h"],
                "comments": r["comments_24h"],
                "shares": r["shares_24h"],
                "saved": r["saved_24h"],
                "reach": r["reach_24h"],
                "followers_after": r["followers_24h"],
                "follower_increase": r["followers_gain_24h"],
                "tracked_at": r["tracked_24h_at"],
            },
            "metrics_7d": {
                "views": r["views_7d"],
                "likes": r["likes_7d"],
                "comments": r["comments_7d"],
                "shares": r["shares_7d"],
                "saved": r["saved_7d"],
                "reach": r["reach_7d"],
                "followers_after": r["followers_7d"],
                "follower_increase": r["followers_gain_7d"],
                "tracked_at": r["tracked_7d_at"],
            },
        })

    latest_f = kv_get(db, "latest_followers_count")
    payload = {
        "version": VERSION,
        "account": "@lensbysatendra",
        "timezone": cfg.get("timezone", "Asia/Kolkata"),
        "generated_at": to_iso(utcnow()),
        "current_followers": int(latest_f) if latest_f and latest_f.isdigit() else None,
        "summary": {
            "total_reels": len(reels_out),
            "posted_reels": posted_count,
            "tracked_24h": tot_24h["tracked"],
            "tracked_7d": tot_7d["tracked"],
            "total_views_24h": tot_24h["views"],
            "total_likes_24h": tot_24h["likes"],
            "total_comments_24h": tot_24h["comments"],
            "total_followers_gain_24h": tot_24h["followers_gain"],
            "total_views_7d": tot_7d["views"],
            "total_likes_7d": tot_7d["likes"],
            "total_comments_7d": tot_7d["comments"],
            "total_followers_gain_7d": tot_7d["followers_gain"],
        },
        "reels": reels_out,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Analytics JSON export hua: {out_path} ({len(reels_out)} reels)")
    return out_path


# =====================================================================
# Daily summary + cleanup
# =====================================================================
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

    # Pichle 24h me tracked hui reels ka quick snapshot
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
            f"\n\n📊 24h Analytics ({agg['n']} reels tracked):"
            f"\nViews: {agg['v']:,}  |  Likes: {agg['l']:,}  |  Comments: {agg['cm']:,}"
            f"\nFollowers Gained: {fg_sign}{agg['fg']}"
        )

    latest_f = kv_get(db, "latest_followers_count")
    f_now = f"\nCurrent Followers: {int(latest_f):,}" if latest_f and latest_f.isdigit() else ""

    notify(
        cfg,
        f"Aaj ka summary ({fmt_date_ddmmyyyy(today)}):\n"
        f"Post hui: {c.get('done', 0)}  |  Fail: {c.get('failed', 0)}  |  Miss: {c.get('missed', 0)}\n"
        f"Kal ke liye schedule: {nxt} reels{analytics_line}{f_now}",
        attach_analytics_btn=True,
    )
    kv_set(db, "summary_day", today)


def prune(db, retention_days=90):
    cutoff = to_iso(utcnow() - dt.timedelta(days=retention_days))
    n = db.execute("DELETE FROM reels WHERE status IN ('done','missed','failed') AND publish_at<?",
                   (cutoff,)).rowcount
    db.commit()
    if n:
        print(f"{n} purani rows saaf ({retention_days}+ din purani).")


# =====================================================================
# State sync: schedule.db + analytics_data.json ko 'state' branch me rakhte hain
# (main branch se alag, isliye tumhare file upload se kabhi conflict nahi hota)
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
        print("'state' branch abhi nahi hai (pehli baar): nayi DB banegi.")
        return
    r = _git("show", f"refs/remotes/origin/{STATE_BRANCH}:schedule.db")
    if r.returncode == 0 and r.stdout:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        with open(DB_PATH, "wb") as f:
            f.write(r.stdout)
        print("State 'state' branch se load hui.")


def state_push():
    """DB aur analytics_data.json ko 'state' branch par save karo (sirf 1 commit rakhte hain)."""
    if not in_actions() or not os.path.exists(DB_PATH):
        return True
    err = b""
    for _ in range(3):
        entries = []
        blob_db = _git("hash-object", "-w", DB_PATH).stdout.decode().strip()
        if blob_db:
            entries.append(("schedule.db", f"100644 blob {blob_db}\tschedule.db"))
        if os.path.exists(ANALYTICS_JSON_PATH):
            blob_json = _git("hash-object", "-w", ANALYTICS_JSON_PATH).stdout.decode().strip()
            if blob_json:
                entries.append(("analytics_data.json", f"100644 blob {blob_json}\tanalytics_data.json"))
        entries.sort(key=lambda x: x[0])
        tree_input = ("\n".join(e[1] for e in entries) + "\n").encode()
        tree = _git("mktree", input=tree_input).stdout.decode().strip()
        c = _git("-c", "user.name=reels-bot", "-c", "user.email=reels-bot@users.noreply.github.com",
                 "commit-tree", tree, "-m", f"state {to_iso(utcnow())}")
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
# Lock (do tick ek saath na chalein)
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


# =====================================================================
# Commands
# =====================================================================
def run_tick(cfg, quotes_file=None, dry=False):
    path = DB_PATH
    if dry:                                               # dry-run asli DB ko chhuta nahi
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "schedule.db")
        if os.path.exists(DB_PATH):
            shutil.copy(DB_PATH, path)
    if not dry:
        state_pull()
    db = open_db(path)
    try:
        db.execute("UPDATE reels SET status='pending' WHERE status='processing'")   # crash ke baad
        db.commit()
        tok = current_token(cfg, db)
        cfg["_host"] = resolve_host(cfg, db, tok, dry)
        maybe_refresh_token(cfg, db, dry)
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
                print(f"Analytics tracking error: {str(e)[:200]}")
            daily_summary(cfg, db)
            prune(db, cfg["retention_days"])
            export_analytics_json(cfg, db)
    finally:
        db.close()
    if not dry and not state_push():
        notify(cfg, "STATE SAVE FAIL: schedule 'state' branch par save nahi hui. Duplicate post ka risk, Actions log dekho.")


def cmd_tick(args):
    print(f"main.py {VERSION}")
    cfg = load_config()
    require(cfg, ["cloudinary_api_secret"])
    if not args.dry_run:
        require(cfg, ["ig_access_token", "cloudinary_cloud_name", "cloudinary_api_key"])
    if not acquire_lock():
        print("Dusra tick chal raha hai, ye skip.")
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


def cmd_status(args):
    cfg = load_config()
    tz = ZoneInfo(cfg["timezone"])
    db = open_db()
    counts = {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) n FROM reels GROUP BY status")}
    print("Status:", counts or "(khali)")
    for r in db.execute("SELECT * FROM reels WHERE status='pending' ORDER BY publish_at LIMIT 8"):
        print(f"  {fmt_local(r['publish_at'], tz)}  #{r['id']}  {r['line1']} / {r['line2']}")
    bad = db.execute("SELECT id, status, error FROM reels WHERE status IN ('failed','missed') "
                     "ORDER BY id DESC LIMIT 5").fetchall()
    for r in bad:
        print(f"  [{r['status']}] #{r['id']}: {r['error']}")
    db.close()


def cmd_check(args):
    cfg = load_config()
    print("Settings:")
    for k in ["ig_access_token", "ig_user_id", "cloudinary_cloud_name", "cloudinary_api_key",
              "cloudinary_api_secret", "gemini_api_key", "telegram_bot_token",
              "telegram_chat_id", "mini_app_url"]:
        print(f"  {k:24s} {'OK' if cfg.get(k) else 'khali'}")
    if not cfg.get("gemini_api_key") and not os.path.exists("api_key.txt"):
        print("  (Gemini key nahi mili: GEMINI_API_KEY ya api_key.txt chahiye)")
    require(cfg, ["ig_access_token", "cloudinary_api_secret"])
    db = open_db()
    token = current_token(cfg, db)
    me = ig_request("GET", cfg, token, "me", params={"fields": "user_id,username"})
    print("Instagram connected:", me)
    f_cnt = fetch_followers_count(cfg, token)
    print("Current followers_count:", f_cnt)
    lim = ig_request("GET", cfg, token, f"{cfg.get('ig_user_id') or me.get('user_id')}/content_publishing_limit",
                     params={"fields": "quota_usage,config"})
    print("Publishing limit:", lim)
    db.close()
    if cfg.get("telegram_bot_token"):
        notify(cfg, "Test: Telegram alerts + Mini App button sahi se chal rahe hain.", attach_analytics_btn=True)


def main():
    p = argparse.ArgumentParser(description="Autonomous Instagram reels pipeline (v8-analytics)")
    sub = p.add_subparsers(dest="cmd")
    t = sub.add_parser("tick");   t.add_argument("--dry-run", action="store_true"); t.add_argument("--quotes")
    t.set_defaults(fn=cmd_tick)
    sub.add_parser("loop").set_defaults(fn=cmd_loop)
    f = sub.add_parser("fill");   f.add_argument("--quotes"); f.set_defaults(fn=cmd_fill)
    sub.add_parser("export").set_defaults(fn=cmd_export)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["tick"])
    args.fn(args)


if __name__ == "__main__":
    main()
