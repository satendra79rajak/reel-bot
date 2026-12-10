"""AI Self-Learning Brain & Contextual Bandit Engine (Phase 3: #0601-#0645)."""
from collections import Counter
import datetime as dt
import json
import math
import random
import re


def _utcnow_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


# =====================================================================
# Semantic Shingle Vector Deduplication (SQLite-backed)
# =====================================================================
def _text_shingles(text):
    clean = re.sub(r"[^a-z0-9\u0900-\u097f\s]", " ", (text or "").lower())
    words = [w for w in clean.split() if len(w) >= 2]
    vec = Counter(words)
    joined = " ".join(words)
    for i in range(max(0, len(joined) - 2)):
        tri = joined[i : i + 3]
        if tri.strip():
            vec[f"3:{tri}"] += 1
    return dict(vec)


def cosine_similarity(v1, v2):
    if not v1 or not v2:
        return 0.0
    common = set(v1.keys()) & set(v2.keys())
    if not common:
        return 0.0
    dot = sum(v1[k] * v2[k] for k in common)
    n1 = math.sqrt(sum(val * val for val in v1.values()))
    n2 = math.sqrt(sum(val * val for val in v2.values()))
    if n1 == 0 or n2 == 0:
        return 0.0
    return dot / (n1 * n2)


def index_quote_embedding(db, reel_id, line1, line2):
    vec = _text_shingles(f"{line1 or ''} {line2 or ''}")
    db.execute(
        "INSERT OR REPLACE INTO quote_embeddings(reel_id, tokens_json, updated_at) VALUES(?,?,?)",
        (reel_id, json.dumps(vec), _utcnow_iso()),
    )


def is_semantically_duplicate(db, line1, line2, threshold=0.72, limit=300):
    """Compare candidate against stored SQLite shingle vectors via cosine similarity."""
    cand_vec = _text_shingles(f"{line1 or ''} {line2 or ''}")
    if not cand_vec:
        return True
    rows = db.execute(
        "SELECT reel_id, tokens_json FROM quote_embeddings ORDER BY reel_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    for r in rows:
        try:
            old_vec = json.loads(r["tokens_json"])
            if cosine_similarity(cand_vec, old_vec) >= threshold:
                return True
        except Exception:
            continue
    return False


# =====================================================================
# Thompson Sampling Contextual Bandit (time-of-day x mood x template #0601)
# =====================================================================
def _arm_key(slot, mood, template_dna):
    return f"{(slot or '10:30').strip()}|{(mood or 'dark').strip()}|{(template_dna or 'obsidian_minimal').strip()}"


def update_bandit_arm(db, slot, mood, template_dna, reward_0_1):
    """Update Beta(alpha, beta) posterior with reward in [0.0, 1.0]."""
    key = _arm_key(slot, mood, template_dna)
    rw = max(0.0, min(1.0, float(reward_0_1)))
    row = db.execute(
        "SELECT alpha, beta, pulls, total_reward FROM bandit_arms WHERE arm_key=?",
        (key,),
    ).fetchone()
    if row:
        a = float(row["alpha"]) + rw
        b = float(row["beta"]) + (1.0 - rw)
        pulls = int(row["pulls"]) + 1
        tot = float(row["total_reward"]) + rw
        db.execute(
            "UPDATE bandit_arms SET alpha=?, beta=?, pulls=?, total_reward=?, updated_at=? WHERE arm_key=?",
            (a, b, pulls, tot, _utcnow_iso(), key),
        )
    else:
        db.execute(
            "INSERT INTO bandit_arms(arm_key, slot, mood, template_dna, alpha, beta, pulls, total_reward, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (key, slot or "10:30", mood or "dark", template_dna or "obsidian_minimal",
             1.0 + rw, 1.0 + (1.0 - rw), 1, rw, _utcnow_iso()),
        )
    db.commit()


def sample_bandit_arm(db, slots, moods, templates):
    """Sample best (slot, mood, template_dna) via Beta Thompson Sampling."""
    existing = {
        r["arm_key"]: dict(r)
        for r in db.execute("SELECT * FROM bandit_arms").fetchall()
    }
    best_sample = -1.0
    best_arm = (slots[0], moods[0], templates[0])
    for s in slots:
        for m in moods:
            for t in templates:
                row = existing.get(_arm_key(s, m, t))
                a = float(row["alpha"]) if row else 1.0
                b = float(row["beta"]) if row else 1.0
                g1 = random.gammavariate(max(0.1, a), 1.0)
                g2 = random.gammavariate(max(0.1, b), 1.0)
                draw = g1 / (g1 + g2) if (g1 + g2) > 0 else 0.5
                if draw > best_sample:
                    best_sample = draw
                    best_arm = (s, m, t)
    return {"slot": best_arm[0], "mood": best_arm[1], "template_dna": best_arm[2], "sampled_score": round(best_sample, 4)}


def top_bandit_arms(db, limit=8):
    rows = db.execute(
        "SELECT arm_key, slot, mood, template_dna, alpha, beta, pulls, total_reward "
        "FROM bandit_arms ORDER BY (alpha / (alpha + beta)) DESC, pulls DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {
            "arm_key": r["arm_key"],
            "slot": r["slot"],
            "mood": r["mood"],
            "template_dna": r["template_dna"],
            "win_rate": round(r["alpha"] / max(0.1, r["alpha"] + r["beta"]), 3),
            "pulls": r["pulls"],
        }
        for r in rows
    ]


# =====================================================================
# Power-Word Miner, Trajectory Classifier & Viral Outlier Detector (#0604, #0609, #0610)
# =====================================================================
_STOPWORDS = {
    "the", "and", "you", "for", "that", "hai", "hain", "nahi", "ko", "ki",
    "ka", "ke", "se", "me", "mein", "par", "bhi", "toh", "jab", "tab", "jo",
    "ek", "aur", "woh", "yeh", "kuch", "sab", "har", "hi", "na", "mat",
}


def mine_power_words(db, limit=12):
    rows = db.execute(
        "SELECT line1, line2, COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND COALESCE(viral_score_7d, viral_score_24h, 0) > 0 "
        "ORDER BY id DESC LIMIT 200"
    ).fetchall()
    if len(rows) < 5:
        return []
    avg_vs = sum(r["vs"] for r in rows) / len(rows)
    word_scores = {}
    word_counts = Counter()
    for r in rows:
        words = set(re.findall(r"[a-z]{3,}", f"{r['line1']} {r['line2']}".lower())) - _STOPWORDS
        for w in words:
            word_scores.setdefault(w, []).append(r["vs"])
            word_counts[w] += 1
    ranked = []
    for w, scores in word_scores.items():
        if len(scores) >= 2:
            lift = round((sum(scores) / len(scores)) - avg_vs, 1)
            ranked.append({"word": w, "count": len(scores), "avg_lift": lift})
    ranked.sort(key=lambda x: x["avg_lift"], reverse=True)
    return ranked[:limit]


def classify_trajectory(views_1h, views_24h, views_7d, median_24h):
    v1 = views_1h or 0
    v24 = views_24h or 0
    v7 = views_7d or v24
    med = max(100, median_24h or 300)
    if v1 >= med * 0.8 or v24 >= med * 2.5:
        return "ROCKET"
    if v7 >= max(v24 * 2.0, med * 1.5):
        return "SLOW_BURN"
    if v7 < med * 0.3 and v24 < med * 0.3:
        return "DUD"
    return "STEADY"


def detect_viral_outlier(db, current_views):
    """Z-score >= 2.5 outlier detector (#0609)."""
    if current_views is None:
        return False, 0.0
    rows = db.execute(
        "SELECT COALESCE(views_24h, views_live) v FROM reels WHERE status='done' AND COALESCE(views_24h, views_live) IS NOT NULL"
    ).fetchall()
    vals = [float(r["v"]) for r in rows if r["v"] is not None]
    if len(vals) < 6:
        return False, 0.0
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / len(vals)
    std = math.sqrt(var)
    if std < 1.0:
        return False, 0.0
    z = (float(current_views) - mean) / std
    return z >= 2.5, round(z, 2)


# =====================================================================
# Winner DNA + Loser Autopsy (#0603)
# =====================================================================
def run_weekly_autopsy(cfg, db):
    """Extract Top 5 Winners + Bottom 5 Flops into structured playbook_rules."""
    rows = db.execute(
        "SELECT id, line1, line2, topic, mood, reel_format, template_dna, slot, word_count, "
        "COALESCE(views_7d, views_24h, views_live, 0) views, "
        "COALESCE(share_rate, 0) share_rate, COALESCE(completion_pct, 0) completion_pct, "
        "COALESCE(viral_score_7d, viral_score_24h, 0) vs "
        "FROM reels WHERE status='done' AND COALESCE(views_7d, views_24h, views_live, 0) > 0 "
        "ORDER BY vs DESC"
    ).fetchall()
    if len(rows) < 4:
        return None
    top5 = [dict(r) for r in rows[:5]]
    bot5 = [dict(r) for r in rows[-5:]]

    top_moods = Counter(r.get("mood") or "dark" for r in top5).most_common(2)
    top_formats = Counter(r.get("reel_format") or "standard" for r in top5).most_common(2)
    top_slots = Counter(r.get("slot") or "10:30" for r in top5).most_common(2)
    dos = [
        f"Prioritize top mood '{top_moods[0][0]}' and format '{top_formats[0][0]}'.",
        f"Target golden slot '{top_slots[0][0]}' for flagship hooks.",
        "Keep average share rate high with punchy relatable 2nd lines.",
    ]
    donts = [
        f"Avoid repeating low-retention pattern from flop #{bot5[0]['id']} ({bot5[0].get('topic') or 'general'}).",
        "Avoid generic openers without emotional tension in line 1.",
    ]
    pwords = mine_power_words(db, limit=10)
    autopsy = {
        "generated_at": _utcnow_iso(),
        "top_5": [{"id": r["id"], "line1": r["line1"], "views": r["views"], "vs": r["vs"], "mood": r["mood"], "format": r["reel_format"]} for r in top5],
        "bottom_5": [{"id": r["id"], "line1": r["line1"], "views": r["views"], "vs": r["vs"], "mood": r["mood"], "format": r["reel_format"]} for r in bot5],
        "dos": dos,
        "donts": donts,
        "power_words": pwords,
    }
    return autopsy
