"""main_mod.py — reel-bot v10-autopilot orchestrator.

Holds the shared tick logic previously in the monolithic main.py:
state pull/push, scheduling, rendering/publishing, analytics, Telegram
commands, Sunday learning, weekly digest, health checks.

Split into clean modules (#141): config.py, db.py, ig_api.py,
telegram_bot.py, logging_setup.py, and this orchestrator. Imported by the
thin CLI entry point main.py.
"""
import datetime as dt
import hashlib
import base64
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo

import requests

from logging_setup import logger
import config as cfg_mod
import db as db_mod
import ig_api as ig_mod
import telegram_bot as tg_mod
import make_reels_1 as mr_mod
import core.learning as brain
import engine.competitor_scout as comp_scout
from publishers import ALL_PUBLISHERS
from publishers.media_host import MediaHost

VERSION = "v10-autopilot"
BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

DB_PATH = cfg_mod.DB_PATH
ANALYTICS_JSON_PATH = os.path.join("state", "analytics_data.json")
QUOTES_BACKUP_PATH = os.path.join("state", "quotes_backup.json")
CALENDAR_EVENTS_PATH = "calendar_events.json"
LOCK_PATH = os.path.join("data", ".lock")

STATE_BRANCH = "state"

_SHUTDOWN = False


# --------------------------------------------------------------------- time helpers
def _utcnow_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _utcnow():
    return dt.datetime.now(dt.timezone.utc)


def _fmt_local(iso, tz):
    try:
        return dt.datetime.fromisoformat(iso).astimezone(tz).strftime("%d %b %H:%M")
    except Exception:
        return iso or ""


def _fmt_ddmmyyyy(day_iso):
    try:
        y, m, d = str(day_iso).split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return day_iso or ""


def _utcnow_iso_minus_days(days):
    return (_utcnow() - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _iso_with_tz(when_aware):
    """Store timestamps in UTC ISO-8601 so SQLite string comparisons are timezone-safe."""
    if when_aware.tzinfo is None:
        when_aware = when_aware.replace(tzinfo=dt.timezone.utc)
    return when_aware.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _parse_utc(iso_str):
    parsed = dt.datetime.fromisoformat(iso_str)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _signal_handler(signum, frame):
    global _SHUTDOWN
    _SHUTDOWN = True
    logger.warning("Signal %s received — will flush DB and exit cleanly", signum)


def _install_signal_handlers():
    try:
        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)
    except (AttributeError, ValueError):
        pass


# --------------------------------------------------------------------- state branch sync (#151, #152)
def in_actions():
    return os.environ.get("GITHUB_ACTIONS") == "true" and os.path.isdir(".git")


def _git(*args, input=None):
    return subprocess.run(["git", *args], capture_output=True, input=input)


def state_pull(cfg=None):
    """Pull schedule.db from the 'state' branch with integrity auto-heal (#151, #0805).

    #151: if git fetch fails transiently when the state branch exists, abort
    the tick immediately instead of creating an empty DB that state_push would
    then force-wipe.
    #0805: verify PRAGMA integrity_check; if HEAD commit DB is corrupt, walk
    prior commits on origin/state until a valid DB is restored.
    """
    if not in_actions():
        return
    ls_rem = _git("ls-remote", "--heads", "origin", STATE_BRANCH)
    if ls_rem.returncode != 0:
        logger.error("state_pull: git ls-remote failed — aborting tick to avoid DB wipe")
        raise RuntimeError("state_pull: git ls-remote failed; aborting tick to protect production DB")
    if not ls_rem.stdout.strip():
        logger.info("state_pull: remote 'state' branch does not exist yet (first run)")
        return
    r = _git("fetch", "--depth=1", "origin",
             f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}")
    if r.returncode != 0:
        logger.error("state_pull: git fetch failed — aborting tick to avoid DB wipe")
        raise RuntimeError("state_pull: git fetch failed; aborting tick to protect production DB")
    r = _git("show", f"refs/remotes/origin/{STATE_BRANCH}:schedule.db")
    if r.returncode == 0 and r.stdout:
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        with open(DB_PATH, "wb") as f:
            f.write(r.stdout)
        if db_mod.verify_sqlite_file(DB_PATH):
            logger.info("state_pull: schedule.db pulled from 'state' branch (integrity OK)")
            return
        # Auto-heal from previous valid commit on state branch (#0805)
        logger.error("state_pull: schedule.db failed PRAGMA integrity_check — scanning prior state commits")
        _git("fetch", "--depth=20", "origin",
             f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}")
        rev = _git("rev-list", "-n", "15", f"refs/remotes/origin/{STATE_BRANCH}")
        for sha in rev.stdout.decode(errors="ignore").splitlines()[1:]:
            sha = sha.strip()
            if not sha:
                continue
            cand = _git("show", f"{sha}:schedule.db")
            if cand.returncode == 0 and cand.stdout:
                with open(DB_PATH, "wb") as f:
                    f.write(cand.stdout)
                if db_mod.verify_sqlite_file(DB_PATH):
                    logger.warning("state_pull: restored valid schedule.db from commit %s", sha[:10])
                    if cfg:
                        tg_mod.notify(cfg, f"⚠️ DB corruption detected at HEAD; auto-restored from state@{sha[:10]}")
                    return
        raise RuntimeError("state_pull: pulled schedule.db and recent backups failed integrity_check")
    else:
        logger.info("state_pull: no schedule.db on 'state' branch yet (first run)")


def state_push():
    """Push schedule.db + analytics JSON to the 'state' branch atomically (#152, #0804).

    Flushes SQLite WAL first via PRAGMA wal_checkpoint(TRUNCATE), then performs up
    to 3 fast-forward push retries re-fetching origin/state on each attempt so
    concurrent manual/cron runs never overwrite each other.
    """
    if not in_actions() or not os.path.exists(DB_PATH):
        return True

    db_mod.checkpoint_wal(DB_PATH)
    if not db_mod.verify_sqlite_file(DB_PATH):
        logger.error("state_push aborted: schedule.db failed PRAGMA integrity_check before push")
        return False

    files = [
        ("schedule.db", DB_PATH),
        ("analytics_data.json", ANALYTICS_JSON_PATH),
        ("quotes_backup.json", QUOTES_BACKUP_PATH),
    ]

    for attempt in range(3):
        _git("fetch", "--depth=1", "origin",
             f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}")
        entries = []
        for name, fpath in files:
            if os.path.exists(fpath):
                blob = _git("hash-object", "-w", fpath).stdout.decode().strip()
                if blob:
                    entries.append((name, f"100644 blob {blob}\t{name}"))
        entries.sort(key=lambda x: x[0])
        tree = _git("mktree",
                    input=("\n".join(e[1] for e in entries) + "\n").encode()).stdout.decode().strip()
        if not tree:
            time.sleep(2 ** attempt)
            continue

        parent_args = ["commit-tree", tree, "-m", f"state {_utcnow_iso()}"]
        has_remote = _git("rev-parse", "--verify", f"refs/remotes/origin/{STATE_BRANCH}").returncode == 0
        if has_remote:
            parent_args += ["-p", f"refs/remotes/origin/{STATE_BRANCH}"]
        c = _git(*parent_args)
        commit = c.stdout.decode().strip()
        if commit:
            p = _git("push", "origin", f"{commit}:refs/heads/{STATE_BRANCH}")
            if p.returncode == 0:
                logger.info("state_push: pushed to 'state' branch (%s)", commit[:10])
                return True
            logger.warning("state_push attempt %d failed: %s", attempt + 1,
                           p.stderr.decode(errors="ignore")[-200:])
        time.sleep(2 ** attempt)
    logger.error("STATE SAVE FAIL: could not push to 'state' branch after retries")
    return False


# --------------------------------------------------------------------- config / host / token
def resolve_host(cfg, db, token, dry=False):
    forced = (cfg.get("api_host") or "").strip()
    if forced:
        cfg["_host"] = forced
        return forced
    fp = hashlib.sha256(token.encode()).hexdigest()[:12] if token else ""
    if fp and db_mod.kv_get(db, "api_host_fp") == fp and db_mod.kv_get(db, "api_host"):
        cfg["_host"] = db_mod.kv_get(db, "api_host")
        return cfg["_host"]
    if dry or not token:
        cfg["_host"] = "graph.instagram.com"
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
                db_mod.kv_set(db, "api_host", host)
                db_mod.kv_set(db, "api_host_fp", fp)
                cfg["_host"] = host
                return host
        except Exception:
            pass
    cfg["_host"] = "graph.instagram.com"
    return "graph.instagram.com"


def current_token(cfg, db):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(
        cfg.get("cloudinary_api_secret", "").encode()).digest())
    env = cfg.get("ig_access_token", "")
    fp = hashlib.sha256(env.encode()).hexdigest()[:12]
    if env and db_mod.kv_get(db, "env_token_fp") != fp:
        db_mod.kv_set(db, "ig_token_enc", Fernet(key).encrypt(env.encode()).decode())
        db_mod.kv_set(db, "ig_token_at", _utcnow_iso())
        db_mod.kv_set(db, "env_token_fp", fp)
        return env
    enc = db_mod.kv_get(db, "ig_token_enc")
    if enc:
        try:
            return Fernet(key).decrypt(enc.encode()).decode()
        except Exception:
            pass
    return env


def maybe_refresh_token(cfg, db, dry=False):
    at = db_mod.kv_get(db, "ig_token_at")
    if not at or dry:
        return
    age = (_utcnow() - _parse_utc(at)).days
    days_left = max(0, 60 - age)

    if days_left <= 10:
        today = _utcnow().date().isoformat()
        if db_mod.kv_get(db, "token_warn_day") != today:
            db_mod.kv_set(db, "token_warn_day", today)
            tg_mod.notify(
                cfg,
                f"⚠️ IG Token Expiry Warning: Sirf {days_left} din bache hain!\n"
                "Bina GitHub khole update karne ke liye yahan bhejo:\n/settoken NAYA_TOKEN",
                attach_btn=True,
            )

    if cfg.get("_host") != "graph.instagram.com" or age < cfg["token_refresh_days"]:
        return
    tok = current_token(cfg, db)
    try:
        from cryptography.fernet import Fernet
        r = requests.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": tok},
            timeout=30,
        )
        data = r.json()
        if r.status_code >= 400 or "access_token" not in data:
            raise RuntimeError(json.dumps(data)[:300])
        key = base64.urlsafe_b64encode(hashlib.sha256(
            cfg.get("cloudinary_api_secret", "").encode()).digest())
        db_mod.kv_set(db, "ig_token_enc",
                      Fernet(key).encrypt(data["access_token"].encode()).decode())
        db_mod.kv_set(db, "ig_token_at", _utcnow_iso())
        tg_mod.notify(
            cfg,
            f"🔑 Instagram token auto-refresh ho gaya (pichla {age} din purana tha). "
            f"Aage 60 din chalega.",
        )
    except Exception as e:
        today = _utcnow().date().isoformat()
        if db_mod.kv_get(db, "token_alert_day") != today:
            db_mod.kv_set(db, "token_alert_day", today)
            tg_mod.notify(
                cfg,
                f"TOKEN REFRESH FAIL ({age} din purana): {str(e)[:200]}\n"
                "Naya token bhejne ke liye Telegram me likho: /settoken NAYA_TOKEN",
            )


# --------------------------------------------------------------------- calendar / occasion (#136, #137)
def norm(s):
    return "".join(ch for ch in (s or "").lower() if ch.isalnum() or ch.isspace()).strip()


def get_active_occasion(tz, target_date=None):
    """#136: pass target_date (the slot's actual date) instead of always 'today'
    so festival reels post on the right day.
    #137: weekly_moods evaluated against each slot's actual weekday & hour."""
    if not os.path.exists(CALENDAR_EVENTS_PATH):
        return None
    try:
        with open(CALENDAR_EVENTS_PATH, "r", encoding="utf-8") as f:
            cal = json.load(f)
    except Exception:
        return None

    local = target_date if target_date else _utcnow().astimezone(tz)
    mm_dd = local.strftime("%m-%d")
    for item in cal.get("fixed_dates", []):
        if item.get("mm_dd") == mm_dd:
            return item
    for item in cal.get("date_ranges", []):
        if item.get("start_mm_dd", "") <= mm_dd <= item.get("end_mm_dd", ""):
            return item
    local_hour = getattr(local, "hour", 12)
    for item in cal.get("weekly_moods", []):
        if item.get("weekday") == local.weekday():
            min_h = item.get("min_hour", 0)
            max_h = item.get("max_hour", 23)
            if min_h <= local_hour <= max_h:
                return item
    return None


def _fetch_sheet_topics(cfg):
    url = (cfg.get("google_sheet_csv_url") or "").strip()
    if not url:
        return []
    try:
        r = requests.get(url, timeout=20)
        if r.status_code >= 400:
            return []
        import csv, io
        reader = csv.DictReader(io.StringIO(r.text))
        topics = []
        for row in reader:
            topic = (row.get("Topic") or row.get("topic") or "").strip()
            status = (row.get("Status") or row.get("status") or "").strip().lower()
            if topic and status not in ("used", "done"):
                topics.append(topic)
        return topics
    except Exception as e:
        logger.warning("Google Sheet CSV skip: %s", str(e)[:120])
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


# --------------------------------------------------------------------- AI self-learning (#21)
def run_sunday_learning(cfg, db, dry=False):
    """Sunday night: save top-3 viral hooks AND winning slot/mood/format weights."""
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    week_key = local.strftime("%Y-W%W")
    if local.weekday() != 6 or local.hour < 20 or db_mod.kv_get(db, "learning_week") == week_key:
        return

    cutoff = _utcnow_iso_minus_days(7)
    top3 = db.execute(
        "SELECT id, line1, line2, topic, mood, reel_format, slot, "
        "COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND posted_at >= ? ORDER BY vs DESC LIMIT 3",
        (cutoff,),
    ).fetchall()
    if not top3:
        return

    hooks = [
        {"id": r["id"], "line1": r["line1"], "line2": r["line2"],
         "topic": r["topic"] or "", "viral_score": r["vs"],
         "mood": r["mood"], "reel_format": r["reel_format"], "slot": r["slot"]}
        for r in top3
    ]
    db_mod.kv_set(db, "winner_hooks_json", json.dumps(hooks, ensure_ascii=False))
    db_mod.kv_set(db, "learning_week", week_key)

    # #21: weighted performance by slot/mood/format to bias next week
    weights = _compute_slot_mood_format_weights(db)
    db_mod.kv_set(db, "slot_mood_weights", json.dumps(weights, ensure_ascii=False))

    # #0631: compute optimal word count range from top 25% of 30d reels
    word_range = _compute_optimal_word_range(db)
    if word_range:
        db_mod.kv_set(db, "optimal_word_range", json.dumps(word_range))
    _refresh_topic_stats_scores(db)

    # #0603: weekly winner DNA + loser autopsy
    autopsy = brain.run_weekly_autopsy(cfg, db)
    if autopsy:
        db_mod.kv_set(db, "weekly_autopsy_json", json.dumps(autopsy, ensure_ascii=False))
        db_mod.kv_set(db, "playbook_rules", json.dumps({"dos": autopsy["dos"], "donts": autopsy["donts"]}, ensure_ascii=False))

    summary = "\n".join(f"• #{h['id']} (Score {h['viral_score']}): {h['line1']} / {h['line2']}"
                        for h in hooks)
    word_note = f"\nOptimal word count: {word_range[0]}-{word_range[1]} words" if word_range else ""
    tg_mod.notify(
        cfg,
        f"🧠 AI Self-Learning Loop Updated ({week_key}):\n"
        f"Top 3 viral hooks + slot/mood/format weights saved:{word_note}\n{summary}",
        attach_btn=True,
    )


def compute_quote_text_stats(line1, line2):
    """Compute (word_count, char_count, reading_grade) for quote text (#0631)."""
    text = f"{line1 or ''} {line2 or ''}".strip()
    words = re.findall(r"[A-Za-z0-9\u0900-\u097F']+", text)
    wc = len(words)
    cc = len(text)
    if wc == 0:
        return 0, cc, 1.0
    avg_len = sum(len(w) for w in words) / wc
    grade = round(max(1.0, min(12.0, 0.39 * wc + 1.1 * avg_len - 2.5)), 2)
    return wc, cc, grade


def _compute_optimal_word_range(db):
    """Find optimal [min_words, max_words] among top-quartile 30d done reels (#0631)."""
    cutoff = _utcnow_iso_minus_days(30)
    rows = db.execute(
        "SELECT line1, line2, word_count, COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND posted_at >= ? ORDER BY vs DESC",
        (cutoff,),
    ).fetchall()
    if len(rows) < 4:
        return None
    top_n = max(2, len(rows) // 4)
    wcs = []
    for r in rows[:top_n]:
        wc = r["word_count"]
        if not wc:
            wc, _, _ = compute_quote_text_stats(r["line1"], r["line2"])
        if wc > 0:
            wcs.append(int(wc))
    if not wcs:
        return None
    return [max(5, min(wcs)), min(22, max(wcs))]


def _update_topic_stats(db, topic, now_iso=None):
    """Record topic usage in topic_stats table (#0630)."""
    t = (topic or "").strip()
    if not t or t.lower() == "custom":
        return
    ts = now_iso or _utcnow_iso()
    db.execute(
        "INSERT INTO topic_stats(topic, uses_total, uses_14d, avg_viral_score, last_used_at) "
        "VALUES(?, 1, 1, 0.0, ?) "
        "ON CONFLICT(topic) DO UPDATE SET uses_total=uses_total+1, uses_14d=uses_14d+1, last_used_at=?",
        (t, ts, ts),
    )


def _refresh_topic_stats_scores(db):
    """Recompute 14-day usage & rolling viral_score per topic in topic_stats (#0630)."""
    cutoff_14 = _utcnow_iso_minus_days(14)
    rows = db.execute(
        "SELECT topic, COUNT(*) total_n, "
        "SUM(CASE WHEN COALESCE(posted_at, publish_at) >= ? THEN 1 ELSE 0 END) recent_n, "
        "AVG(COALESCE(viral_score_7d, viral_score_24h, 0)) avg_vs, "
        "MAX(COALESCE(posted_at, publish_at)) last_ts "
        "FROM reels WHERE topic IS NOT NULL AND topic != '' GROUP BY topic",
        (cutoff_14,),
    ).fetchall()
    for r in rows:
        t = (r["topic"] or "").strip()
        if not t:
            continue
        db.execute(
            "INSERT INTO topic_stats(topic, uses_total, uses_14d, avg_viral_score, last_used_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(topic) DO UPDATE SET "
            "uses_total=excluded.uses_total, uses_14d=excluded.uses_14d, "
            "avg_viral_score=excluded.avg_viral_score, last_used_at=COALESCE(excluded.last_used_at, topic_stats.last_used_at)",
            (t, int(r["total_n"] or 0), int(r["recent_n"] or 0), round(float(r["avg_vs"] or 0.0), 1), r["last_ts"]),
        )
    db.commit()


def _pick_weighted_topic(db, topics, used_in_call=None):
    """Pick next topic factoring performance and 7-day fatigue cooldown (#0630)."""
    if not topics:
        return None
    used_in_call = used_in_call or set()
    now = _utcnow()
    stats = {}
    for r in db.execute("SELECT topic, uses_14d, avg_viral_score, last_used_at FROM topic_stats").fetchall():
        stats[r["topic"].strip().lower()] = dict(r)
    best_topic = None
    best_score = -1e9
    for i, t in enumerate(topics):
        tl = t.strip().lower()
        if tl in used_in_call and len(topics) > len(used_in_call):
            continue
        st = stats.get(tl)
        if not st:
            # Fresh unseen topic gets slight exploration bonus over fatigued ones
            score = 50.0 - i * 0.01
        else:
            perf = min(float(st.get("avg_viral_score") or 0.0) / 100.0, 100.0)
            uses14 = int(st.get("uses_14d") or 0)
            cooldown_pen = 0.0
            last_ts = st.get("last_used_at")
            if last_ts:
                try:
                    days_ago = max(0.0, (now - _parse_utc(last_ts)).total_seconds() / 86400.0)
                    if days_ago < 7.0:
                        cooldown_pen = (7.0 - days_ago) * 15.0
                except Exception:
                    pass
            score = perf - uses14 * 6.0 - cooldown_pen - i * 0.01
        if score > best_score:
            best_score = score
            best_topic = t
    return best_topic or topics[0]


def _compute_slot_mood_format_weights(db):
    """Rolling average viral_score per slot/mood/format (#21)."""
    out = {"slot": {}, "mood": {}, "format": {}}
    cutoff = _utcnow_iso_minus_days(30)
    for key, col in (("slot", "slot"), ("mood", "mood"), ("format", "reel_format")):
        rows = db.execute(
            f"SELECT {col} c, AVG(COALESCE(viral_score_7d, viral_score_24h, 0)) a, COUNT(*) n "
            f"FROM reels WHERE status='done' AND posted_at >= ? AND {col} IS NOT NULL AND {col} != '' "
            f"GROUP BY {col}",
            (cutoff,),
        ).fetchall()
        for r in rows:
            out[key][r["c"]] = {"avg_score": round(r["a"], 1), "n": r["n"]}
    return out


# --------------------------------------------------------------------- quotes (#145 fallback)
def is_similar_quote(candidate_text, existing_norm_list, threshold=0.65):
    import difflib
    c = norm(candidate_text)
    if not c:
        return True
    for old in existing_norm_list:
        if c == old:
            return True
        if difflib.SequenceMatcher(None, c, old).ratio() >= threshold:
            return True
    return False


def fetch_quotes(cfg, db, need, quotes_file=None):
    existing = db.execute("SELECT line1, line2 FROM reels ORDER BY id DESC LIMIT 500").fetchall()
    existing_norm = [norm(f"{r['line1']} {r['line2']}") for r in existing]
    avoid = [f"{r['line1']} / {r['line2']}" for r in existing[:40]]
    out = []

    def take(items, topic_name, mood_name):
        for q in items:
            full_text = f"{q.get('line1', '')} {q.get('line2', '')}"
            if (
                not is_similar_quote(full_text, existing_norm, threshold=0.65)
                and not brain.is_semantically_duplicate(db, q.get("line1", ""), q.get("line2", ""), threshold=0.72)
            ):
                existing_norm.append(norm(full_text))
                q["_topic"] = topic_name
                q["_mood"] = mood_name
                out.append(q)

    if quotes_file:
        try:
            with open(quotes_file, "r", encoding="utf-8") as f:
                take(json.load(f), "Custom", "dark")
        except Exception as e:
            logger.warning("quotes_file load fail: %s", e)
        return out[:need]

    tz = ZoneInfo(cfg["timezone"])
    winner_hooks = []
    raw_hooks = db_mod.kv_get(db, "winner_hooks_json")
    if raw_hooks:
        try:
            winner_hooks = json.loads(raw_hooks)
        except Exception:
            pass
    word_range = None
    raw_wr = db_mod.kv_get(db, "optimal_word_range")
    if raw_wr:
        try:
            word_range = json.loads(raw_wr)
        except Exception:
            pass

    topics, from_sheet = read_topics(cfg)
    if not topics:
        raise RuntimeError("Topics.txt aur Google Sheet dono khali hain.")

    tried_occasion = False
    used_topics_in_call = set()
    for _ in range(need // 12 + 3):
        if len(out) >= need:
            break
        target_dt = _utcnow().astimezone(tz) + dt.timedelta(days=1)
        occasion = get_active_occasion(tz, target_date=target_dt)  # #136
        if occasion and not tried_occasion:
            tried_occasion = True
            topic = occasion["name"]
            mood = occasion.get("mood") or mr_mod.detect_mood(topic)
            logger.info("Occasion Detected: %s (%s)", topic, mood)
            batch = mr_mod.get_12_quotes(topic, avoid=avoid,
                                         winner_hooks=winner_hooks, occasion=occasion,
                                         word_range=word_range)
            take(batch, topic, mood)
            continue
        if not topics:
            break
        idx = int(db_mod.kv_get(db, "topic_idx", "0"))
        topic = _pick_weighted_topic(db, topics, used_topics_in_call) or topics[idx % len(topics)]
        used_topics_in_call.add(topic.strip().lower())
        db_mod.kv_set(db, "topic_idx", str(idx + 1))
        mood = mr_mod.detect_mood(topic)
        logger.info("Topic: %s (mood=%s)", topic, mood)
        batch = mr_mod.get_12_quotes(topic, avoid=avoid, winner_hooks=winner_hooks,
                                     word_range=word_range)
        _update_topic_stats(db, topic)
        take(batch, topic, mood)
        if from_sheet:
            _sheet_webhook_update(cfg, topic, status="Used")
    return out[:need]


# --------------------------------------------------------------------- schedule filling (#131, #135, #139, #140)
def _sanitize_pending_queue(db, cfg_comp, max_per_day=4):
    """Purge weak/off-niche future pending reels AND prevent >max_per_day double-booking on slot updates."""
    if not cfg_comp:
        return 0
    now_iso = _utcnow_iso()
    rows = db.execute(
        "SELECT id, day, line1, line2 FROM reels WHERE status='pending' AND publish_at > ? ORDER BY id DESC",
        (now_iso,),
    ).fetchall()
    removed = 0
    for r in rows:
        ok, reason = comp_scout.validate_quote_fit(r["line1"], r["line2"], cfg_comp)
        if not ok:
            db.execute("DELETE FROM reels WHERE id=?", (r["id"],))
            removed += 1
            logger.info("Queue sanitizer removed weak/off-niche pending #%s (%s): %s", r["id"], reason, r["line1"])

    # Trim any day that exceeded max_per_day due to slot time updates; prefer keeping upcoming peak-slot entries
    cap = max(1, int(max_per_day or 4))
    over_days = db.execute(
        "SELECT day, COUNT(*) c FROM reels WHERE status IN ('pending','processing','done') "
        "GROUP BY day HAVING c > ?",
        (cap,),
    ).fetchall()
    for od in over_days:
        excess = int(od["c"]) - cap
        victims = db.execute(
            "SELECT id FROM reels WHERE day=? AND status='pending' "
            "ORDER BY CASE WHEN publish_at <= ? THEN 0 "
            "WHEN slot IN ('10:30','13:30','19:00','21:30','11:00','14:30','19:30','22:00') THEN 2 ELSE 1 END ASC, "
            "id ASC LIMIT ?",
            (od["day"], now_iso, excess),
        ).fetchall()
        for v in victims:
            db.execute("DELETE FROM reels WHERE id=?", (v["id"],))
            removed += 1
            logger.info("Queue sanitizer trimmed excess slot #%s on %s (cap=%d)", v["id"], od["day"], cap)

    if removed:
        db.commit()
    return removed


def fill_schedule(cfg, db, quotes_file=None):
    tz = ZoneInfo(cfg["timezone"])
    now = _utcnow()
    today = now.astimezone(tz).date()
    jitter = cfg["jitter_minutes"]  # #171 widened to ±20-25 via config default

    cfg_comp = None if quotes_file else comp_scout.load_competitor_config()
    if cfg_comp and cfg_comp.get("enabled"):
        _sanitize_pending_queue(db, cfg_comp, max_per_day=len(cfg.get("slots") or [1, 2, 3, 4]))

    todo = []
    for d in range(cfg["days_ahead"] + 1):
        day = today + dt.timedelta(days=d)
        # #135: weekend slots override evaluated per target day
        use_slots = list(cfg["weekend_slots"]) if day.weekday() >= 5 else list(cfg["slots"])
        existing_day_cnt = db.execute(
            "SELECT COUNT(*) FROM reels WHERE day=? AND status IN ('pending','processing','done')",
            (day.isoformat(),),
        ).fetchone()[0]
        day_need = max(0, len(use_slots) - int(existing_day_cnt or 0))
        if day_need == 0:
            continue
        added_today = 0
        for slot in use_slots:
            if added_today >= day_need:
                break
            if db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?",
                          (day.isoformat(), slot)).fetchone():
                continue
            h, m = map(int, slot.split(":"))
            base = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            when = base + dt.timedelta(minutes=random.uniform(-jitter, jitter))
            # #131: clamp instead of silently dropping
            if when <= now + dt.timedelta(minutes=4):
                when = now + dt.timedelta(minutes=4)
            todo.append((day.isoformat(), slot, when))
            added_today += 1

    if not todo:
        return 0
    todo.sort(key=lambda t: t[2])

    tok = current_token(cfg, db) if cfg_comp else ""
    if cfg_comp and cfg_comp.get("enabled") and cfg_comp.get("pages") and tok:
        from collections import defaultdict
        by_day = defaultdict(list)
        for item in todo:
            by_day[item[0]].append(item)
        todo = []
        quotes = []
        sched_start = time.monotonic()
        for day_key in sorted(by_day.keys()):
            if todo and (time.monotonic() - sched_start) > 300:
                logger.info("Schedule backfill budget reached (300s); remaining days will fill next tick.")
                break
            day_slots = by_day[day_key]
            comp_picks = comp_scout.collect_day_competitor_quotes(
                cfg, db, tok, len(day_slots), cfg_comp=cfg_comp
            )
            if len(comp_picks) < len(day_slots):
                need_extra = len(day_slots) - len(comp_picks)
                extra = []
                try:
                    if not (comp_scout._COOLDOWN_UNTIL and all(v > time.time() for v in comp_scout._COOLDOWN_UNTIL.values())):
                        extra = fetch_quotes(cfg, db, need_extra)
                except Exception as e:
                    logger.warning("Fallback fetch_quotes skip: %s", str(e)[:120])
                if len(extra) < need_extra and os.path.exists("quotes.json"):
                    extra.extend(fetch_quotes(cfg, db, need_extra - len(extra), quotes_file="quotes.json"))
                comp_picks.extend(extra[:need_extra])
            for s_item, q_item in zip(day_slots, comp_picks):
                todo.append(s_item)
                quotes.append(q_item)
    else:
        quotes = fetch_quotes(cfg, db, len(todo), quotes_file)
        if len(quotes) < len(todo):
            tg_mod.notify(cfg, f"Sirf {len(quotes)}/{len(todo)} naye unique quotes mile (65% dedup active).")

    next_tag_num = int(db_mod.kv_get(db, "reminder_counter", "1"))
    bandit_rec = brain.sample_bandit_arm(
        db,
        cfg.get("slots") or ["10:30", "15:00", "21:00"],
        list(mr_mod.MOOD_PALETTES.keys()),
        mr_mod.TEMPLATE_DNAS,
    )
    for (day, slot, when), q in zip(todo, quotes):
        tag_type = (q.get("tag_type") or "REMINDER").upper()
        # #140: cycle counters cleanly per themed series (01-30)
        tag_num = ((next_tag_num - 1) % 30) + 1
        next_tag_num += 1
        tag_text = f"{tag_type} #{tag_num:02d}" if tag_type in ("REMINDER", "LIFE RULE") else "Deep line"
        wc, cc, grade = compute_quote_text_stats(q["line1"], q["line2"])
        tdna = q.get("template_dna")
        if tdna not in mr_mod.TEMPLATE_DNAS:
            tdna = bandit_rec["template_dna"] if slot == bandit_rec["slot"] else mr_mod.assign_template_dna(q.get("_mood", "dark"), q.get("reel_format", "standard"))
        cur = db.execute(
            "INSERT OR IGNORE INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
            "topic,mood,bgm_file,reel_format,template_dna,tag_text,first_comment,word_count,char_count,reading_grade,"
            "target_duration,competitor_source,bgm_cache_key) "
            "VALUES(?,?,?,?,?,?, 'pending', ?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                day, slot, q["line1"].strip(), q["line2"].strip(), q["caption"].strip(),
                _iso_with_tz(when), _utcnow_iso(),
                q.get("_topic", ""), q.get("_mood", "dark"), q.get("bgm_file") or None,
                q.get("reel_format", "standard"), tdna, tag_text, q.get("first_comment", ""),
                wc, cc, grade,
                q.get("target_duration"), q.get("competitor_source"), q.get("bgm_cache_key"),
            ),
        )
        if cur.lastrowid:
            brain.index_quote_embedding(db, cur.lastrowid, q["line1"], q["line2"])
        _update_topic_stats(db, q.get("_topic", ""))
    db_mod.kv_set(db, "reminder_counter", str(next_tag_num))
    db.commit()
    logger.info("%d nayi reels schedule hui.", min(len(quotes), len(todo)))
    return min(len(quotes), len(todo))


# --------------------------------------------------------------------- render / publish (#26-29, #9)
def _resolve_cached_competitor_bgm(row_dict, out_dir, db=None):
    cache_key = row_dict.get("bgm_cache_key")
    if not cache_key:
        return None
    owns_con = False
    con = db
    try:
        if con is None and os.path.exists(DB_PATH):
            con = sqlite3.connect(DB_PATH, timeout=15)
            con.row_factory = sqlite3.Row
            owns_con = True
        if con is None:
            return None
        rec = con.execute(
            "SELECT bgm_bytes FROM competitor_bgm_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
        if rec and rec["bgm_bytes"]:
            out_mp3 = os.path.join(out_dir, f"{cache_key}.mp3")
            with open(out_mp3, "wb") as f:
                f.write(rec["bgm_bytes"])
            return out_mp3
    except Exception as e:
        logger.warning("competitor BGM cache load failed (%s): %s", cache_key, e)
    finally:
        if owns_con and con is not None:
            con.close()
    return None


def render_reel(row, out_dir, db=None, cover_out=None):
    row_dict = dict(row)
    cached_bgm = _resolve_cached_competitor_bgm(row_dict, out_dir, db=db)
    if cached_bgm:
        bgm = cached_bgm
        custom_start = 0.0
    else:
        bgm = mr_mod.pick_bgm(topic=row_dict.get("topic") or "", mood=row_dict.get("mood"),
                              exclude_bgm=row_dict.get("exclude_bgm"))
        custom_start = None
    mp4 = os.path.join(out_dir, "reel.mp4")
    tdna = row_dict.get("template_dna")
    target_dur = row_dict.get("target_duration")
    mp4_path, used_bgm = mr_mod.render_full_reel(
        row_dict["line1"], row_dict["line2"], mp4,
        topic=row_dict.get("topic") or "", mood=row_dict.get("mood"), bgm_path=bgm,
        tag_text=row_dict.get("tag_text") or f"REMINDER #{row_dict['id']:02d}",
        reel_format=row_dict.get("reel_format") or "standard",
        template_dna=tdna,
        cover_out=cover_out,
        target_duration=target_dur,
        custom_bgm_start_sec=custom_start,
    )
    return mp4_path, os.path.basename(used_bgm)


def post_reel(cfg, db, token, row):
    ig_id = cfg.get("ig_user_id") or "me"
    if cfg.get("_host") == "graph.facebook.com" and ig_id == "me":
        raise RuntimeError("IG_USER_ID secret zaroori hai.")

    cid = row["container_id"]
    used_bgm = row["bgm_file"] or "bgm.mp3"
    if cid:
        try:
            st = ig_mod.ig_request("GET", cfg, token, cid,
                                   params={"fields": "status_code"})["status_code"]
            if st == "PUBLISHED":
                mid = _recover_media_id(cfg, token, ig_id, row)
                return (mid or "already-published"), used_bgm
            if st == "FINISHED":
                mid = ig_mod.ig_request("POST", cfg, token, f"{ig_id}/media_publish",
                                        json={"creation_id": cid})["id"]
                db_mod.record_recent_media(db, mid, row["caption"], _utcnow_iso())  # #154
                return mid, used_bgm
        except Exception:
            pass

    public_id = f"lensreel_{row['id']}_{int(time.time())}"
    cover_public_id = f"{public_id}_cov"
    cover_url = None
    with tempfile.TemporaryDirectory() as td:
        cov_path = os.path.join(td, "cover.jpg")
        mp4, used_bgm = render_reel(row, td, db=db, cover_out=cov_path)
        _maybe_mirror_telegram_channel(cfg, mp4, row)  # #100 / #30 cross-platform
        url = ig_mod._cloudinary_upload(cfg, mp4, public_id)
        if os.path.exists(cov_path):
            try:
                cover_url = ig_mod._cloudinary_upload(cfg, cov_path, cover_public_id, resource_type="image")
            except Exception as e:
                logger.warning("cover upload skip #%s: %s", row["id"], str(e)[:100])
                cover_url = None
    try:
        payload_row = {**dict(row), "video_url": url}
        if cover_url:
            payload_row["cover_url"] = cover_url
        container = ig_mod.ig_request(
            "POST", cfg, token, f"{ig_id}/media",
            json=ig_mod.build_media_payload(payload_row, cfg),
        )["id"]
        db.execute("UPDATE reels SET container_id=?, bgm_file=? WHERE id=?",
                   (container, used_bgm, row["id"]))
        db.commit()
        st = _wait_finished(cfg, token, container)
        if st == "FINISHED":
            mid = ig_mod.ig_request("POST", cfg, token, f"{ig_id}/media_publish",
                                    json={"creation_id": container})["id"]
        else:
            mid = _recover_media_id(cfg, token, ig_id, row) or "already-published"
        db_mod.record_recent_media(db, str(mid), row["caption"], _utcnow_iso())  # #154
        return str(mid), used_bgm
    finally:
        ig_mod._cloudinary_delete(cfg, public_id)
        if cover_url:
            ig_mod._cloudinary_delete(cfg, cover_public_id, resource_type="image")


def _wait_finished(cfg, token, container):
    # #87: shorter total window to respect 20-min job timeout
    for _ in range(18):
        time.sleep(8)
        st = ig_mod.ig_request("GET", cfg, token, container,
                               params={"fields": "status_code"})["status_code"]
        if st in ("FINISHED", "PUBLISHED"):
            return st
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container status: {st}")
    raise RuntimeError("Video processing 5 min me complete nahi hui.")


def _recover_media_id(cfg, token, ig_id, row):
    """#154: match recent IG media by timestamp window + caption prefix."""
    try:
        recent = ig_mod.ig_request("GET", cfg, token, f"{ig_id}/media",
                                   params={"fields": "id,caption,timestamp", "limit": 12})
        want = (row["caption"] or "").strip()[:60]
        cutoff = _utcnow_iso_minus_days(3)
        for item in recent.get("data", []):
            if want and (item.get("caption") or "").strip()[:60] == want:
                return item["id"]
    except Exception:
        pass
    return None


def _maybe_mirror_telegram_channel(cfg, mp4_path, row):
    """#100 / #30: optional auto-mirror published reels to a public Telegram channel."""
    channel = (cfg.get("telegram_channel_id") or "").strip()
    tok = cfg.get("telegram_bot_token")
    if not channel or not tok or not os.path.exists(mp4_path):
        return
    try:
        with open(mp4_path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{tok}/sendVideo",
                data={"chat_id": channel, "caption": f"{row['line1']} / {row['line2']}"[:1000]},
                files={"video": ("reel.mp4", f)},
                timeout=60,
            )
    except Exception as e:
        logger.warning("Telegram channel mirror skip: %s", str(e)[:120])


# --------------------------------------------------------------------- publish due queue (#134, #159)
def publish_due(cfg, db, dry=False):
    if db_mod.kv_get(db, "paused", "0") == "1":
        logger.info("Autopilot PAUSED hai (/resume bhejo chalu karne ke liye).")
        return
    tz = ZoneInfo(cfg["timezone"])
    now = _utcnow()
    now_iso = _utcnow_iso()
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
        if _SHUTDOWN:
            logger.info("Shutdown requested — stopping publish queue")
            return
        when = _parse_utc(row["publish_at"])
        label = f"#{row['id']} ({_fmt_local(row['publish_at'], tz)})"
        if now - when > max_late and not row["retry_after"]:
            # #134: auto-reschedule missed reels into next open future slot
            if _reschedule_missed(cfg, db, row):
                logger.info("MISSED rescheduled: %s", label)
                tg_mod.notify(cfg, f"⏰ Reel {label} miss ho gayi — agle khali slot me reschedule kar diya.")
            else:
                db_mod.set_status(db, row["id"], "missed", error="bahut late (tick band tha)")
                tg_mod.notify(cfg, f"Reel {label} miss ho gayi (bahut late). Skip kar di.")
                export_analytics_json(cfg, db)
                state_push()
            continue
        if dry:
            print(f"[dry-run] post hoti: {label}  {row['line1']} / {row['line2']}")
            continue
        if posted >= cfg["max_per_tick"]:
            break

        followers_before = ig_mod.fetch_followers_count(cfg, token)
        if followers_before is not None:
            db_mod.kv_set(db, "latest_followers_count", str(followers_before))
            db_mod.kv_set(db, "latest_followers_at", _utcnow_iso())

        was_retry = bool(row["retry_after"])
        last_err = None
        for attempt in range(1, 3):
            db_mod.set_status(db, row["id"], "processing", attempts=(row["attempts"] or 0) + attempt)
            try:
                fresh = db.execute("SELECT * FROM reels WHERE id=?", (row["id"],)).fetchone()
                media, used_bgm = post_reel(cfg, db, token, fresh)
                posted_ts = _utcnow_iso()
                db_mod.set_status(
                    db, row["id"], "done",
                    media_id=str(media), bgm_file=used_bgm, error="",
                    posted_at=posted_ts, followers_before=followers_before, retry_after=None,
                )
                _post_first_comment(cfg, db, token, fresh, str(media))
                logger.info("DONE: %s -> %s (bgm=%s)", label, media, used_bgm)
                export_analytics_json(cfg, db)
                state_push()
                if cfg.get("notify_on_post", True):
                    retry_tag = " (Auto-Retry Recovered 🔄)" if was_retry else ""
                    f_line = f"\nFollowers before: {followers_before:,}" if followers_before is not None else ""
                    tg_mod.notify(
                        cfg,
                        f"Posted ✅{retry_tag} {label}\n{row['line1']} / {row['line2']}{f_line}",
                        attach_btn=True,
                    )
                posted += 1
                last_err = None
                break
            except ig_mod.TokenError as e:
                db_mod.set_status(db, row["id"], "pending", error=str(e)[:200])
                last = db_mod.kv_get(db, "token_err_alert_at")
                if not last or _utcnow() - _parse_utc(last) > dt.timedelta(hours=6):
                    db_mod.kv_set(db, "token_err_alert_at", _utcnow_iso())
                    tg_mod.notify(
                        cfg,
                        f"🚨 INSTAGRAM TOKEN INVALID/EXPIRE: {str(e)[:250]}\n"
                        "Telegram me bhejo: /settoken NAYA_TOKEN",
                    )
                return
            except Exception as e:
                last_err = e
                logger.warning("koshish %d/2 fail: %s", attempt, str(e)[:150])
                if attempt < 2:
                    # #159: exponential backoff with jitter
                    backoff = 15 + random.uniform(0, 10) if attempt == 1 else 45 + random.uniform(0, 10)
                    time.sleep(min(backoff, 60))

        if last_err is not None:
            total = db.execute("SELECT attempts FROM reels WHERE id=?",
                               (row["id"],)).fetchone()["attempts"] or 0
            if total >= 8:
                db_mod.set_status(db, row["id"], "failed", error=str(last_err)[:300], retry_after=None)
                tg_mod.notify(cfg, f"❌ REEL FAIL (8 retries exhausted) {label}: {str(last_err)[:220]}")
            else:
                retry_at = (_utcnow() + dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
                db_mod.set_status(db, row["id"], "pending", error=str(last_err)[:300], retry_after=retry_at)
                tg_mod.notify(cfg, f"⏳ API Error on {label} — Auto-Retry Queue me daal diya (30 min baad dobara try hoga).")
        time.sleep(3)


def _reschedule_missed(cfg, db, row):
    """#134: place a missed reel into the next open future slot."""
    tz = ZoneInfo(cfg["timezone"])
    today = _utcnow().astimezone(tz).date()
    for d_off in range(1, 15):
        target_date = today + dt.timedelta(days=d_off)
        day = target_date.isoformat()
        use_slots = list(cfg["weekend_slots"]) if target_date.weekday() >= 5 else list(cfg["slots"])
        for slot in use_slots:
            if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day, slot)).fetchone():
                h, m = map(int, slot.split(":"))
                when = dt.datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=tz)
                db.execute(
                    "UPDATE reels SET day=?, slot=?, publish_at=?, status='pending', "
                    "error=NULL, retry_after=NULL, updated_at=? WHERE id=?",
                    (day, slot, _iso_with_tz(when), _utcnow_iso(), row["id"]),
                )
                db.commit()
                return True
    return False


# --------------------------------------------------------------------- comments (#7, #45, #93)
def _post_first_comment(cfg, db, token, row, media_id):
    msg = (row["first_comment"] or "").strip()
    if not msg or not media_id or media_id == "already-published":
        return
    try:
        res = ig_mod.ig_request("POST", cfg, token, f"{media_id}/comments",
                                json={"message": msg[:2000]})
        cid = res.get("id", "")
        db.execute("UPDATE reels SET first_comment_id=? WHERE id=?", (cid, row["id"]))
        db.commit()
        logger.info("First comment posted on #%s: %s", row["id"], msg[:60])
    except Exception as e:
        logger.warning("first comment skip #%s: %s", row["id"], str(e)[:120])


SPAM_BLOCKLIST = [
    "promo", "dm me", "whatsapp", "telegram", "link", "bit.ly", "earn money",
    "follow for follow", "buy now", "click here", "giveaway", "free followers",
]
VIP_SPONSOR_KEYWORDS = [
    "sponsor", "sponsorship", "collab", "collaboration", "brand deal",
    "paid promo", "partnership", "business inquiry", "agency", "campaign",
]


def auto_reply_comments(cfg, db, dry=False):
    """#7 contextual Gemini replies; #45 spam blocklist + dynamic cap; #93 auto-hide spam."""
    if dry or not cfg.get("auto_reply_comments", True):
        return 0
    cutoff = _utcnow_iso_minus_days(2)  # last 48h
    rows = db.execute(
        "SELECT id, media_id, line1, line2, first_comment_id FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' AND posted_at >= ? "
        "ORDER BY posted_at DESC LIMIT 8",
        (cutoff,),
    ).fetchall()
    if not rows:
        return 0
    if ig_mod.cb_paused():
        logger.info("Circuit breaker paused — skipping comment replies")
        return 0
    token = current_token(cfg, db)
    replied = 0
    cap = 6
    try:
        recent_views = db.execute(
            "SELECT COALESCE(MAX(views_live),0) FROM reels WHERE status='done'").fetchone()[0] or 0
        if recent_views >= 10000:
            cap = 12
    except Exception:
        pass
    for r in rows:
        if replied >= cap:
            break
        try:
            data = ig_mod.ig_request("GET", cfg, token, f"{r['media_id']}/comments",
                                     params={"fields": "id,text,username,from"})
            for c in data.get("data", []):
                if replied >= cap:
                    break
                cid = str(c.get("id", ""))
                uname = (c.get("username") or (c.get("from") or {}).get("username") or "").lower()
                ctext = (c.get("text") or "")
                own_fcid = str(r["first_comment_id"] or "")
                if not cid or (own_fcid and cid == own_fcid) or uname == (cfg.get("brand_handle", "@lensbysatendra").lstrip("@").lower()):
                    continue
                if db.execute("SELECT 1 FROM replied_comments WHERE comment_id=?", (cid,)).fetchone():
                    continue
                # #0703 Superfans CRM + VIP sponsor lead radar
                if uname:
                    db.execute(
                        "INSERT INTO superfans(username, comment_count, last_comment_at, last_reel_id) "
                        "VALUES(?, 1, ?, ?) ON CONFLICT(username) DO UPDATE SET "
                        "comment_count=comment_count+1, last_comment_at=excluded.last_comment_at, last_reel_id=excluded.last_reel_id",
                        (uname, _utcnow_iso(), r["id"]),
                    )
                    db.commit()
                is_vip = any(k in ctext.lower() for k in VIP_SPONSOR_KEYWORDS)
                if is_vip:
                    tg_mod.notify(
                        cfg,
                        f"💼 VIP SPONSOR/COLLAB LEAD on Reel #{r['id']} from @{uname or 'unknown'}:\n\"{ctext[:280]}\"",
                        attach_btn=True,
                    )

                # #45 spam blocklist + #93 auto-hide (skip hide for VIP sponsor inquiries)
                if not is_vip and any(k in ctext.lower() for k in SPAM_BLOCKLIST):
                    try:
                        ig_mod.ig_request("POST", cfg, token, f"{cid}", json={"hide": True})
                    except Exception:
                        pass
                    db.execute(
                        "INSERT OR IGNORE INTO replied_comments(comment_id, media_id, replied_at) "
                        "VALUES(?,?,?)",
                        (cid, r["media_id"], _utcnow_iso()),
                    )
                    db.commit()
                    logger.info("Auto-hidden spam comment %s on reel #%s", cid, r["id"])
                    continue
                sf_row = db.execute("SELECT comment_count FROM superfans WHERE username=?", (uname,)).fetchone() if uname else None
                sf_cnt = int(sf_row["comment_count"]) if sf_row else 1
                # #7 / #0701 / #0711 bilingual human-grade contextual reply
                reply_text = _gemini_contextual_reply(cfg, ctext, r, loyalty_count=sf_cnt)
                try:
                    ig_mod.ig_request("POST", cfg, token, f"{cid}/replies",
                                      json={"message": reply_text})
                except ig_mod.TokenError:
                    raise
                except Exception:
                    reply_text = "Sach baat kaha aapne 🙌"
                    ig_mod.ig_request("POST", cfg, token, f"{cid}/replies",
                                      json={"message": reply_text})
                db.execute(
                    "INSERT OR IGNORE INTO replied_comments(comment_id, media_id, replied_at) "
                    "VALUES(?,?,?)",
                    (cid, r["media_id"], _utcnow_iso()),
                )
                db.commit()
                replied += 1
                logger.info("Auto-replied to @%s on reel #%s", uname, r["id"])
                # #173 randomized 8-20s delay between replies
                time.sleep(random.uniform(8, 20))
        except ig_mod.TokenError:
            raise
        except Exception as e:
            logger.warning("comment reply skip #%s: %s", r["id"], str(e)[:100])
    return replied


def _gemini_contextual_reply(cfg, comment_text, row, loyalty_count=1):
    """#7/#0701/#0711: bilingual human-grade reply with superfan & composure handling."""
    stripped = (comment_text or "").strip()
    if stripped and len(stripped) <= 6 and not any(ch.isalnum() for ch in stripped):
        return "🙌🖤"
    try:
        from google import genai
        key = (cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")).strip()
        if not key:
            return "Always good seeing you here 🙌" if loyalty_count >= 3 else "Sach baat kaha aapne 🙌"
        client = genai.Client(api_key=key)
        loyalty_note = (
            f"Note: This commenter is a loyal repeat superfan ({loyalty_count} comments total) — be extra warm.\n"
            if loyalty_count >= 3 else ""
        )
        prompt = (
            f"Reel quote: \"{row['line1']} {row['line2']}\"\n"
            f"Commenter said: \"{comment_text}\"\n"
            f"{loyalty_note}"
            "Write a short, warm, natural Instagram reply (max 12 words) matching their language "
            "(Hindi/Hinglish or English). If they disagree or criticize, stay calm and dignified. "
            "Sound 100% human, not robotic. No hashtags, max 1 emoji."
        )
        for model in mr_mod.get_text_models(client):
            try:
                resp = client.models.generate_content(model=model, contents=prompt)
                text = (resp.text or "").strip().replace("\n", " ")
                if text:
                    return text[:200]
            except Exception:
                continue
        return "Always good seeing you here 🙌" if loyalty_count >= 3 else "Sach baat kaha aapne 🙌"
    except Exception:
        return "Always good seeing you here 🙌" if loyalty_count >= 3 else "Sach baat kaha aapne 🙌"


# --------------------------------------------------------------------- story share (#32 cue)
def _maybe_auto_story_share(cfg, db, token, row, live_views):
    if row["story_shared_at"] or live_views is None:
        return
    avg_row = db.execute("SELECT AVG(views_24h) a FROM reels WHERE views_24h IS NOT NULL AND views_24h > 0").fetchone()
    avg_v = float(avg_row["a"]) if avg_row and avg_row["a"] else 0.0
    # Dynamic Story-share threshold: trigger on >1.25x account median/avg once past 150 views so Stories stay active as account scales
    dyn_floor = max(150, int(avg_v * 1.25)) if avg_v > 0 else 150
    threshold = min(cfg["early_viral_views"], dyn_floor) if avg_v < cfg["early_viral_views"] else max(dyn_floor, cfg["early_viral_views"])
    if live_views < threshold:
        return
    story_caption = (
        f"🔥 Ye line abhi sabse zyada resonate kar rahi hai...\n"
        f"{row['line1']} {row['line2']}\nTap to watch full Reel 👆 {cfg.get('brand_handle', '@lensbysatendra')}"
    )
    shared_ok = False
    story_pid = f"lensstory_{row['id']}_{int(time.time())}"
    palette = mr_mod.MOOD_PALETTES.get(row["mood"] or "dark", mr_mod.MOOD_PALETTES["dark"])
    uploaded_img = False
    try:
        ig_id = cfg.get("ig_user_id") or "me"
        with tempfile.TemporaryDirectory() as td:
            png = os.path.join(td, "story.png")
            mr_mod.create_quote_image(row["line1"], row["line2"], png, tag_text="TRENDING NOW 🔥", palette=palette)
            img_url = ig_mod._cloudinary_upload(cfg, png, story_pid, resource_type="image")
            uploaded_img = True
            sc = ig_mod.ig_request("POST", cfg, token, f"{ig_id}/media",
                                   json={"media_type": "STORIES", "image_url": img_url})["id"]
            _wait_finished(cfg, token, sc)
            ig_mod.ig_request("POST", cfg, token, f"{ig_id}/media_publish",
                              json={"creation_id": sc})
            shared_ok = True
    except Exception as e:
        logger.warning("Auto-Story API fallback #%s: %s", row["id"], str(e)[:120])
    finally:
        if uploaded_img:
            ig_mod._cloudinary_delete(cfg, story_pid, resource_type="image")
    db.execute("UPDATE reels SET story_shared_at=? WHERE id=?", (_utcnow_iso(), row["id"]))
    db.commit()
    link = row["permalink"] or ""
    status_line = ("✅ Automatically Instagram Story par share kar diya!" if shared_ok
                   else "⚡ Story API available nahi thi — neeche ready Story caption hai:")
    tg_mod.notify(
        cfg,
        f"🔥 Early Viral Signal on Reel #{row['id']} ({live_views:,} views in <6h)!\n"
        f"{status_line}\n\nReady Story Caption:\n{story_caption}\n{link}",
        attach_btn=True,
    )


# --------------------------------------------------------------------- analytics (#71, #72, #0430)
def _compute_reel_follows_and_fpv(db, row, m, f_gain):
    """Compute direct or reach-weighted reel follower attribution + FPV per 1k views (#0430)."""
    views = m.get("views")
    if views is None:
        views = row["views_30d"] or row["views_7d"] or row["views_24h"] or row["views_live"]

    if m.get("follows") is not None:
        rf = int(m["follows"])
    elif f_gain is not None and f_gain > 0:
        # Attribute net account gain proportionally by views within same UTC day if multiple reels ran
        day = row["day"] or ""
        peers = db.execute(
            "SELECT id, COALESCE(views_30d, views_7d, views_24h, views_live, 0) v "
            "FROM reels WHERE status='done' AND day=?",
            (day,),
        ).fetchall() if day else []
        cur_v = int(views or 0)
        tot_v = sum(max(1, int(p["v"] or 0)) for p in peers) if len(peers) > 1 else max(1, cur_v)
        if len(peers) > 1 and tot_v > 0 and cur_v > 0:
            rf = int(round(f_gain * (cur_v / tot_v)))
        else:
            rf = int(f_gain)
    elif f_gain is not None:
        rf = 0
    else:
        rf = row["reel_follows"]

    fpv = None
    if rf is not None and views and int(views) > 0:
        fpv = round((int(rf) / int(views)) * 1000.0, 2)
    return rf, fpv


def _save_mode_metrics(db, row, mode, m, f_after, f_gain, now_iso):
    suf = mode if mode in ("live", "24h", "7d", "30d") else "live"
    eff = lambda k: m[k] if m[k] is not None else row[f"{k}_{suf}"]
    dur_ms = max(4000, int(mr_mod.calc_duration(row["line1"], row["line2"], row["reel_format"] or "standard") * 1000))
    awt = m.get("avg_watch_time_ms") or row["avg_watch_time_ms"]
    comp_pct = round((float(awt) / dur_ms) * 100.0, 2) if awt else row["completion_pct"]
    ns = ig_mod.calc_north_star_breakdown(
        eff("views"), eff("likes"), eff("comments"), eff("shares"), eff("saved"),
        f_gain, reach=eff("reach"), completion_pct=comp_pct,
    )
    vscore = ig_mod.calc_viral_rate_score(
        eff("views"), eff("likes"), eff("comments"), eff("shares"), eff("saved"),
        f_gain, reach=eff("reach"), completion_pct=comp_pct,
    )
    reel_follows, fpv = _compute_reel_follows_and_fpv(db, row, m, f_gain)
    wc = row["word_count"]
    cc = row["char_count"]
    rg = row["reading_grade"]
    if wc is None:
        wc, cc, rg = compute_quote_text_stats(row["line1"], row["line2"])

    # Record granular trajectory snapshot (#0604)
    db.execute(
        "INSERT INTO reel_snapshots(reel_id, window_name, captured_at, views, reach, likes, "
        "comments, shares, saved, follows, avg_watch_time_ms, share_rate, save_rate, completion_pct) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"], mode, now_iso, m.get("views"), m.get("reach"), m.get("likes"),
         m.get("comments"), m.get("shares"), m.get("saved"), reel_follows, awt,
         ns["share_rate"], ns["save_rate"], comp_pct),
    )

    if mode in ("1h", "3h"):
        col_mark = "tracked_1h_at" if mode == "1h" else "tracked_3h_at"
        db.execute(
            f"UPDATE reels SET views_live=COALESCE(?, views_live), likes_live=COALESCE(?, likes_live), "
            "comments_live=COALESCE(?, comments_live), shares_live=COALESCE(?, shares_live), "
            "saved_live=COALESCE(?, saved_live), reach_live=COALESCE(?, reach_live), "
            "avg_watch_time_ms=COALESCE(?, avg_watch_time_ms), "
            f"share_rate=?, save_rate=?, completion_pct=COALESCE(?, completion_pct), "
            f"{col_mark}=?, live_tracked_at=?, updated_at=? WHERE id=?",
            (m["views"], m["likes"], m["comments"], m["shares"], m["saved"], m["reach"],
             m.get("avg_watch_time_ms"), ns["share_rate"], ns["save_rate"], comp_pct,
             now_iso, now_iso, now_iso, row["id"]),
        )
    elif mode == "live":
        db.execute(
            "UPDATE reels SET views_live=COALESCE(?, views_live), likes_live=COALESCE(?, likes_live), "
            "comments_live=COALESCE(?, comments_live), shares_live=COALESCE(?, shares_live), "
            "saved_live=COALESCE(?, saved_live), reach_live=COALESCE(?, reach_live), "
            "avg_watch_time_ms=COALESCE(?, avg_watch_time_ms), "
            "share_rate=?, save_rate=?, completion_pct=COALESCE(?, completion_pct), "
            "follows_live=COALESCE(?, follows_live), "
            "reel_follows=COALESCE(?, reel_follows), fpv=COALESCE(?, fpv), "
            "word_count=COALESCE(word_count, ?), char_count=COALESCE(char_count, ?), reading_grade=COALESCE(reading_grade, ?), "
            "followers_live=?, followers_gain_live=?, live_tracked_at=?, updated_at=? WHERE id=?",
            (m["views"], m["likes"], m["comments"], m["shares"], m["saved"], m["reach"],
             m.get("avg_watch_time_ms"), ns["share_rate"], ns["save_rate"], comp_pct,
             m.get("follows"), reel_follows, fpv,
             wc, cc, rg, f_after, f_gain, now_iso, now_iso, row["id"]),
        )
    else:
        traj = brain.classify_trajectory(
            row["views_live"],
            m["views"] if suf == "24h" else row["views_24h"],
            m["views"] if suf == "7d" else row["views_7d"],
            median_24h=300,
        )
        db.execute(
            f"UPDATE reels SET views_{suf}=COALESCE(?, views_{suf}), likes_{suf}=COALESCE(?, likes_{suf}), "
            f"comments_{suf}=COALESCE(?, comments_{suf}), shares_{suf}=COALESCE(?, shares_{suf}), "
            f"saved_{suf}=COALESCE(?, saved_{suf}), reach_{suf}=COALESCE(?, reach_{suf}), "
            f"avg_watch_time_ms=COALESCE(?, avg_watch_time_ms), "
            f"share_rate=?, save_rate=?, completion_pct=COALESCE(?, completion_pct), trajectory_label=?, "
            f"follows_{suf}=COALESCE(?, follows_{suf}), "
            "reel_follows=COALESCE(?, reel_follows), fpv=COALESCE(?, fpv), "
            "word_count=COALESCE(word_count, ?), char_count=COALESCE(char_count, ?), reading_grade=COALESCE(reading_grade, ?), "
            f"followers_{suf}=?, followers_gain_{suf}=?, viral_score_{suf}=?, tracked_{suf}_at=COALESCE(tracked_{suf}_at, ?), "
            "permalink=COALESCE(?, permalink), updated_at=? WHERE id=?",
            (
                m["views"], m["likes"], m["comments"], m["shares"], m["saved"], m["reach"],
                m.get("avg_watch_time_ms"), ns["share_rate"], ns["save_rate"], comp_pct, traj,
                m.get("follows"), reel_follows, fpv,
                wc, cc, rg,
                f_after, f_gain, vscore, now_iso, m["permalink"], now_iso, row["id"],
            ),
        )
        if mode in ("24h", "7d"):
            reward = min(1.0, ns["north_star_score"] / 100.0)
            brain.update_bandit_arm(
                db, row["slot"], row["mood"],
                row["template_dna"] if "template_dna" in row.keys() and row["template_dna"] else "obsidian_minimal",
                reward,
            )
    db.commit()
    return vscore


def track_analytics(cfg, db, dry=False):
    """Live / 24h / 7d / #77 30d metrics + #71 avg_watch_time + #72 reach ratio."""
    if dry:
        return 0
    now = _utcnow()
    token = current_token(cfg, db)
    current_followers = ig_mod.fetch_followers_count(cfg, token)
    if current_followers is not None:
        db_mod.kv_set(db, "latest_followers_count", str(current_followers))
        db_mod.kv_set(db, "latest_followers_at", _utcnow_iso())

    rows = db.execute(
        "SELECT * FROM reels WHERE status='done' AND media_id IS NOT NULL "
        "AND media_id != '' AND media_id != 'already-published' "
        "AND (tracked_7d_at IS NULL OR tracked_30d_at IS NULL "
        "OR (views_24h IS NULL AND tracked_24h_at IS NOT NULL) "
        "OR (views_7d IS NULL AND tracked_7d_at IS NOT NULL) "
        "OR (views_30d IS NULL AND tracked_30d_at IS NOT NULL)) "
        "ORDER BY publish_at DESC"
    ).fetchall()

    jobs = []
    for row in rows:
        ref_ts = row["posted_at"] or row["publish_at"]
        if not ref_ts:
            continue
        age_hours = (now - _parse_utc(ref_ts)).total_seconds() / 3600.0
        if row["tracked_24h_at"] is None and age_hours >= 24.0:
            jobs.append((row, "24h", age_hours))
        elif row["tracked_7d_at"] is None and age_hours >= 168.0:
            jobs.append((row, "7d", age_hours))
        elif row["tracked_30d_at"] is None and age_hours >= 720.0:  # #77 30-day snapshot
            jobs.append((row, "30d", age_hours))
        elif row["tracked_3h_at"] is None and age_hours >= 3.0 and row["tracked_24h_at"] is None:
            jobs.append((row, "3h", age_hours))
        elif row["tracked_1h_at"] is None and age_hours >= 1.0 and row["tracked_24h_at"] is None:
            jobs.append((row, "1h", age_hours))
        elif row["tracked_24h_at"] is None and age_hours >= 0.2:
            jobs.append((row, "live", age_hours))
        elif (
            (row["tracked_24h_at"] is not None and row["views_24h"] is None and age_hours <= 168.0)
            or (row["tracked_7d_at"] is not None and row["views_7d"] is None and age_hours <= 336.0)
        ):
            last_upd = row["updated_at"]
            if not last_upd or (now - _parse_utc(last_upd)).total_seconds() >= 7200:
                mode = "7d" if (row["tracked_7d_at"] is not None and row["views_7d"] is None) else "24h"
                jobs.append((row, mode, age_hours))

    _mode_prio = {"24h": 0, "7d": 1, "30d": 2, "3h": 3, "1h": 4, "live": 5}
    jobs.sort(key=lambda t: (
        _mode_prio.get(t[1], 9),
        0 if t[0]["views_live"] is None else 1,
        t[0]["live_tracked_at"] or "",
    ))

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
            m = ig_mod.fetch_media_metrics(cfg, token, row["media_id"])
        except ig_mod.TokenError:
            raise
        except Exception as e:
            logger.warning("analytics skip #%s %s: %s", row["id"], mode, str(e)[:120])
            continue

        if m["views"] is not None or m["reach"] is not None:
            any_views_ok = True
        elif m.get("insights_error") and not last_ins_err:
            last_ins_err = m["insights_error"]

        f_before = row["followers_before"]
        f_after = next_followers_map.get(row["id"])
        f_gain = (f_after - int(f_before)) if (f_after is not None and f_before is not None) else None
        vscore = _save_mode_metrics(db, row, mode, m, f_after, f_gain, _utcnow_iso())
        if mode in ("live", "1h", "3h") and 1.0 <= age_hours <= 6.0 and m["views"] is not None:
            _maybe_auto_story_share(cfg, db, token, row, m["views"])
        if mode in ("3h", "24h") and m["views"] is not None:
            is_out, z_sc = brain.detect_viral_outlier(db, m["views"])
            if is_out:
                tg_mod.notify(
                    cfg,
                    f"🔥 VIRAL OUTLIER (z={z_sc}) on Reel #{row['id']} ({m['views']:,} views):\n"
                    f"\"{row['line1']} {row['line2']}\"\n{row['permalink'] or ''}",
                    attach_btn=True,
                )
        updated += 1
        logger.info("ANALYTICS [%s] #%s: views=%s likes=%s f_gain=%s viral=%s",
                    mode, row["id"], m["views"], m["likes"], f_gain, vscore)
        if mode in ("24h", "7d") and m["views"] is not None and row["topic"]:
            _sheet_webhook_update(cfg, row["topic"], "Used", m["views"])

    if updated > 0:
        _refresh_topic_stats_scores(db)

    if any_views_ok:
        db_mod.kv_set(db, "last_insights_error", "")
    elif last_ins_err:
        db_mod.kv_set(db, "last_insights_error", last_ins_err)
        today = now.date().isoformat()
        if db_mod.kv_get(db, "insights_alert_day") != today:
            db_mod.kv_set(db, "insights_alert_day", today)
            tg_mod.notify(
                cfg,
                "⚠️ Instagram Views/Insights fetch fail ho raha hai (Likes/Comments/Followers aa rahe hain).\n"
                f"API Error: {last_ins_err[:260]}\n"
                "Check karo ki IG token me 'instagram_business_manage_insights' permission enabled hai.",
                attach_btn=True,
            )
    return updated


# --------------------------------------------------------------------- weekly digest + alerts (#80, #99, #150)
def weekly_digest(cfg, db, dry=False):
    """#80: Sunday Weekly Growth Digest comparing WoW views, shares, saves, best slot, worst topic."""
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    if local.weekday() != 6 or local.hour < 21:
        return
    week_key = local.strftime("%Y-W%W")
    if db_mod.kv_get(db, "digest_week") == week_key:
        return
    now = _utcnow()
    week_ago = now - dt.timedelta(days=7)
    prev_week_ago = now - dt.timedelta(days=14)

    def agg(after, before):
        row = db.execute(
            "SELECT COALESCE(SUM(views_7d),0) v, COALESCE(SUM(shares_7d),0) s, "
            "COALESCE(SUM(saved_7d),0) sv, COALESCE(SUM(followers_gain_7d),0) fg, COUNT(*) n "
            "FROM reels WHERE status='done' AND tracked_7d_at >= ? AND tracked_7d_at < ?",
            (after.isoformat(), before.isoformat()),
        ).fetchone()
        return row

    cur = agg(week_ago, now)
    prev = agg(prev_week_ago, week_ago)

    best_slot = db.execute(
        "SELECT slot, AVG(COALESCE(viral_score_7d,0)) a FROM reels WHERE status='done' "
        "AND tracked_7d_at >= ? GROUP BY slot ORDER BY a DESC LIMIT 1",
        (week_ago.isoformat(),),
    ).fetchone()
    worst_topic = db.execute(
        "SELECT topic, AVG(COALESCE(viral_score_7d,0)) a FROM reels WHERE status='done' "
        "AND tracked_7d_at >= ? AND topic IS NOT NULL AND topic != '' GROUP BY topic ORDER BY a ASC LIMIT 1",
        (week_ago.isoformat(),),
    ).fetchone()

    def pct(new, old):
        return (new - old) / old * 100.0 if old else 0.0

    lines = [
        f"📊 Weekly Growth Digest ({week_key})",
        f"This week: views={cur['v']:,} shares={cur['s']:,} saves={cur['sv']:,} follow={cur['fg']:,} reels={cur['n']}",
        f"WoW views: {pct(cur['v'], prev['v']):+.1f}% | shares: {pct(cur['s'], prev['s']):+.1f}% | saves: {pct(cur['sv'], prev['sv']):+.1f}%",
    ]
    if best_slot:
        lines.append(f"Best slot: {best_slot['slot']} (avg viral {best_slot['a']:.0f})")
    if worst_topic:
        lines.append(f"Worst topic: {worst_topic['topic'] or '—'} (avg viral {worst_topic['a']:.0f})")
    tg_mod.notify(cfg, "\n".join(lines), attach_btn=True)
    db_mod.kv_set(db, "digest_week", week_key)


def reach_drop_alert(cfg, db, dry=False):
    """#99: rolling 7-day median views vs 30-day baseline; Yellow/Red alert on >60% drop."""
    if dry:
        return
    now = _utcnow()
    today = now.date().isoformat()
    if db_mod.kv_get(db, "reach_drop_day") == today:
        return
    pct_threshold = cfg["reach_drop_alert_pct"]
    days = cfg["reach_drop_window_days"]
    rows = db.execute(
        "SELECT views_7d, tracked_7d_at FROM reels WHERE status='done' AND views_7d IS NOT NULL "
        "AND tracked_7d_at >= ? ORDER BY tracked_7d_at ASC",
        (_utcnow_iso_minus_days(days * 4),),
    ).fetchall()
    if len(rows) < 5:
        db_mod.kv_set(db, "reach_drop_day", today)
        return
    recent_cutoff = _utcnow_iso_minus_days(days)
    recent_views = sorted([r["views_7d"] for r in rows if (r["tracked_7d_at"] or "") >= recent_cutoff])
    base_views = sorted([r["views_7d"] for r in rows if (r["tracked_7d_at"] or "") < recent_cutoff])
    if not recent_views or not base_views:
        db_mod.kv_set(db, "reach_drop_day", today)
        return
    median_7d = recent_views[len(recent_views) // 2]
    base_median = base_views[len(base_views) // 2]
    if base_median <= 0:
        db_mod.kv_set(db, "reach_drop_day", today)
        return
    drop_pct = (base_median - median_7d) / base_median * 100.0
    if drop_pct >= pct_threshold:
        level = "🔴 RED" if drop_pct >= 75 else "🟡 YELLOW"
        db_mod.kv_set(db, "reach_drop_day", today)
        tg_mod.notify(
            cfg,
            f"{level} Reach-Drop Alert: 7d median views {median_7d:,} vs 30d baseline {base_median:,} "
            f"({drop_pct:.0f}% drop). Consider format/mood pivot.",
        )


def engagement_decay_alert(cfg, db, dry=False):
    """#150: alert when engagement rate drops >35% for 2 consecutive weeks."""
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    if local.weekday() != 6 or local.hour < 21:
        return
    today = local.strftime("%Y-W%W")
    if db_mod.kv_get(db, "engagement_decay_week") == today:
        return
    now = _utcnow()

    def er(after, before):
        row = db.execute(
            "SELECT COALESCE(SUM(likes_7d),0)+COALESCE(SUM(comments_7d),0)+COALESCE(SUM(shares_7d),0) e, "
            "COALESCE(SUM(reach_7d),0) r FROM reels WHERE status='done' "
            "AND tracked_7d_at >= ? AND tracked_7d_at < ?",
            (after.isoformat(), before.isoformat()),
        ).fetchone()
        e, r = row["e"], row["r"]
        return (e / r * 100.0) if r else 0.0

    cur = er(now - dt.timedelta(days=7), now)
    prev = er(now - dt.timedelta(days=14), now - dt.timedelta(days=7))
    db_mod.kv_set(db, "engagement_decay_week", today)
    if prev > 0 and cur < prev * (1 - cfg["engagement_decay_pct"] / 100.0):
        db_mod.kv_set(db, "engagement_decay_alerted", "1")
        tg_mod.notify(
            cfg,
            f"📉 Engagement-Rate Decay Alert: {prev:.1f}% -> {cur:.1f}% "
            f"(>{cfg['engagement_decay_pct']}% drop). Strategy pivot suggested.",
        )


# --------------------------------------------------------------------- health / summary / prune / export / backup
def check_posting_health(cfg, db, dry=False):
    if dry or db_mod.kv_get(db, "paused", "0") == "1":
        return
    r = db.execute("SELECT MAX(posted_at) lp FROM reels WHERE status='done'").fetchone()
    if not r or not r["lp"]:
        return
    gap_h = (_utcnow() - _parse_utc(r["lp"])).total_seconds() / 3600.0
    if gap_h >= 12.0:
        last_alert = db_mod.kv_get(db, "health_alert_at")
        if not last_alert or (_utcnow() - _parse_utc(last_alert)).total_seconds() >= 6 * 3600:
            db_mod.kv_set(db, "health_alert_at", _utcnow_iso())
            tg_mod.notify(
                cfg,
                f"🚨 RED ALERT (Health Check): Pichle {gap_h:.1f} ghante se koi reel post nahi hui!\n"
                "GitHub Actions log ya /status check karo.",
                attach_btn=True,
            )


def daily_summary(cfg, db):
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    today = local.date().isoformat()
    if local.hour < 23 or db_mod.kv_get(db, "summary_day") == today:
        return
    c = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) n FROM reels WHERE day=? GROUP BY status", (today,))}
    tomorrow = (local.date() + dt.timedelta(days=1)).isoformat()
    nxt = db.execute("SELECT COUNT(*) n FROM reels WHERE day=? AND status='pending'",
                     (tomorrow,)).fetchone()["n"]
    cutoff_24h = _utcnow_iso_minus_days(1)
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
    tg_mod.notify(
        cfg,
        f"Aaj ka summary ({_fmt_ddmmyyyy(today)}):\n"
        f"Post hui: {c.get('done', 0)} | Fail: {c.get('failed', 0)} | Miss: {c.get('missed', 0)}\n"
        f"Kal ke liye schedule: {nxt} reels{analytics_line}",
        attach_btn=True,
    )
    db_mod.kv_set(db, "summary_day", today)


def export_analytics_json(cfg, db, out_path=None):
    out_path = out_path or ANALYTICS_JSON_PATH
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    rows = db.execute("SELECT * FROM reels ORDER BY day DESC, slot ASC, id ASC").fetchall()

    latest_f_raw = db_mod.kv_get(db, "latest_followers_count")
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
    template_agg = {}
    last_post_at = None
    cutoff_30d_iso = _utcnow_iso_minus_days(30)
    followers_30d_start = None
    for r in rows:
        day = r["day"] or ""
        day_counters[day] = day_counters.get(day, 0) + 1
        rnum = day_counters[day]
        if r["posted_at"] and (not last_post_at or r["posted_at"] > last_post_at):
            last_post_at = r["posted_at"]
        if r["status"] == "done" and r["followers_before"] is not None:
            pts = r["posted_at"] or r["publish_at"] or ""
            if pts >= cutoff_30d_iso:
                if followers_30d_start is None or int(r["followers_before"]) < followers_30d_start:
                    followers_30d_start = int(r["followers_before"])
        # #169 badges: source_reel_id=REMIX, evergreen_reposted_at=60D, else ORIG
        badge = "ORIG"
        if r["source_reel_id"]:
            badge = "REMIX"
        elif r["evergreen_reposted_at"]:
            badge = "60D"
        wc = r["word_count"]
        cc = r["char_count"]
        rg = r["reading_grade"]
        if wc is None:
            wc, cc, rg = compute_quote_text_stats(r["line1"], r["line2"])
        net_delta = clean_f_gain.get(r["id"], r["followers_gain_7d"] if r["tracked_7d_at"] else (r["followers_gain_24h"] if r["tracked_24h_at"] else r["followers_gain_live"]))
        rf = r["reel_follows"]
        if rf is None and net_delta is not None:
            rf = max(0, int(net_delta))
        best_v = r["views_7d"] if r["views_7d"] is not None else (r["views_24h"] if r["views_24h"] is not None else r["views_live"])
        fpv = r["fpv"]
        if fpv is None and rf is not None and best_v and int(best_v) > 0:
            fpv = round((int(rf) / int(best_v)) * 1000.0, 2)
        fmt = r["reel_format"] or "standard"
        ta = template_agg.setdefault(fmt, {"format": fmt, "total": 0, "done": 0, "views_sum": 0, "views_n": 0, "vs_sum": 0, "vs_n": 0, "fpv_sum": 0.0, "fpv_n": 0})
        ta["total"] += 1
        if r["status"] == "done":
            ta["done"] += 1
            if best_v is not None:
                ta["views_sum"] += int(best_v)
                ta["views_n"] += 1
            best_vs = r["viral_score_7d"] if r["viral_score_7d"] is not None else r["viral_score_24h"]
            if best_vs is not None:
                ta["vs_sum"] += int(best_vs)
                ta["vs_n"] += 1
            if fpv is not None:
                ta["fpv_sum"] += float(fpv)
                ta["fpv_n"] += 1

        reels_out.append({
            "id": r["id"], "day": day, "date_display": _fmt_ddmmyyyy(day),
            "slot": r["slot"] or "", "reel_num": rnum, "reel_label": f"#{rnum:02d}",
            "line1": r["line1"] or "", "line2": r["line2"] or "", "topic": r["topic"] or "",
            "mood": r["mood"] or "", "bgm_file": r["bgm_file"] or "",
            "reel_format": fmt, "template_dna": r["template_dna"] if "template_dna" in r.keys() else "obsidian_minimal",
            "badge": badge,
            "word_count": wc, "char_count": cc, "reading_grade": rg,
            "share_rate": r["share_rate"] if "share_rate" in r.keys() else None,
            "save_rate": r["save_rate"] if "save_rate" in r.keys() else None,
            "completion_pct": r["completion_pct"] if "completion_pct" in r.keys() else None,
            "trajectory_label": r["trajectory_label"] if "trajectory_label" in r.keys() else None,
            "reel_follows": rf, "account_net_delta": net_delta, "fpv": fpv,
            "status": r["status"] or "pending", "media_id": r["media_id"],
            "permalink": r["permalink"], "publish_at": r["publish_at"], "posted_at": r["posted_at"],
            "error": r["error"] or "",  # #170 error field for Mini App error viewer
            "followers_before": r["followers_before"],
            "metrics_live": {
                "views": r["views_live"], "likes": r["likes_live"], "comments": r["comments_live"],
                "shares": r["shares_live"], "saved": r["saved_live"], "reach": r["reach_live"],
                "avg_watch_time_ms": r["avg_watch_time_ms"],  # #71
                "follows": r["follows_live"], "reel_follows": rf, "fpv": fpv,
                "followers_after": clean_f_after.get(r["id"], r["followers_live"]),
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_live"]),
                "account_net_delta": clean_f_gain.get(r["id"], r["followers_gain_live"]),
                "tracked_at": r["live_tracked_at"],
            },
            "metrics_24h": {
                "views": r["views_24h"] if r["tracked_24h_at"] else r["views_live"],
                "likes": r["likes_24h"] if r["tracked_24h_at"] else r["likes_live"],
                "comments": r["comments_24h"] if r["tracked_24h_at"] else r["comments_live"],
                "shares": r["shares_24h"] if r["tracked_24h_at"] else r["shares_live"],
                "saved": r["saved_24h"] if r["tracked_24h_at"] else r["saved_live"],
                "reach": r["reach_24h"] if r["tracked_24h_at"] else r["reach_live"],
                "follows": r["follows_24h"] if r["tracked_24h_at"] else r["follows_live"],
                "reel_follows": rf, "fpv": fpv,
                "followers_after": clean_f_after.get(r["id"], r["followers_24h"] if r["tracked_24h_at"] else r["followers_live"]),
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_24h"] if r["tracked_24h_at"] else r["followers_gain_live"]),
                "account_net_delta": clean_f_gain.get(r["id"], r["followers_gain_24h"] if r["tracked_24h_at"] else r["followers_gain_live"]),
                "viral_score": r["viral_score_24h"],
                "is_live_preview": not bool(r["tracked_24h_at"]) and bool(r["live_tracked_at"]),
                "tracked_at": r["tracked_24h_at"] or r["live_tracked_at"],
            },
            "metrics_7d": {
                "views": r["views_7d"], "likes": r["likes_7d"], "comments": r["comments_7d"],
                "shares": r["shares_7d"], "saved": r["saved_7d"], "reach": r["reach_7d"],
                "follows": r["follows_7d"], "reel_follows": rf, "fpv": fpv,
                "followers_after": clean_f_after.get(r["id"], r["followers_7d"]) if r["tracked_7d_at"] else None,
                "follower_increase": clean_f_gain.get(r["id"], r["followers_gain_7d"]) if r["tracked_7d_at"] else None,
                "account_net_delta": clean_f_gain.get(r["id"], r["followers_gain_7d"]) if r["tracked_7d_at"] else None,
                "viral_score": r["viral_score_7d"], "tracked_at": r["tracked_7d_at"],
            },
            "metrics_30d": {  # #77
                "views": r["views_30d"], "likes": r["likes_30d"], "comments": r["comments_30d"],
                "shares": r["shares_30d"], "saved": r["saved_30d"], "reach": r["reach_30d"],
                "follows": r["follows_30d"], "reel_follows": rf, "fpv": fpv,
                "viral_score": r["viral_score_30d"], "tracked_at": r["tracked_30d_at"],
            },
        })
        backup_quotes.append({
            "id": r["id"], "day": day, "topic": r["topic"],
            "line1": r["line1"], "line2": r["line2"], "caption": r["caption"],
            "status": r["status"], "views_24h": r["views_24h"], "views_7d": r["views_7d"],
        })

    template_stats = []
    for fmt, ta in template_agg.items():
        template_stats.append({
            "format": fmt,
            "total": ta["total"],
            "done": ta["done"],
            "total_views": ta["views_sum"],
            "avg_views": round(ta["views_sum"] / ta["views_n"], 1) if ta["views_n"] else 0,
            "avg_viral_score": round(ta["vs_sum"] / ta["vs_n"], 1) if ta["vs_n"] else 0,
            "avg_fpv": round(ta["fpv_sum"] / ta["fpv_n"], 2) if ta["fpv_n"] else 0.0,
        })
    template_stats.sort(key=lambda x: x["avg_views"], reverse=True)

    topic_stats_rows = db.execute(
        "SELECT topic, uses_total, uses_14d, avg_viral_score, last_used_at FROM topic_stats ORDER BY avg_viral_score DESC, uses_total DESC LIMIT 25"
    ).fetchall()
    topic_stats = [dict(tr) for tr in topic_stats_rows]

    latest_f = db_mod.kv_get(db, "latest_followers_count")
    cur_followers_val = int(latest_f) if latest_f and latest_f.isdigit() else None
    milestones = [10000, 100000, 1000000]
    next_ms = next((m for m in milestones if cur_followers_val is None or cur_followers_val < m), 1000000)
    vel_30d = None
    eta_days = None
    if cur_followers_val is not None and followers_30d_start is not None:
        gained_30 = cur_followers_val - followers_30d_start
        if gained_30 > 0:
            vel_30d = round(gained_30 / 30.0, 2)
            remaining = max(0, next_ms - cur_followers_val)
            eta_days = int(round(remaining / vel_30d)) if vel_30d > 0 else None

    autopsy_raw = db_mod.kv_get(db, "weekly_autopsy_json")
    autopsy_obj = None
    if autopsy_raw:
        try:
            autopsy_obj = json.loads(autopsy_raw)
        except Exception:
            pass
    superfans_list = [
        dict(sf) for sf in db.execute(
            "SELECT username, comment_count, last_comment_at, last_reel_id FROM superfans ORDER BY comment_count DESC LIMIT 10"
        ).fetchall()
    ]
    upcoming_queue = [
        {
            "id": pr["id"], "day": pr["day"], "date_display": _fmt_ddmmyyyy(pr["day"]),
            "slot": pr["slot"], "line1": pr["line1"], "line2": pr["line2"],
            "topic": pr["topic"], "mood": pr["mood"], "reel_format": pr["reel_format"],
            "template_dna": pr["template_dna"] if "template_dna" in pr.keys() else "obsidian_minimal",
        }
        for pr in db.execute(
            "SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 28"
        ).fetchall()
    ]

    plat_rows = db.execute(
        "SELECT platform, COUNT(*) posts, COALESCE(SUM(views),0) v FROM platform_posts WHERE status='done' GROUP BY platform"
    ).fetchall()
    by_platform = {pr["platform"]: {"posts": pr["posts"], "views": pr["v"]} for pr in plat_rows}
    ig_total_views = sum((r["views_7d"] or r["views_24h"] or r["views_live"] or 0) for r in db.execute("SELECT views_live, views_24h, views_7d FROM reels WHERE status='done'").fetchall())
    total_cross_views = ig_total_views + sum(p["views"] for p in by_platform.values())

    days_left = _token_days_left(db)
    ins_err = (db_mod.kv_get(db, "last_insights_error", "") or "").strip() or None
    payload = {
        "version": VERSION, "account": cfg.get("brand_handle", "@lensbysatendra"),
        "bot_username": (cfg.get("telegram_bot_username") or "").lstrip("@"),
        "timezone": cfg.get("timezone", "Asia/Kolkata"),
        "generated_at": _utcnow_iso(), "last_post_at": last_post_at,
        "paused": db_mod.kv_get(db, "paused", "0") == "1",
        "current_followers": cur_followers_val,
        "token_days_left": days_left,
        "token_expiry_warning": (days_left is not None and days_left <= 10),
        "insights_error": ins_err,
        "template_stats": template_stats,
        "topic_stats": topic_stats,
        "goal_tracker": {
            "current_followers": cur_followers_val,
            "milestones": milestones,
            "next_milestone": next_ms,
            "daily_velocity_30d": vel_30d,
            "eta_days": eta_days,
        },
        "ai_brain_summary": {
            "top_arms": brain.top_bandit_arms(db, limit=8),
            "power_words": brain.mine_power_words(db, limit=12),
            "autopsy": autopsy_obj,
            "superfans": superfans_list,
        },
        "omnichannel_summary": {
            "ig_views": ig_total_views,
            "platforms": by_platform,
            "total_cross_platform_views": total_cross_views,
        },
        "upcoming_queue": upcoming_queue,
        "reels": reels_out,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.makedirs(os.path.dirname(QUOTES_BACKUP_PATH) or ".", exist_ok=True)
    with open(QUOTES_BACKUP_PATH, "w", encoding="utf-8") as bf:
        json.dump(backup_quotes, bf, ensure_ascii=False, indent=2)
    logger.info("Analytics JSON + quotes_backup.json export hue (%d reels)", len(reels_out))
    return out_path


def weekly_telegram_backup(cfg, db, dry=False):
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    week_key = local.strftime("%Y-W%W")
    if local.weekday() != 6 or local.hour < 21 or db_mod.kv_get(db, "backup_week") == week_key:
        return
    export_analytics_json(cfg, db)
    tg_mod.send_document(cfg, DB_PATH, f"☁️ Weekly DB Backup ({week_key})")
    tg_mod.send_document(cfg, ANALYTICS_JSON_PATH, f"📊 Weekly Analytics JSON ({week_key})")
    tg_mod.send_document(cfg, QUOTES_BACKUP_PATH, f"📝 Weekly Quotes Backup ({week_key})")
    db_mod.kv_set(db, "backup_week", week_key)


# --------------------------------------------------------------------- sunday best-of (#149)
def sunday_best_of(cfg, db, dry=False):
    if dry:
        return
    tz = ZoneInfo(cfg["timezone"])
    local = _utcnow().astimezone(tz)
    if local.weekday() != 6 or local.hour < 20:
        return
    week_key = local.strftime("%Y-W%W")
    if db_mod.kv_get(db, "bestof_week") == week_key:
        return
    cutoff = _utcnow_iso_minus_days(7)
    top = db.execute(
        "SELECT id, line1, line2, topic, COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND posted_at >= ? ORDER BY vs DESC LIMIT 3",
        (cutoff,),
    ).fetchall()
    if not top:
        return
    captions = "\n".join(f"• {r['line1']} / {r['line2']}" for r in top)
    tg_mod.notify(
        cfg,
        f"🏆 Sunday Best-of ({week_key}): Top weekly winners\n{captions}\n"
        "Pin these 3 reels on your profile (#183 reminder).",
    )
    db_mod.kv_set(db, "bestof_week", week_key)


# --------------------------------------------------------------------- evergreen reposts (#23, #176)
def queue_evergreen_reposts(cfg, db, dry=False):
    if dry:
        return 0
    cutoff = _utcnow_iso_minus_days(60)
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
    today = _utcnow().astimezone(tz).date()
    queued = 0
    for w in winners:
        placed = False
        for d_off in range(1, 7):
            target_date = today + dt.timedelta(days=d_off)
            day = target_date.isoformat()
            use_slots = list(cfg["weekend_slots"]) if target_date.weekday() >= 5 else list(cfg["slots"])
            for slot in use_slots:
                if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day, slot)).fetchone():
                    h, m = map(int, slot.split(":"))
                    when = dt.datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=tz)
                    # #23 / #176: fresh caption + new BGM; duplicate-caption guard
                    new_caption = f"Throwback: {w['line1']} {w['line2']}\n\n#{w['topic'] or 'mindset'} #reelsindia"
                    if db_mod.is_duplicate_caption(db, new_caption):
                        new_caption = f"{w['line1']} {w['line2']} — purana lekin aaj bhi sach. #{w['topic'] or 'mindset'}"
                    db_mod.record_caption_hash(db, new_caption)
                    db.execute(
                        "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
                        "topic,mood,exclude_bgm,reel_format,tag_text,first_comment,source_reel_id) "
                        "VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?)",
                        (
                            day, slot, w["line1"], w["line2"], new_caption, _iso_with_tz(when),
                            _utcnow_iso(), w["topic"], w["mood"], w["bgm_file"], w["reel_format"] or "standard",
                            w["tag_text"] or "REMINDER", w["first_comment"] or "", w["id"],
                        ),
                    )
                    db.execute("UPDATE reels SET evergreen_reposted_at=? WHERE id=?",
                               (_utcnow_iso(), w["id"]))
                    db.commit()
                    tg_mod.notify(
                        cfg,
                        f"♻️ 60-Day Evergreen Repost queued: Reel #{w['id']} -> {_fmt_ddmmyyyy(day)} {slot} (naye BGM ke saath)",
                    )
                    queued += 1
                    placed = True
                    break
            if placed:
                break
    return queued


# --------------------------------------------------------------------- remix scheduling (#139)
def _schedule_remix_reel(cfg, db, source_id):
    row = db.execute("SELECT * FROM reels WHERE id=?", (source_id,)).fetchone()
    if not row:
        return f"Reel #{source_id} database me nahi mili."
    remixed = mr_mod.remix_quote(row["line1"], row["line2"], topic=row["topic"] or "")
    tz = ZoneInfo(cfg["timezone"])
    today = _utcnow().astimezone(tz).date()
    # #139: priority bump — try the very next open slot, or displace one pending reel safely
    for d_off in range(0, 15):
        target_date = today + dt.timedelta(days=d_off)
        day = target_date.isoformat()
        use_slots = list(cfg["weekend_slots"]) if target_date.weekday() >= 5 else list(cfg["slots"])
        for slot in use_slots:
            existing = db.execute(
                "SELECT * FROM reels WHERE day=? AND slot=?", (day, slot)).fetchone()
            h, m = map(int, slot.split(":"))
            when = dt.datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=tz)
            if when <= _utcnow():
                continue
            if existing and existing["status"] == "pending" and d_off == 0:
                # displace existing pending reel to the next free future slot
                moved = False
                for nd_off in range(1, 15):
                    nd_date = today + dt.timedelta(days=nd_off)
                    nxt_day = nd_date.isoformat()
                    nd_slots = list(cfg["weekend_slots"]) if nd_date.weekday() >= 5 else list(cfg["slots"])
                    for n_slot in nd_slots:
                        if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (nxt_day, n_slot)).fetchone():
                            nh, nm = map(int, n_slot.split(":"))
                            n_when = dt.datetime.fromisoformat(nxt_day).replace(hour=nh, minute=nm, tzinfo=tz)
                            db.execute(
                                "UPDATE reels SET day=?, slot=?, publish_at=?, updated_at=? WHERE id=?",
                                (nxt_day, n_slot, _iso_with_tz(n_when), _utcnow_iso(), existing["id"]),
                            )
                            db.commit()
                            moved = True
                            existing = None
                            break
                    if moved:
                        break
            if not existing:
                db.execute(
                    "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,"
                    "topic,mood,reel_format,tag_text,first_comment,source_reel_id) "
                    "VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?)",
                    (
                        day, slot, remixed["line1"].strip(), remixed["line2"].strip(),
                        remixed["caption"].strip(), _iso_with_tz(when), _utcnow_iso(),
                        row["topic"] or "Remix", mr_mod.detect_mood(row["topic"] or ""),
                        remixed.get("reel_format", "standard"),
                        f"{remixed.get('tag_type', 'REMINDER')} #{source_id}R",
                        remixed.get("first_comment", ""), source_id,
                    ),
                )
                db.commit()
                return (
                    f"♻️ Remix scheduled for {_fmt_ddmmyyyy(day)} {slot}!\n"
                    f"New Quote: {remixed['line1']} / {remixed['line2']}"
                )
    return "Agle 14 dino me koi khali slot nahi mila."


# --------------------------------------------------------------------- cloudinary helpers
def _sign(params, secret):
    s = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.sha1((s + secret).encode()).hexdigest()


def cloudinary_upload(cfg, path, public_id, timeout=300, resource_type="video"):
    ts = str(int(time.time()))
    params = {"public_id": public_id, "timestamp": ts}
    url = f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/{resource_type}/upload"
    with open(path, "rb") as f:
        r = requests.post(
            url,
            data={**params, "api_key": cfg["cloudinary_api_key"],
                  "signature": _sign(params, cfg["cloudinary_api_secret"])},
            files={"file": f},
            timeout=timeout,
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudinary upload error: {r.text[:300]}")
    return r.json()["secure_url"]


def cloudinary_delete(cfg, public_id, resource_type="video"):
    ts = str(int(time.time()))
    params = {"public_id": public_id, "timestamp": ts}
    try:
        requests.post(
            f"https://api.cloudinary.com/v1_1/{cfg['cloudinary_cloud_name']}/{resource_type}/destroy",
            data={**params, "api_key": cfg["cloudinary_api_key"],
                  "signature": _sign(params, cfg["cloudinary_api_secret"])},
            timeout=60,
        )
    except Exception as e:
        # #158: log failed deletes instead of silent pass
        logger.warning("Cloudinary delete failed for %s: %s", public_id, str(e)[:200])


# expose to ig_api (it imports main_mod lazily to avoid cycles)
ig_mod._cloudinary_upload = cloudinary_upload
ig_mod._cloudinary_delete = cloudinary_delete


# --------------------------------------------------------------------- token days left
def _token_days_left(db):
    at = db_mod.kv_get(db, "ig_token_at")
    if not at:
        return None
    try:
        age = (_utcnow() - _parse_utc(at)).days
        return max(0, 60 - age)
    except Exception:
        return None


def _sync_profile_paths(cfg):
    """Apply PROFILE_DIR (#50) while preserving module defaults."""
    global DB_PATH, ANALYTICS_JSON_PATH, QUOTES_BACKUP_PATH
    pdir = (cfg.get("profile_dir") or "state").strip() or "state"
    DB_PATH = os.path.join(pdir, "schedule.db")
    ANALYTICS_JSON_PATH = os.path.join(pdir, "analytics_data.json")
    QUOTES_BACKUP_PATH = os.path.join(pdir, "quotes_backup.json")
    db_mod.DB_PATH = DB_PATH


def syndicate_cross_platform(cfg, db, dry=False):
    """Staggered 5-platform syndication (+2h YT, +4h FB/Threads, winners->Pinterest/LinkedIn) (#0509)."""
    if dry:
        return 0
    active = [p for p, pub in ALL_PUBLISHERS.items() if pub.is_configured(cfg)]
    if not active:
        return 0
    now = _utcnow()
    cutoff = _utcnow_iso_minus_days(7)
    rows = db.execute(
        "SELECT * FROM reels WHERE status='done' AND posted_at >= ? ORDER BY posted_at DESC LIMIT 12",
        (cutoff,),
    ).fetchall()
    if not rows:
        return 0

    med_row = db.execute(
        "SELECT AVG(COALESCE(views_24h, views_live, 0)) m FROM reels WHERE status='done' AND COALESCE(views_24h, views_live) IS NOT NULL"
    ).fetchone()
    median_v = float(med_row["m"]) if med_row and med_row["m"] else 300.0
    delays_hours = {"youtube": 2.0, "facebook": 4.0, "threads": 4.0, "pinterest": 12.0, "linkedin": 24.0}
    syndicated = 0

    for row in rows:
        age_h = (now - _parse_utc(row["posted_at"])).total_seconds() / 3600.0 if row["posted_at"] else 0.0
        views = float(row["views_7d"] or row["views_24h"] or row["views_live"] or 0)
        pending_plats = []
        for plat in active:
            if age_h < delays_hours.get(plat, 2.0):
                continue
            if plat in ("pinterest", "linkedin") and views < median_v * 2.0:
                continue
            already = db.execute(
                "SELECT status FROM platform_posts WHERE reel_id=? AND platform=?",
                (row["id"], plat),
            ).fetchone()
            if not already:
                pending_plats.append(plat)
        if not pending_plats:
            continue

        with tempfile.TemporaryDirectory() as td:
            mp4_path, _ = render_reel(row, td)
            up = MediaHost.upload(cfg, mp4_path, f"synd_{row['id']}_{int(time.time())}", resource_type="video")
            try:
                for plat in pending_plats:
                    res = ALL_PUBLISHERS[plat].publish(row, up.get("url", ""), cfg, db=db, local_video_path=mp4_path)
                    if res.get("ok"):
                        db.execute(
                            "INSERT OR REPLACE INTO platform_posts(reel_id, platform, remote_id, permalink, status, published_at) "
                            "VALUES(?,?,?,?,'done',?)",
                            (row["id"], plat, res.get("remote_id", ""), res.get("permalink", ""), _utcnow_iso()),
                        )
                        syndicated += 1
                    elif not res.get("skipped"):
                        db.execute(
                            "INSERT OR REPLACE INTO platform_posts(reel_id, platform, status, error, published_at) "
                            "VALUES(?,?,'failed',?,?)",
                            (row["id"], plat, res.get("error", ""), _utcnow_iso()),
                        )
                    db.commit()
            finally:
                MediaHost.cleanup(cfg, up, resource_type="video")
    return syndicated


# --------------------------------------------------------------------- main tick
def run_tick(cfg, quotes_file=None, dry=False):
    global _SHUTDOWN
    _SHUTDOWN = False
    _install_signal_handlers()  # #160 graceful SIGTERM handling
    _sync_profile_paths(cfg)

    path = DB_PATH
    tmp_dir = None
    if dry:
        tmp_dir = tempfile.mkdtemp()
        path = os.path.join(tmp_dir, "schedule.db")
        if os.path.exists(DB_PATH):
            shutil.copy(DB_PATH, path)
    if not dry:
        state_pull(cfg=cfg)  # #151/#0805: raises on fetch failure or unrecoverable corruption
    db = db_mod.open_db(path)
    try:
        db.execute("UPDATE reels SET status='pending' WHERE status='processing'")
        # Normalize any legacy non-UTC publish_at timestamps (e.g. +0530/+05:30) to UTC
        for pr in db.execute("SELECT id, publish_at FROM reels WHERE status='pending' AND publish_at IS NOT NULL").fetchall():
            pa = pr["publish_at"]
            if pa and not pa.endswith("+00:00"):
                try:
                    db.execute("UPDATE reels SET publish_at=? WHERE id=?", (_iso_with_tz(_parse_utc(pa)), pr["id"]))
                except Exception:
                    pass
        db.commit()
        tg_mod.poll_telegram_commands(cfg, db, dry)  # #88/#110/#180
        tok = current_token(cfg, db)
        cfg["_host"] = resolve_host(cfg, db, tok, dry)
        maybe_refresh_token(cfg, db, dry)
        run_sunday_learning(cfg, db, dry)
        queue_evergreen_reposts(cfg, db, dry)
        try:
            fill_schedule(cfg, db, quotes_file) if (quotes_file or not dry) else None
        except Exception as e:
            tg_mod.notify(cfg, f"Quotes generate nahi hue: {str(e)[:250]}")
        publish_due(cfg, db, dry)
        if not dry:
            try:
                track_analytics(cfg, db, dry=False)
            except ig_mod.TokenError as e:
                logger.warning("ANALYTICS TOKEN ERROR: %s", e)
            except Exception as e:
                logger.warning("Analytics error: %s", str(e)[:200])
            try:
                auto_reply_comments(cfg, db, dry=False)
            except ig_mod.TokenError as e:
                logger.warning("COMMENT TOKEN ERROR: %s", e)
            except Exception as e:
                logger.warning("Comment error: %s", str(e)[:200])
            check_posting_health(cfg, db, dry=False)
            daily_summary(cfg, db)
            weekly_digest(cfg, db, dry=False)      # #80
            reach_drop_alert(cfg, db, dry=False)    # #99
            engagement_decay_alert(cfg, db, dry=False)  # #150
            weekly_telegram_backup(cfg, db, dry=False)
            sunday_best_of(cfg, db, dry=False)      # #149
            try:
                syndicate_cross_platform(cfg, db, dry=False)  # Phase 4
            except Exception as e:
                logger.warning("Cross-platform syndication skip: %s", str(e)[:180])
            db_mod.prune(db, cfg["retention_days"])  # #153 replied_comments prune
            export_analytics_json(cfg, db)
    finally:
        db.close()
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    if not dry and not _SHUTDOWN and not state_push():
        tg_mod.notify(cfg, "STATE SAVE FAIL: 'state' branch par push nahi hua.")
