"""Base Publisher, Independent Circuit Breakers & Platform Metadata Adapter (#0508, Phase 4)."""
import re
import time

from logging_setup import logger, redact_secrets

# Independent circuit breakers keyed per platform (#0501-#0513)
_PLATFORM_CBS = {}


class CircuitBreaker:
    """Isolated circuit breaker so one platform's API outage never stalls others."""

    def __init__(self, platform, max_failures=3, cooldown_sec=6 * 3600):
        self.platform = platform
        self.max_failures = max_failures
        self.cooldown_sec = cooldown_sec
        self.failures = 0
        self.paused_until = 0.0

    def is_open(self):
        return self.paused_until > 0 and time.time() < self.paused_until

    def record_success(self):
        self.failures = 0
        self.paused_until = 0.0

    def record_failure(self, err=""):
        self.failures += 1
        logger.warning("[%s CB] failure #%d: %s", self.platform, self.failures, redact_secrets(str(err)[:160]))
        if self.failures >= self.max_failures:
            self.paused_until = time.time() + self.cooldown_sec


def get_circuit_breaker(platform):
    if platform not in _PLATFORM_CBS:
        _PLATFORM_CBS[platform] = CircuitBreaker(platform)
    return _PLATFORM_CBS[platform]


class PlatformAdapter:
    """Transform a single quote row into native platform titles, captions & CTAs (#0508)."""

    @staticmethod
    def _clean_text(s):
        return re.sub(r"#\w+", "", str(s or "")).strip()

    @classmethod
    def adapt(cls, row, cfg, platform):
        r = dict(row)
        l1 = (r.get("line1") or "").strip()
        l2 = (r.get("line2") or "").strip()
        topic = (r.get("topic") or "Mindset").strip()
        handle = cfg.get("brand_handle", "@lensbysatendra")
        base_quote = f"{l1} {l2}".strip()

        if platform == "youtube":
            # Punchy <60-char title + #Shorts tag
            clean_t = re.sub(r"[^\w\s,'?!-]", "", base_quote).strip()
            title = (clean_t[:50].rsplit(" ", 1)[0] if len(clean_t) > 52 else clean_t) + " #Shorts"
            desc = (
                f"{l1}\n{l2}\n\n"
                f"Daily dark mindset & silence rules by {handle}.\n"
                f"Subscribe for daily deep mindset reminders.\n\n"
                f"#Shorts #{re.sub(r'[^a-zA-Z0-9]', '', topic) or 'mindset'} #hindiquotes #motivation"
            )
            return {"title": title[:95], "description": desc[:4800], "tags": ["Shorts", "mindset", "hindiquotes", topic[:25]]}

        if platform == "facebook":
            cap = f"{l1}\n{l2}\n\nKya aap is baat se agree karte ho? Comment me batao 👇\nFollow {handle} for daily reminders."
            return {"description": cap[:2000], "title": l1[:90]}

        if platform == "threads":
            # Native conversational zero-hashtag style
            body = f"{l1}\n{l2}\n\nHonest thought — does this hit true for you?"
            return {"text": body[:480]}

        if platform == "pinterest":
            desc = f"{base_quote} | Deep {topic} Quotes & Mindset Reminders by {handle}. Save for later."
            return {"title": f"{l1[:70]} — {topic}", "description": desc[:480]}

        if platform == "linkedin":
            body = (
                f"{l1}\n{l2}\n\n"
                f"Most people chase noise while silent execution compounds quietly.\n"
                f"Topic: {topic} — what's one boundary you're protecting this week?"
            )
            return {"text": body[:1200], "title": f"Mindset Rule: {l1[:65]}"}

        return {"text": cls._clean_text(r.get("caption") or base_quote)}


class BasePublisher:
    platform = "base"

    def is_configured(self, cfg):
        return False

    def publish(self, row, media_url, cfg, db=None, local_video_path=None):
        cb = get_circuit_breaker(self.platform)
        if cb.is_open():
            return {"ok": False, "skipped": True, "reason": "circuit_breaker_open"}
        if not self.is_configured(cfg):
            return {"ok": False, "skipped": True, "reason": "unconfigured"}
        try:
            res = self._publish_impl(row, media_url, cfg, local_video_path=local_video_path)
            if res.get("ok"):
                cb.record_success()
            elif not res.get("skipped"):
                cb.record_failure(res.get("error", "unknown"))
            return res
        except Exception as e:
            cb.record_failure(e)
            return {"ok": False, "error": redact_secrets(str(e)[:240])}

    def _publish_impl(self, row, media_url, cfg, local_video_path=None):
        raise NotImplementedError
