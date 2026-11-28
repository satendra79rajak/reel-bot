#!/usr/bin/env python3
"""
main.py  -  @lensbysatendra  Autonomous Reels Pipeline

Ek 'tick' me ye sab hota hai (cron / GitHub Actions har 15-30 min me chalata hai):
  1. Instagram token refresh (expiry se pehle)
  2. Agle dino ke liye quotes generate + schedule (jitter ke saath)
  3. Jo reels ka time aa gaya unhe render -> Cloudinary -> Instagram publish
  4. Publish ke baad Cloudinary se video delete
  5. Fail / token problem / daily summary par Telegram alert

Commands:
  python main.py tick [--dry-run]     ek round chalao (cron isi ko chalata hai)
  python main.py loop                 PC par har 5 min me tick (Ctrl+C se band)
  python main.py check                keys / token / Telegram test
  python main.py status               kitni reels pending/done + agli 8
  python main.py fill [--quotes f]    sirf schedule bharo (post nahi)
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

VERSION = "v7-state-branch"
DB_PATH = os.path.join("state", "schedule.db")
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
    "TIMEZONE": "timezone", "REEL_SLOTS": "slots", "JITTER_MINUTES": "jitter_minutes",
    "MAX_LATE_MINUTES": "max_late_minutes", "DAYS_AHEAD": "days_ahead",
    "IG_API_VERSION": "api_version", "TOKEN_REFRESH_DAYS": "token_refresh_days",
    "NOTIFY_ON_POST": "notify_on_post", "IG_API_HOST": "api_host",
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


# =====================================================================
# Database (SQLite)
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
  UNIQUE(day, slot)
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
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
# Telegram alerts
# =====================================================================
def notify(cfg, text):
    text = f"{text}\n(main.py {VERSION})"
    print("[ALERT]", text)
    tok, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if not tok or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text[:4000]}, timeout=20)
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
# Instagram + Cloudinary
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
                state_push()
            continue
        if dry:
            print(f"[dry-run] post hoti: {label}  {row['line1']} / {row['line2']}")
            continue
        if posted >= cfg["max_per_tick"]:
            print("Is tick ka limit poora, baaki agle tick me.")
            break

        last_err = None
        for attempt in range(1, 4):                       # 3 retries + exponential backoff
            set_status(db, row["id"], "processing", attempts=row["attempts"] + attempt)
            try:
                fresh = db.execute("SELECT * FROM reels WHERE id=?", (row["id"],)).fetchone()
                media = post_reel(cfg, db, token, fresh)
                set_status(db, row["id"], "done", media_id=str(media), error="")
                print(f"DONE: {label} -> {media}")
                state_push()                                  # turant save, taaki dobara post na ho
                if cfg.get("notify_on_post", True):
                    notify(cfg, f"Posted \u2705 {label}\n{row['line1']} / {row['line2']}")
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
    notify(cfg, f"Aaj ka summary ({today}):\nPost hui: {c.get('done', 0)}  |  Fail: {c.get('failed', 0)}  |  "
                f"Miss: {c.get('missed', 0)}\nKal ke liye schedule: {nxt} reels")
    kv_set(db, "summary_day", today)


def prune(db):
    cutoff = to_iso(utcnow() - dt.timedelta(days=30))
    n = db.execute("DELETE FROM reels WHERE status IN ('done','missed','failed') AND publish_at<?",
                   (cutoff,)).rowcount
    db.commit()
    if n:
        print(f"{n} purani rows saaf.")



# =====================================================================
# State sync: schedule.db ko alag 'state' branch me rakhte hain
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
    """DB ko 'state' branch par save karo (sirf 1 commit rakhte hain, history badhti nahi)."""
    if not in_actions() or not os.path.exists(DB_PATH):
        return True
    err = b""
    for _ in range(3):
        blob = _git("hash-object", "-w", DB_PATH).stdout.decode().strip()
        tree = _git("mktree", input=f"100644 blob {blob}\tschedule.db\n".encode()).stdout.decode().strip()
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
            daily_summary(cfg, db)
            prune(db)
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
              "cloudinary_api_secret", "gemini_api_key", "telegram_bot_token", "telegram_chat_id"]:
        print(f"  {k:24s} {'OK' if cfg.get(k) else 'khali'}")
    if not cfg.get("gemini_api_key") and not os.path.exists("api_key.txt"):
        print("  (Gemini key nahi mili: GEMINI_API_KEY ya api_key.txt chahiye)")
    require(cfg, ["ig_access_token", "cloudinary_api_secret"])
    db = open_db()
    token = current_token(cfg, db)
    me = ig_request("GET", cfg, token, "me", params={"fields": "user_id,username"})
    print("Instagram connected:", me)
    lim = ig_request("GET", cfg, token, f"{cfg.get('ig_user_id') or me.get('user_id')}/content_publishing_limit",
                     params={"fields": "quota_usage,config"})
    print("Publishing limit:", lim)
    db.close()
    if cfg.get("telegram_bot_token"):
        notify(cfg, "Test: Telegram alerts sahi se chal rahe hain.")


def main():
    p = argparse.ArgumentParser(description="Autonomous Instagram reels pipeline")
    sub = p.add_subparsers(dest="cmd")
    t = sub.add_parser("tick");   t.add_argument("--dry-run", action="store_true"); t.add_argument("--quotes")
    t.set_defaults(fn=cmd_tick)
    sub.add_parser("loop").set_defaults(fn=cmd_loop)
    f = sub.add_parser("fill");   f.add_argument("--quotes"); f.set_defaults(fn=cmd_fill)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["tick"])
    args.fn(args)


if __name__ == "__main__":
    main()
