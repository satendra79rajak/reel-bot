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

from logging_setup import logger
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
    tok = cfg.get("telegram_bot_token")
    chats = _admin_chats(cfg, chat_id)
    sent_any = False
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
    text = f"{text}\n(reelbot v10-autopilot)"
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

    Supports multiple authorized chats (#110) and audits every command (#180).
    """
    tok = cfg.get("telegram_bot_token")
    if not tok or dry:
        return

    tz = dt.timezone.utc
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg["timezone"])
    except Exception:
        pass

    chats = _admin_chats(cfg)
    for chat in chats:
        offset = int(_db.kv_get(db, f"tg_update_offset_{chat}", "0"))
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{tok}/getUpdates",
                params={"offset": offset + 1, "timeout": 2, "limit": 100},
                timeout=15,
            )
            data = r.json()
        except Exception as e:
            logger.warning("Telegram getUpdates skip for %s: %s", chat, str(e)[:100])
            continue
        if not data.get("ok"):
            continue
        results = data.get("result", [])
        if not results:
            continue
        max_uid = offset
        for upd in results:
            uid = upd.get("update_id", 0)
            if uid > max_uid:
                max_uid = uid
            msg = upd.get("message") or {}
            if str(msg.get("chat", {}).get("id", "")) != chat:
                continue
            _handle_command(cfg, db, msg, chat, tz)
        if max_uid > offset:
            _db.kv_set(db, f"tg_update_offset_{chat}", str(max_uid))


def _handle_command(cfg, db, msg, chat, tz):
    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd_parts = text.split(maxsplit=1)
    cmd = cmd_parts[0].lower().split("@")[0]
    arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    result = _dispatch(cfg, db, cmd, arg, chat, tz)
    notify(cfg, result, chat_id=chat)
    _db.record_command(db, chat, cmd, result[:200])


def _dispatch(cfg, db, cmd, arg, chat, tz):
    from db import kv_set, kv_get, set_status
    import main_mod as _main

    now_utc = _utcnow()
    if cmd == "/pause":
        kv_set(db, "paused", "1")
        return "⏸️ Autopilot PAUSED. Ab koi nayi reel post nahi hogi. /resume bhejo chalu karne ke liye."
    if cmd == "/resume":
        kv_set(db, "paused", "0")
        return "▶️ Autopilot RESUMED! Scheduled reels apne time par post hongi."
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
            return f"🚀 Reel #{nxt['id']} ko turant queue ke top par la diya hai — isi tick me post ho rahi hai!"
        return "Queue me koi pending reel nahi hai."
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
        return "status sent"
    if cmd == "/settoken":
        if len(arg) < 20:
            return "Usage: /settoken NAYA_INSTAGRAM_TOKEN"
        kv_set(db, "ig_token_enc", _encrypt(cfg, arg.encode()).decode())
        kv_set(db, "ig_token_at", _utcnow_iso())
        kv_set(db, "api_host_fp", "")
        return "🔑 Naya Instagram token DB me encrypted save ho gaya! 60-day timer reset."
    if cmd == "/menu":
        _send_menu(cfg, chat)
        return "menu opened"
    if cmd == "/skip":
        return _cmd_skip(db, arg)
    if cmd == "/delete":
        return _cmd_delete(db, arg)
    if cmd == "/addquote":
        return _cmd_addquote(cfg, db, arg, tz)
    if cmd == "/preview":
        return _cmd_preview(cfg, db, arg)
    if cmd == "/remix":
        return _cmd_remix(cfg, db, arg, _main)
    if cmd == "/start" and arg.startswith("remix_"):
        raw_id = arg.replace("remix_", "").strip()
        return _cmd_remix(cfg, db, raw_id, _main) if raw_id.isdigit() else "Usage: /start remix_<reel_id>"
    return ("Known commands: /menu /pause /resume /postnow /status /settoken "
            "/skip <id> /delete <id> /addquote line1 | line2 | caption /preview [id] /remix [id|top]")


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
        [
            {"text": "📊 View Analytics", "web_app": {"url": (cfg.get("mini_app_url") or "")}},
        ],
    ]
    try:
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={
                "chat_id": chat,
                "text": "🎛️ ReelBot Control Center",
                "reply_markup": {"inline_keyboard": keyboard},
            },
            timeout=20,
        )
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
    if len(parts) < 2:
        return "Usage: /addquote line1 | line2 | optional_caption"
    line1, line2 = parts[0], parts[1]
    caption = parts[2] if len(parts) > 2 else f"{line1} {line2}\n\n#reelsindia #mindset"
    from db import set_status
    today = _utcnow().astimezone(tz).date().isoformat()
    slot = cfg["slots"][0]
    when = dt.datetime.fromisoformat(today).replace(
        hour=int(slot.split(":")[0]), minute=int(slot.split(":")[1]), tzinfo=tz
    )
    if when <= _utcnow():
        when += dt.timedelta(days=1)
    db.execute(
        "INSERT INTO reels(day,slot,line1,line2,caption,publish_at,status,updated_at,topic,mood,reel_format,tag_text,first_comment) "
        "VALUES(?,?,?,?,?,'pending',?,?,?,?,?,?,?)",
        (
            today, slot, line1, line2, caption,
            _utcnow_iso(), _utcnow_iso(),
            "Manual", "dark", "standard", "MANUAL ADD", "",
        ),
    )
    db.commit()
    return f"✅ Naya quote add kar diya queue mein: '{line1} / {line2}'"


def _cmd_preview(cfg, db, arg):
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
    chat = str(cfg.get("telegram_chat_id") or "")
    if not tok or not chat:
        return "Telegram token/chat configure nahi hai."

    with tempfile.TemporaryDirectory() as td:
        png = _os.path.join(td, "preview.png")
        mr.create_quote_image(
            row["line1"], row["line2"], png,
            tag_text=row["tag_text"] or f"REMINDER #{row['id']:02d}",
        )
        try:
            with open(png, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{tok}/sendPhoto",
                    data={"chat_id": chat, "caption": f"🔍 Preview Reel #{row['id']}\n{row['line1']} / {row['line2']}"[:1000]},
                    files={"photo": ("preview.png", f)},
                    timeout=30,
                )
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


def _fmt_local(iso, tz):
    try:
        return dt.datetime.fromisoformat(iso).astimezone(tz).strftime("%d %b %H:%M")
    except Exception:
        return iso or ""
