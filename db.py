"""Database layer (SQLite) for reel-bot v10-autopilot.

Backward-compatible: existing tables are never dropped; safe ALTER TABLE /
CREATE TABLE IF NOT EXISTS migrations preserve all existing rows (#2 backward
compatibility). New tables: command_audit (#180), caption_hashes (#176),
recent_media_ids (#154 recovery).
"""
import datetime as dt
import hashlib
import os
import sqlite3

from logging_setup import logger
from config import DB_PATH, RETENTION_DAYS_KEY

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
    # #71 watch-time / avg view duration tracking
    ("avg_watch_time_ms", "INTEGER"),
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
    # 30-day snapshot (#77 late-blooming viral reels)
    ("views_30d", "INTEGER"),
    ("likes_30d", "INTEGER"),
    ("comments_30d", "INTEGER"),
    ("shares_30d", "INTEGER"),
    ("saved_30d", "INTEGER"),
    ("reach_30d", "INTEGER"),
    ("followers_30d", "INTEGER"),
    ("followers_gain_30d", "INTEGER"),
    ("viral_score_30d", "INTEGER"),
    ("tracked_30d_at", "TEXT"),
    # #0430 reach-weighted follower attribution + native follows insight
    ("reel_follows", "INTEGER"),
    ("fpv", "REAL"),
    ("follows_live", "INTEGER"),
    ("follows_24h", "INTEGER"),
    ("follows_7d", "INTEGER"),
    ("follows_30d", "INTEGER"),
    # #0631 quote word-count & readability telemetry
    ("word_count", "INTEGER"),
    ("char_count", "INTEGER"),
    ("reading_grade", "REAL"),
    # Phase 3 algorithm & trajectory metrics (#0402, #0403, #0604)
    ("share_rate", "REAL"),
    ("save_rate", "REAL"),
    ("completion_pct", "REAL"),
    ("template_dna", "TEXT"),
    ("trajectory_label", "TEXT"),
    ("tracked_1h_at", "TEXT"),
    ("tracked_3h_at", "TEXT"),
    ("total_watch_time_ms", "INTEGER"),
    # Competitor Viral Scout exact duration + cached BGM tracking
    ("target_duration", "REAL"),
    ("competitor_source", "TEXT"),
    ("bgm_cache_key", "TEXT"),
]

# New v10 tables (#176 duplicate-caption guard, #180 command audit, #0630 topic fatigue, Phase 3 brain)
NEW_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS bandit_arms(
      arm_key TEXT PRIMARY KEY,
      slot TEXT,
      mood TEXT,
      template_dna TEXT,
      alpha REAL DEFAULT 1.0,
      beta REAL DEFAULT 1.0,
      pulls INTEGER DEFAULT 0,
      total_reward REAL DEFAULT 0.0,
      updated_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS reel_snapshots(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      reel_id INTEGER,
      window_name TEXT,
      captured_at TEXT,
      views INTEGER,
      reach INTEGER,
      likes INTEGER,
      comments INTEGER,
      shares INTEGER,
      saved INTEGER,
      follows INTEGER,
      avg_watch_time_ms INTEGER,
      share_rate REAL,
      save_rate REAL,
      completion_pct REAL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS superfans(
      username TEXT PRIMARY KEY,
      comment_count INTEGER DEFAULT 0,
      last_comment_at TEXT,
      last_reel_id INTEGER
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS quote_embeddings(
      reel_id INTEGER PRIMARY KEY,
      tokens_json TEXT,
      updated_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS experiments(
      exp_id TEXT PRIMARY KEY,
      variable TEXT,
      control_val TEXT,
      variant_val TEXT,
      start_at TEXT,
      control_n INTEGER DEFAULT 0,
      variant_n INTEGER DEFAULT 0,
      winner TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS platform_posts(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      reel_id INTEGER,
      platform TEXT,
      remote_id TEXT,
      permalink TEXT,
      status TEXT DEFAULT 'pending',
      views INTEGER DEFAULT 0,
      likes INTEGER DEFAULT 0,
      comments INTEGER DEFAULT 0,
      published_at TEXT,
      error TEXT,
      UNIQUE(reel_id, platform)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS topic_stats(
      topic TEXT PRIMARY KEY,
      uses_total INTEGER DEFAULT 0,
      uses_14d INTEGER DEFAULT 0,
      avg_viral_score REAL DEFAULT 0.0,
      last_used_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS caption_hashes(
      hash TEXT PRIMARY KEY,
      first_seen TEXT,
      last_seen TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS command_audit(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT,
      chat_id TEXT,
      command TEXT,
      result TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS recent_media_ids(
      media_id TEXT PRIMARY KEY,
      caption_prefix TEXT,
      published_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS competitor_used_quotes(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      source_handle TEXT NOT NULL,
      source_media_id TEXT,
      quote_hash TEXT NOT NULL,
      quote_text TEXT NOT NULL,
      used_at TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS competitor_bgm_cache(
      cache_key TEXT PRIMARY KEY,
      bgm_bytes BLOB,
      duration_sec REAL,
      cloudinary_public_id TEXT,
      cloudinary_url TEXT,
      created_at TEXT
    );
    """,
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
        logger.info("DB migrated: added missing v9/v10 columns to reels")


def verify_sqlite_file(path):
    """Run PRAGMA integrity_check on an existing SQLite file (#0805)."""
    if not path or not os.path.exists(path):
        return False
    con = None
    try:
        con = sqlite3.connect(path, timeout=15)
        row = con.execute("PRAGMA integrity_check").fetchone()
        return bool(row and str(row[0]).lower() == "ok")
    except Exception as e:
        logger.warning("SQLite integrity check failed for %s: %s", path, e)
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def checkpoint_wal(path=None):
    """Flush WAL frames into main DB file cleanly before committing (#0804)."""
    target = path or DB_PATH
    if not target or not os.path.exists(target):
        return
    con = None
    try:
        con = sqlite3.connect(target, timeout=15)
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.commit()
    except Exception as e:
        logger.warning("WAL checkpoint skipped for %s: %s", target, e)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def open_db(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        chk = db.execute("PRAGMA integrity_check").fetchone()
        if not chk or str(chk[0]).lower() != "ok":
            raise sqlite3.DatabaseError(f"PRAGMA integrity_check failed: {chk}")
        db.execute("PRAGMA journal_mode=WAL")
    except Exception:
        db.close()
        raise
    db.executescript(SCHEMA)
    _migrate_db(db)
    for stmt in NEW_TABLES:
        db.execute(stmt)
    db.commit()
    return db


# ---------------- KV helpers ----------------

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
    fields["updated_at"] = _utcnow_iso()
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE reels SET {cols} WHERE id=?", (*fields.values(), rid))
    db.commit()


# ---------------- Caption-hash duplicate guard (#176) ----------------

def normalize_caption(caption):
    return "".join(
        ch for ch in (caption or "").lower() if ch.isalnum() or ch.isspace()
    ).strip()


def caption_hash(caption):
    return hashlib.sha256(normalize_caption(caption).encode()).hexdigest()[:16]


def is_duplicate_caption(db, caption, threshold_days=60):
    """True if an identical normalized caption was posted within threshold_days."""
    h = caption_hash(caption)
    row = db.execute(
        "SELECT first_seen, last_seen FROM caption_hashes WHERE hash=?", (h,)
    ).fetchone()
    if not row:
        return False
    last = row["last_seen"]
    if not last:
        return False
    try:
        last_dt = dt.datetime.fromisoformat(last)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=dt.timezone.utc)
        if (dt.datetime.now(dt.timezone.utc) - last_dt).days <= threshold_days:
            return True
    except Exception:
        pass
    return False


def record_caption_hash(db, caption):
    h = caption_hash(caption)
    now = _utcnow_iso()
    existing = db.execute(
        "SELECT first_seen FROM caption_hashes WHERE hash=?", (h,)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE caption_hashes SET last_seen=? WHERE hash=?", (now, h)
        )
    else:
        db.execute(
            "INSERT INTO caption_hashes(hash, first_seen, last_seen) VALUES(?,?,?)",
            (h, now, now),
        )
    db.commit()


# ---------------- Command audit table (#180) ----------------

def record_command(db, chat_id, command, result):
    try:
        db.execute(
            "INSERT INTO command_audit(ts, chat_id, command, result) VALUES(?,?,?,?)",
            (_utcnow_iso(), str(chat_id), command, result),
        )
        db.commit()
    except Exception as e:
        logger.warning("command_audit write failed: %s", e)


# ---------------- Recent-media-id recovery (#154) ----------------

def record_recent_media(db, media_id, caption, published_at):
    prefix = (caption or "").strip()[:60]
    db.execute(
        "INSERT OR REPLACE INTO recent_media_ids(media_id, caption_prefix, published_at) "
        "VALUES(?,?,?)",
        (media_id, prefix, published_at),
    )
    db.commit()


def recover_media_id(db, caption, limit=12):
    """Match recent IG media by timestamp window + first 60 chars of caption."""
    want = (caption or "").strip()[:60]
    if not want:
        return None
    cutoff = _utcnow_iso_minus_days(3)
    rows = db.execute(
        "SELECT media_id, caption_prefix, published_at FROM recent_media_ids "
        "WHERE published_at >= ? ORDER BY published_at DESC LIMIT ?",
        (cutoff, limit),
    ).fetchall()
    for row in rows:
        if row["caption_prefix"] == want:
            return row["media_id"]
    return None


def _utcnow_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _utcnow_iso_minus_days(days):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )


# ---------------- Prune with replied_comments cleanup (#153) ----------------

def prune(db, retention_days=120):
    cutoff = _utcnow_iso_minus_days(retention_days)
    n = db.execute(
        "DELETE FROM reels WHERE status IN ('done','missed','failed') AND publish_at<?",
        (cutoff,),
    ).rowcount
    # #153: prune replied_comments older than retention_days too
    m = db.execute(
        "DELETE FROM replied_comments WHERE replied_at<?", (cutoff,)
    ).rowcount
    # Prune competitor BGM blobs for any reel no longer pending
    db.execute(
        "DELETE FROM competitor_bgm_cache WHERE cache_key NOT IN "
        "(SELECT bgm_cache_key FROM reels WHERE status IN ('pending','processing') AND bgm_cache_key IS NOT NULL)"
    )
    db.commit()
    if n or m:
        logger.info("Pruned %d reels + %d replied_comments older than %dd", n, m, retention_days)
