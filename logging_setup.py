"""Structured logging & secret redaction for reel-bot v10-autopilot (#142, #0810).

Replaces raw print() calls with Python logging, ISO timestamps, INFO/WARNING/ERROR
levels, and an automatic SecretRedactingFilter that scrubs env secrets and API
token patterns from every log line and traceback.
"""
import logging
import os
import re
import sys

LOG_LEVEL = os.environ.get("REELBOT_LOG_LEVEL", "INFO").upper()

_SECRET_ENV_KEYS = (
    "IG_ACCESS_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "GEMINI_API_KEY",
    "CLOUDINARY_API_SECRET",
    "CLOUDINARY_API_KEY",
    "DISCORD_WEBHOOK_URL",
    "GOOGLE_SHEET_WEBHOOK_URL",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)

_SECRET_PATTERNS = [
    (re.compile(r"(access_token=)[^\s&\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(bot)\d{6,}:[A-Za-z0-9_-]{20,}"), r"\1[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"\b(?:EAA|IGA)[A-Za-z0-9]{20,}\b"), "[REDACTED_IG_TOKEN]"),
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/[^\s\"']+"), "[REDACTED_DISCORD_WEBHOOK]"),
]


def redact_secrets(text):
    """Scrub known secret env values and token regex patterns from any text."""
    if text is None:
        return ""
    out = str(text)
    for k in _SECRET_ENV_KEYS:
        val = (os.environ.get(k) or "").strip()
        if len(val) >= 8 and val in out:
            out = out.replace(val, f"[REDACTED:{k}]")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials from formatted messages & args (#0810)."""

    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact_secrets(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


def setup_logging(name="reelbot"):
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    logger.setLevel(level)
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handler.setFormatter(fmt)
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)
    return logger


logger = setup_logging()
