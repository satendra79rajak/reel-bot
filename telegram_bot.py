"""Telegram bot: 2-way command center with upgraded commands (#105-#110).

Commands:
  /menu — inline keyboard (Status, Pause/Resume, Post Now, Skip Next, Preview)
  /pause /resume /postnow /status /settoken /remix  (existing, kept)
  /skip <id> (#106) — sets status='skipped'
  /delete <id> (#106) — removes a pending quote
  /addquote line1 | line2 | optional_caption (#107)
  /preview [id] (#108) — render PNG/MP4 and send via Telegram
  /remix top (#109) — auto-remix highest viral_score reel from last 7 days
  /start remix_<id> deep-link support
(#110) comma-separated TELEGRAM_ADMIN_IDS for multiple authorized chats.
(#180) command_audit logging of every command.
(#171/#173) randomized delays, not burst signatures.
(#179) Discord webhook fallback when Telegram fails.
"""
import datetime as dt
import hashlib
import base64
import os
import random
import time

import requests

from logging_setup import logger, redact_secrets
import db as _db


def _utcnow_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _utcnow():
    return dt.datetime.now(dt.timezone.utc)


def _fernet_key(cfg):
    secret = (cfg.get("cloudinary_api_secret") or "").encode()
    return base64.urlsafe_b64encode(hashlib.sha256(secret).digest())


def _encrypt(cfg, plaintext_bytes):
    from cryptography.fernet import Fernet
    return Fernet(_fernet_key(cfg)).encrypt(plaintext_bytes)


def _notify_telegram(cfg, text, chat_id=None, attach_btn=False):
    """Send a Telegram message. Falls back to Discord webhook on failure (#179)."""
    tok = (cfg.get("telegram_bot_token") or "").strip()
    chats = _admin_chats(cfg, chat_id)
    sent_any = False
    if tok and chats:
        for chat in chats:
            payload = {"chat_id": chat, "text": text[:4000]}
            mini_url = (cfg.get("mini_app_url") or "").strip()
            if attach_btn and mini_url.startswith("https://"):
                payload["reply_markup"] = {
                    "inline_keyboard": [[{"text": "📊 View Analytics", "web_app": {"url": mini_url}}]]
                }
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{tok}/sendMessage",
                    json=payload, timeout=20,
                )
                if r.status_code < 400:
                    sent_any = True
                else:
                    logger.warning("Telegram API error for %s: %s", chat, r.text[:200])
            except Exception as e:
                logger.warning("Telegram send error for %s: %s", chat, str(e)[:120])
    if not sent_any and cfg.get("discord_webhook_url"):
        try:
            requests.post(cfg["discord_webhook_url"], json={"content": text[:1900]}, timeout=20)
        except Exception as e:
            logger.warning("Discord fallback send error: %s", str(e)[:120])
    return sent_any


def notify(cfg, text, chat_id=None, attach_btn=False):
    clean = redact_secrets(text)
    text = f"{clean}\n(reelbot v10-autopilot)"
    logger.info("[ALERT] %s", text[:200])
    return _notify_telegram(cfg, text, chat_id=chat_id, attach_btn=attach_btn)


def _admin_chats(cfg, explicit_chat=None):
    """Resolve authorized chat IDs from TELEGRAM_CHAT_ID + TELEGRAM_ADMIN_IDS (#110)."""
    chats = []
    if explicit_chat:
        chats.append(str(explicit_chat))
    primary = (cfg.get("telegram_chat_id") or "").strip()
    if primary and primary not in chats:
        chats.append(primary)
    admin_ids = (cfg.get("telegram_admin_ids") or "").strip()
    if admin_ids:
        for cid in admin_ids.split(","):
            cid = cid.strip()
            if cid and cid not in chats:
                chats.append(cid)
    return chats


def send_document(cfg, file_path, caption="", chat_id=None):
    tok = cfg.get("telegram_bot_token")
    if not tok or not os.path.exists(file_path):
        return False
    chats = _admin_chats(cfg, chat_id)
    ok = False
    for chat in chats:
        try:
            with open(file_path, "rb") as f:
                r = requests.post(
                    f"https://api.telegram.org/bot{tok}/sendDocument",
                    data={"chat_id": chat, "caption": caption[:1000]},
                    files={"document": (os.path.basename(file_path), f)},
                    timeout=45,
                )
            if r.status_code < 400:
                ok = True
        except Exception as e:
            logger.warning("Telegram document error for %s: %s", chat, str(e)[:120])
    return ok


def poll_telegram_commands(cfg, db, dry=False):
    """Poll Telegram commands with pagination until empty (#88 loop getUpdates).

    Supports multiple authorized chats (#110), inline menu callbacks (#105),
    and audits every command (#180).
    """
    tok = (cfg.get("telegram_bot_token") or "").strip()
    if not tok or dry:
        return

    tz = dt.timezone.utc
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg["timezone"])
    except Exception:
        pass

    chats = _admin_chats(cfg)
    if not chats:
        return
    authorized = set(chats)

    # Preserve backward compatibility with any per-chat offset keys
    offset = int(_db.kv_get(db, "tg_update_offset", "0") or 0)
    for chat in chats:
        c_off = int(_db.kv_get(db, f"tg_update_offset_{chat}", "0") or 0)
        if c_off > offset:
            offset = c_off

    loop_pages = cfg.get("telegram_loop_pagination", True)
    max_uid = offset
    for _ in range(20):
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{tok}/getUpdates",
                params={"offset": max_uid + 1, "timeout": 2, "limit": 100},
                timeout=15,
            )
            data = r.json()
        except Exception as e:
            logger.warning("Telegram getUpdates skip: %s", str(e)[:100])
            break
        if not data.get("ok"):
            break
        results = data.get("result", [])
        if not results:
            break
        for upd in results:
            uid = upd.get("update_id", 0)
            if uid > max_uid:
                max_uid = uid
            cq = upd.get("callback_query")
            if cq:
                cq_chat = str((cq.get("message") or {}).get("chat", {}).get("id", ""))
                if cq_chat in authorized:
                    _handle_callback(cfg, db, cq, cq_chat, tz)
                continue
            msg = upd.get("message") or {}
            msg_chat = str(msg.get("chat", {}).get("id", ""))
            if msg_chat not in authorized:
                continue
            if msg.get("web_app_data"):
                _handle_webapp_data(cfg, db, msg["web_app_data"], msg_chat, tz)
                continue
            if msg.get("voice"):
                _handle_voice_note(cfg, db, msg["voice"], msg_chat, tz)
                continue
            _handle_command(cfg, db, msg, msg_chat, tz)
        if not loop_pages or len(results) < 100:
            break

    if max_uid > offset:
        _db.kv_set(db, "tg_update_offset", str(max_uid))


def _handle_callback(cfg, db, cq, chat, tz):
    tok = (cfg.get("telegram_bot_token") or "").strip()
    cq_id = cq.get("id")
    cb_data = (cq.get("data") or "").strip()
    if tok and cq_id:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tok}/answerCallbackQuery",
                json={"callback_query_id": cq_id},
                timeout=10,
            )
        except Exception:
            pass
    if cb_data == "cb:status":
        cmd, arg = "/status", ""
    elif cb_data == "cb:toggle":
        paused = _db.kv_get(db, "paused", "0") == "1"
        cmd, arg = ("/resume" if paused else "/pause"), ""
    elif cb_data == "cb:postnow":
        cmd, arg = "/postnow", ""
    elif cb_data == "cb:skip":
        nxt = db.execute(
            "SELECT id FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1"
        ).fetchone()
        cmd, arg = "/skip", (str(nxt["id"]) if nxt else "")
    else:
        return
    notify_text, audit_text = _dispatch(cfg, db, cmd, arg, chat, tz)
    if notify_text:
        notify(cfg, notify_text, chat_id=chat)
    _db.record_command(db, chat, f"callback:{cb_data}", audit_text[:200])


def _handle_command(cfg, db, msg, chat, tz):
    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd_parts = text.split(maxsplit=1)
    cmd = cmd_parts[0].lower().split("@")[0]
    arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    notify_text, audit_text = _dispatch(cfg, db, cmd, arg, chat, tz)
    if notify_text:
        notify(cfg, notify_text, chat_id=chat)
    _db.record_command(db, chat, cmd, audit_text[:200])


def _dispatch(cfg, db, cmd, arg, chat, tz):
    from db import kv_set, kv_get
    import main_mod as _main

    if cmd == "/pause":
        kv_set(db, "paused", "1")
        msg = "⏸️ Autopilot PAUSED. Ab koi nayi reel post nahi hogi. /resume bhejo chalu karne ke liye."
        return msg, msg
    if cmd == "/resume":
        kv_set(db, "paused", "0")
        msg = "▶️ Autopilot RESUMED! Scheduled reels apne time par post hongi."
        return msg, msg
    if cmd == "/postnow":
        nxt = db.execute(
            "SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1"
        ).fetchone()
        if nxt:
            kv_set(db, "paused", "0")
            db.execute(
                "UPDATE reels SET publish_at=?, retry_after=NULL WHERE id=?",
                (_utcnow_iso(), nxt["id"]),
            )
            db.commit()
            msg = f"🚀 Reel #{nxt['id']} ko turant queue ke top par la diya hai — isi tick me post ho rahi hai!"
            return msg, msg
        msg = "Queue me koi pending reel nahi hai."
        return msg, msg
    if cmd == "/status":
        paused = kv_get(db, "paused", "0") == "1"
        nxt = db.execute(
            "SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1"
        ).fetchone()
        q_left = db.execute("SELECT COUNT(*) n FROM reels WHERE status='pending'").fetchone()["n"]
        nxt_txt = _fmt_local(nxt["publish_at"], tz) if nxt else "None"
        result = (
            f"🩺 System Status ({'PAUSED' if paused else 'ACTIVE'})\n"
            f"Next Reel: {nxt_txt} | Queue Left: {q_left} reels"
        )
        notify(cfg, result, chat_id=chat, attach_btn=True)
        return None, "status sent"
    if cmd == "/settoken":
        if len(arg) < 20:
            msg = "Usage: /settoken NAYA_INSTAGRAM_TOKEN"
            return msg, msg
        kv_set(db, "ig_token_enc", _encrypt(cfg, arg.encode()).decode())
        kv_set(db, "ig_token_at", _utcnow_iso())
        kv_set(db, "api_host_fp", "")
        msg = "🔑 Naya Instagram token DB me encrypted save ho gaya! 60-day timer reset."
        return msg, msg
    if cmd == "/menu":
        _send_menu(cfg, chat)
        return None, "menu opened"
    if cmd == "/skip":
        msg = _cmd_skip(db, arg)
        return msg, msg
    if cmd == "/delete":
        msg = _cmd_delete(db, arg)
        return msg, msg
    if cmd == "/addquote":
        msg = _cmd_addquote(cfg, db, arg, tz)
        return msg, msg
    if cmd == "/preview":
        msg = _cmd_preview(cfg, db, arg, chat_id=chat)
        return msg, msg
    if cmd == "/remix":
        msg = _cmd_remix(cfg, db, arg, _main)
        return msg, msg
    if cmd == "/boost":
        mood_val = arg.strip().lower()
        if mood_val not in ("dark", "motivation", "sad", "peace", "heartbreak", "clear"):
            return "Usage: /boost <dark|motivation|sad|peace|heartbreak|clear>", "invalid boost"
        kv_set(db, "manual_mood_boost", "" if mood_val == "clear" else mood_val)
        res = "Mood boost cleared." if mood_val == "clear" else f"⚡ Mood boost active: '{mood_val}' (+weight for 7 days)!"
        return res, res
    if cmd == "/competitors":
        msg = _cmd_competitors(db)
        return msg, msg
    if cmd == "/start" and arg.startswith("remix_"):
        raw_id = arg.replace("remix_", "").strip()
        msg = _cmd_remix(cfg, db, raw_id, _main) if raw_id.isdigit() else "Usage: /start remix_<reel_id>"
        return msg, msg
    msg = ("Known commands: /menu /pause /resume /postnow /status /competitors /settoken "
           "/skip <id> /delete <id> /addquote line1 | line2 | caption /preview [id] /remix [id|top]")
    return msg, msg


def _handle_webapp_data(cfg, db, wad, chat, tz):
    """Handle Telegram Mini App WebApp.sendData commands (#0901)."""
    import json
    try:
        data = json.loads(wad.get("data") or "{}")
    except Exception:
        return
    act = (data.get("action") or "").strip().lower()
    rid = str(data.get("reel_id") or "")
    if act == "publish_next":
        msg, _ = _dispatch(cfg, db, "/postnow", "", chat, tz)
    elif act == "toggle_pause":
        paused = _db.kv_get(db, "paused", "0") == "1"
        msg, _ = _dispatch(cfg, db, "/resume" if paused else "/pause", "", chat, tz)
    elif act == "skip_reel" and rid.isdigit():
        msg, _ = _dispatch(cfg, db, "/skip", rid, chat, tz)
    elif act == "remix_reel" and rid.isdigit():
        msg, _ = _dispatch(cfg, db, "/remix", rid, chat, tz)
    elif act == "boost_mood":
        msg, _ = _dispatch(cfg, db, "/boost", str(data.get("mood") or "dark"), chat, tz)
    else:
        msg = f"Unknown Mini App action: {act}"
    if msg:
        notify(cfg, msg, chat_id=chat)
    _db.record_command(db, chat, f"webapp:{act}", (msg or "")[:200])


def _handle_voice_note(cfg, db, voice, chat, tz):
    """Transcribe voice note into polished 2-line quote & schedule draft (#0912)."""
    import json
    tok = (cfg.get("telegram_bot_token") or "").strip()
    gkey = (cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()
    fid = voice.get("file_id")
    if not (tok and gkey and fid):
        notify(cfg, "Voice-to-Reel ke liye GEMINI_API_KEY aur Telegram file_id zaroori hai.", chat_id=chat)
        return
    try:
        gf = requests.get(f"https://api.telegram.org/bot{tok}/getFile", params={"file_id": fid}, timeout=15).json()
        fpath = (gf.get("result") or {}).get("file_path")
        if not fpath:
            notify(cfg, "Voice file Telegram se download nahi ho saki.", chat_id=chat)
            return
        audio_bytes = requests.get(f"https://api.telegram.org/file/bot{tok}/{fpath}", timeout=30).content
        from google import genai
        from google.genai import types
        import make_reels_1 as mr
        client = genai.Client(api_key=gkey)
        prompt = (
            "Listen to this Hindi/Hinglish/English voice note and turn the core thought into ONE viral "
            "Instagram quote for @lensbysatendra. Output ONLY JSON with fields: "
            "line1 (3-8 words), line2 (3-8 words), caption (2-4 lines + 4 hashtags), mood (dark|motivation|sad|peace|heartbreak). "
            "Roman script only (no Devanagari)."
        )
        part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg")
        item = None
        for model in mr.get_text_models(client):
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=[prompt, part],
                    config={"response_mime_type": "application/json"},
                )
                cand = json.loads(resp.text)
                item = cand[0] if isinstance(cand, list) else cand
                if item and item.get("line1") and item.get("line2"):
                    break
            except Exception:
                continue
        if not item:
            notify(cfg, "Voice note se quote parse nahi ho paya, dubara bhejein.", chat_id=chat)
            return
        res_msg = _cmd_addquote(cfg, db, f"{item['line1']} | {item['line2']} | {item.get('caption', '')}", tz)
        notify(cfg, f"🎙️ Voice-to-Reel Queued!\n{res_msg}", chat_id=chat, attach_btn=True)
        _db.record_command(db, chat, "voice_note", f"{item['line1']} / {item['line2']}"[:200])
    except Exception as e:
        notify(cfg, f"Voice-to-Reel error: {str(e)[:180]}", chat_id=chat)


def _send_menu(cfg, chat):
    """Inline keyboard action menu (#105)."""
    tok = cfg.get("telegram_bot_token")
    keyboard = [
        [
            {"text": "🩺 Status", "callback_data": "cb:status"},
            {"text": "⏸️/▶️ Pause/Resume", "callback_data": "cb:toggle"},
        ],
        [
            {"text": "🚀 Post Now", "callback_data": "cb:postnow"},
            {"text": "⏭️ Skip Next", "callback_data": "cb:skip"},
        ],
    ]
    mini_url = (cfg.get("mini_app_url") or "").strip()
    if mini_url.startswith("https://"):
        keyboard.append([{"text": "📊 View Analytics", "web_app": {"url": mini_url}}])
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={
                "chat_id": chat,
                "text": "🎛️ ReelBot Control Center",
                "reply_markup": {"inline_keyboard": keyboard},
            },
            timeout=20,
        )
        if r.status_code >= 400:
            logger.warning("menu send API error: %s", r.text[:200])
    except Exception as e:
        logger.warning("menu send error: %s", str(e)[:120])


def _cmd_skip(db, arg):
    from db import set_status
    if not arg.isdigit():
        return "Usage: /skip <reel_id>"
    rid = int(arg)
    row = db.execute("SELECT * FROM reels WHERE id=?", (rid,)).fetchone()
    if not row:
        return f"Reel #{rid} nahi mili."
    set_status(db, rid, "skipped", error="User skipped via Telegram /skip")
    return f"⏭️ Reel #{rid} ko skip kar diya (status='skipped')."


def _cmd_delete(db, arg):
    if not arg.isdigit():
        return "Usage: /delete <reel_id>"
    rid = int(arg)
    row = db.execute("SELECT * FROM reels WHERE id=?", (rid,)).fetchone()
    if not row:
        return f"Reel #{rid} nahi mili."
    if row["status"] != "pending":
        return f"Reel #{rid} already {row['status']}, delete sirf pending reels ke liye."
    db.execute("DELETE FROM reels WHERE id=?", (rid,))
    db.commit()
    return f"🗑️ Reel #{rid} delete kar diya gaya."


def _cmd_addquote(cfg, db, arg, tz):
    """Manual injection: /addquote line1 | line2 | optional_caption (#107)."""
    parts = [p.strip() for p in arg.split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return "Usage: /addquote line1 | line2 | optional_caption"
    line1, line2 = parts[0], parts[1]
    caption = parts[2] if len(parts) > 2 and parts[2] else f"{line1} {line2}\n\n#reelsindia #mindset"
    now_utc = _utcnow()
    today_local = now_utc.astimezone(tz).date()

    chosen = None
    for d_off in range(0, 15):
        cand_date = today_local + dt.timedelta(days=d_off)
        day_iso = cand_date.isoformat()
        use_slots = list(cfg["weekend_slots"]) if cand_date.weekday() >= 5 else list(cfg["slots"])
        for slot in use_slots:
            h, m = map(int, slot.split(":"))
            when = dt.datetime(cand_date.year, cand_date.month, cand_date.day, h, m, tzinfo=tz)
            if when <= now_utc:
                continue
            if not db.execute("SELECT 1 FROM reels WHERE day=? AND slot=?", (day_iso, slot)).fetchone():
                chosen = (day_iso, slot, when)
                break
        if chosen:
            break

    if not chosen:
        return "Agle 14 dino me koi khali slot nahi mila."
    day_iso, slot, when = chosen
    publish_utc = when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    db.execute(
        "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,topic,mood,reel_format,tag_text,first_comment) "
        "VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
        (
            day_iso, slot, line1, line2, caption,
            publish_utc, _utcnow_iso(),
            "Manual", "dark", "standard", "MANUAL ADD", "",
        ),
    )
    db.commit()
    return f"✅ Naya quote add kar diya ({day_iso} {slot}): '{line1} / {line2}'"


def _cmd_preview(cfg, db, arg, chat_id=None):
    """Render quote PNG and send via Telegram (#108)."""
    import make_reels_1 as mr
    import tempfile, os as _os

    rid = None
    if arg and arg.isdigit():
        rid = int(arg)
    if rid:
        row = db.execute("SELECT * FROM reels WHERE id=?", (rid,)).fetchone()
        if not row:
            return f"Reel #{rid} nahi mili."
    else:
        row = db.execute(
            "SELECT * FROM reels WHERE status='pending' ORDER BY publish_at ASC LIMIT 1"
        ).fetchone()
        if not row:
            return "Koi pending reel nahi hai preview ke liye."

    tok = cfg.get("telegram_bot_token")
    chats = _admin_chats(cfg, chat_id)
    chat = chats[0] if chats else ""
    if not tok or not chat:
        return "Telegram token/chat configure nahi hai."

    palette = mr.MOOD_PALETTES.get(row["mood"] or "dark", mr.MOOD_PALETTES["dark"])
    with tempfile.TemporaryDirectory() as td:
        png = _os.path.join(td, "preview.png")
        mr.create_quote_image(
            row["line1"], row["line2"], png,
            tag_text=row["tag_text"] or f"REMINDER #{row['id']:02d}",
            palette=palette,
        )
        try:
            with open(png, "rb") as f:
                r = requests.post(
                    f"https://api.telegram.org/bot{tok}/sendPhoto",
                    data={"chat_id": chat, "caption": f"🔍 Preview Reel #{row['id']}\n{row['line1']} / {row['line2']}"[:1000]},
                    files={"photo": ("preview.png", f)},
                    timeout=30,
                )
            if r.status_code >= 400:
                return f"Preview fail (HTTP {r.status_code}): {r.text[:160]}"
            return f"🔍 Reel #{row['id']} preview bheja Telegram par."
        except Exception as e:
            return f"Preview fail: {str(e)[:200]}"


def _cmd_remix(cfg, db, arg, main_mod):
    """Remix: /remix <id> or /remix top (#109)."""
    if arg == "top":
        cutoff = (_utcnow() - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        row = db.execute(
            "SELECT * FROM reels WHERE status='done' AND posted_at >= ? "
            "ORDER BY COALESCE(viral_score_7d, viral_score_24h, 0) DESC LIMIT 1",
            (cutoff,),
        ).fetchone()
        if not row:
            return "Pichle 7 din me koi viral reel nahi mili remix ke liye."
        return main_mod._schedule_remix_reel(cfg, db, int(row["id"]))
    if not arg.isdigit():
        return "Usage: /remix <reel_id>  ya  /remix top"
    return main_mod._schedule_remix_reel(cfg, db, int(arg))


def _cmd_competitors(db):
    """Report current Page #01/#02 rolling cycle cursor & 60-day cooldown stats."""
    import engine.competitor_scout as cs
    cfg_comp = cs.load_competitor_config()
    if not cfg_comp or not cfg_comp.get("pages"):
        return "Competitors config active nahi hai."
    pages = cfg_comp["pages"]
    n = len(pages)
    cur = int(_db.kv_get(db, "competitor_page_cursor", "0") or 0) % n
    pa, pb = pages[cur], pages[(cur + 1) % n]
    cutoff = _db._utcnow_iso_minus_days(int(cfg_comp.get("quote_cooldown_days", 60)))
    used_n = db.execute("SELECT COUNT(*) FROM competitor_used_quotes WHERE used_at>=?", (cutoff,)).fetchone()[0]
    cached_n = db.execute("SELECT COUNT(*) FROM competitor_bgm_cache").fetchone()[0]
    return (
        f"🎯 Competitor Scout ({n} pages)\n"
        f"Next pair: #{cur+1:02d} @{pa} + #{((cur+1)%n)+1:02d} @{pb}\n"
        f"60-day locked quotes: {used_n} | Cached BGMs: {cached_n}"
    )


def _fmt_local(iso, tz):
    try:
        return dt.datetime.fromisoformat(iso).astimezone(tz).strftime("%d %b %H:%M")
    except Exception:
        return iso or ""
