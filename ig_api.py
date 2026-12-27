"""Instagram Graph API client with shared Session, exponential backoff, rate-limit
guard, circuit breaker, and token redaction.

Implements (#83) shared requests.Session + urllib3 Retry, (#90) Meta hourly
rate-limit guard via X-App-Usage headers, (#174) daily circuit breaker on
4xx/actionblock errors, (#92) token redaction from exception logs, (#177)
account-status/permission audit, (#178) graceful degradation of secondary
scopes, and (#26/#27/#28/#29) explicit thumb_offset, share_to_feed, audio_name,
location_id on publish.
"""
import datetime as dt
import json
import logging
import time
from urllib3.util.retry import Retry

import requests

from logging_setup import logger


class IgApiError(RuntimeError):
    def __init__(self, message, code=None, subcode=None):
        super().__init__(message)
        self.code = code
        self.subcode = subcode


class TokenError(Exception):
    pass


def calc_north_star_breakdown(views, likes, comments, shares, saved, followers_gain, reach=None, completion_pct=None):
    """Phase 3 North-Star scoring: Sends-Per-Reach weighted 40% (#0403, #0602)."""
    denom = int(reach) if (reach is not None and int(reach) > 0) else max(int(views or 0), 1)
    share_rate = round(((shares or 0) / denom) * 100.0, 3)
    save_rate = round(((saved or 0) / denom) * 100.0, 3)
    comment_rate = round(((comments or 0) / denom) * 100.0, 3)
    comp = float(completion_pct) if completion_pct is not None else 0.0
    follow_eff = ((followers_gain or 0) / denom) * 1000.0
    # 40% share_rate + 25% completion + 20% save_rate + 15% follow/comment signal
    composite = (
        0.40 * min(share_rate * 20.0, 100.0)
        + 0.25 * min(comp / 1.2, 100.0)
        + 0.20 * min(save_rate * 15.0, 100.0)
        + 0.15 * min(follow_eff * 10.0 + comment_rate * 10.0, 100.0)
    )
    return {
        "share_rate": share_rate,
        "save_rate": save_rate,
        "completion_pct": round(comp, 2) if completion_pct is not None else None,
        "north_star_score": round(composite, 2),
    }


def calc_viral_rate_score(views, likes, comments, shares, saved, followers_gain, reach=None, completion_pct=None):
    """#73/#0403: Sends-Per-Reach (40%) + completion/saves + log(views) score."""
    import math
    v = views or 0
    if v <= 0:
        return 0
    denom = max(int(reach or 0), int(v), 1)
    sends_per_reach = (shares or 0) / denom
    save_rate = (saved or 0) / denom
    comment_rate = (comments or 0) / denom
    comp_bonus = (float(completion_pct) / 100.0) * 600 if completion_pct else 0.0
    log_views = math.log10(v + 1)
    # 40% weighting via sends_per_reach multiplier (3200 vs 1500/800)
    return int(
        sends_per_reach * 3200
        + save_rate * 1600
        + comment_rate * 800
        + comp_bonus
        + (followers_gain or 0) * 10
        + log_views * 25
    )

HTTP_OK = range(200, 300)

# --- Module-level shared session (#83 connection pooling + retry) ---
_SESSION = None


def _build_session():
    s = requests.Session()
    retries = Retry(
        total=5,
        backoff_factor=1.0,  # #83 / #159 exponential backoff with jitter
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"],
        raise_on_status=False,
    )
    adapter = requests.adapters.HTTPAdapter(max_retries=retries, pool_connections=8, pool_maxsize=8)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def session():
    global _SESSION
    if _SESSION is None:
        _SESSION = _build_session()
    return _SESSION


# --- Rate-limit guard state (#90) ---
_RATE_STATE = {
    "remaining": None,
    "reset_at": 0.0,
    "throttled_until": 0.0,
}

# --- Circuit-breaker state (#174) ---
_CB = {
    "consecutive_failures": 0,
    "paused_until": 0.0,
    "alert_day": None,
}


def _redact(token):
    if not token:
        return ""
    return token[:6] + "…" + token[-4:] if len(token) > 10 else "***"


def ig_request(method, cfg, token, path, api_version=None, **kw):
    """Wrapper around the shared session with rate-limit guard, backoff, and
    token redaction. Returns parsed JSON or raises IgApiError/TokenError."""
    host = cfg.get("_host", "graph.instagram.com")
    ver = cfg["api_version"] if api_version is None else api_version
    prefix = f"{ver}/" if ver else ""
    url = f"https://{host}/{prefix}{path}"

    # #90: throttle analytics when usage > meta_rate_limit_pct
    now = time.time()
    if _RATE_STATE["throttled_until"] and now < _RATE_STATE["throttled_until"]:
        raise IgApiError("Meta rate-limit throttle active", code=429)

    headers = {"Authorization": f"Bearer {token}"}
    if "headers" in kw:
        headers.update(kw.pop("headers"))

    try:
        r = session().request(method, url, headers=headers, timeout=60, **kw)
    except requests.RequestException as e:
        logger.warning("IG request network error for %s: %s", _safe_path(path), e)
        raise IgApiError(f"network error: {e}") from e

    # #90 read X-App-Usage / X-Business-Use-Case-Usage headers
    _update_rate_state(r.headers, cfg)

    try:
        data = r.json()
    except ValueError:
        raise IgApiError(f"Instagram bad response: {r.text[:300]}")

    if r.status_code >= 400 or "error" in data:
        err = data.get("error", data)
        if isinstance(err, dict):
            code = err.get("code")
            subcode = err.get("error_subcode")
            msg = json.dumps(err)[:400]
            logger.warning("IG API error %s on %s: %s", code, _safe_path(path), _redact_str(msg, token))
            if code == 190:
                raise TokenError(msg)
            if code in (10, 200) or _is_actionblock(err):
                _record_cb_failure(cfg)
                raise IgApiError(f"Instagram error: {msg}", code=code, subcode=subcode) from None
            raise IgApiError(f"Instagram error: {msg}", code=code, subcode=subcode) from None
        raise IgApiError(f"Instagram error: {json.dumps(err)[:400]}")
    return data


def _safe_path(path):
    # redact any access_token query param from logs (#92)
    import re

    return re.sub(r"access_token=[^&]+", "access_token=***", str(path))


def _redact_str(s, token=None):
    import re

    out = re.sub(r"access_token=[^&]+", "access_token=***", str(s))
    if token and len(token) > 6:
        out = out.replace(token, _redact(token))
    return out


def _update_rate_state(headers, cfg=None):
    usage = (
        headers.get("X-App-Usage")
        or headers.get("x-app-usage")
        or headers.get("X-Business-Use-Case-Usage")
        or headers.get("x-business-use-case-usage")
    )
    pct = None
    if usage:
        try:
            if isinstance(usage, str):
                usage = json.loads(usage)
            if isinstance(usage, dict):
                # X-App-Usage: {"call_count": 12, "total_cputime": 8, "total_time": 10}
                if isinstance(usage.get("call_count"), (int, float)):
                    pct = max(
                        float(usage.get("call_count", 0)),
                        float(usage.get("total_cputime", 0)),
                        float(usage.get("total_time", 0)),
                    )
                elif isinstance(usage.get("call_count"), dict):
                    pct = usage["call_count"].get("percentage")
                else:
                    # X-Business-Use-Case-Usage: {"<id>": [{"call_count": 12, ...}]}
                    for v in usage.values():
                        if isinstance(v, list) and v and isinstance(v[0], dict):
                            pct = max(
                                float(v[0].get("call_count", 0)),
                                float(v[0].get("total_cputime", 0)),
                                float(v[0].get("total_time", 0)),
                            )
                            break
        except Exception:
            pct = None
    threshold = int((cfg or {}).get("meta_rate_limit_pct", 75))
    if pct is not None:
        _RATE_STATE["remaining"] = max(0, 100 - pct)
        _RATE_STATE["reset_at"] = time.time() + 3600
        if pct >= threshold:
            _RATE_STATE["throttled_until"] = time.time() + 1800
            logger.warning(
                "Meta rate-limit usage %s%% >= %s%% — throttling analytics for ~30min", pct, threshold
            )
        else:
            _RATE_STATE["throttled_until"] = 0


def _is_actionblock(err):
    msg = json.dumps(err).lower()
    return any(k in msg for k in ("actionblock", "action blocked", "please try again later", "rate"))


def _record_cb_failure(cfg):
    _CB["consecutive_failures"] += 1
    if _CB["consecutive_failures"] >= 4:
        _CB["paused_until"] = time.time() + 12 * 3600  # 12h pause (#174)
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        if _CB["alert_day"] != today:
            _CB["alert_day"] = today
            from telegram_bot import notify  # imported lazily to avoid cycles

            notify(
                cfg,
                "🚨 CIRCUIT BREAKER: 4+ consecutive IG 4xx/actionblock errors. "
                "Autopilot paused for 12h. Check token/scopes.",
            )


def cb_paused():
    return _CB["paused_until"] and time.time() < _CB["paused_until"]


def cb_reset():
    _CB["consecutive_failures"] = 0
    _CB["paused_until"] = 0.0


# ---------------- Publishing payload with explicit growth fields (#26-29) ----------------

def build_media_payload(row, cfg):
    """Build the /media creation JSON with explicit thumb_offset, share_to_feed,
    audio_name, and optional location_id (#26, #27, #28, #29)."""
    row = dict(row)
    caption = (row.get("caption") or "")[:2200]
    payload = {
        "media_type": "REELS",
        "video_url": row["video_url"],
        "caption": caption,
        # #27 / #0406 strategic share_to_feed toggle
        "share_to_feed": bool(row.get("share_to_feed", True)),
        # #28 branded audio metadata
        "audio_name": f'{cfg.get("brand_handle", "@lensbysatendra")} - {row.get("mood") or "mindset"}',
    }
    if row.get("cover_url"):
        payload["cover_url"] = row["cover_url"]
    else:
        # #26 fallback thumbnail at 2.5s when explicit cover_url isn't provided
        payload["thumb_offset"] = 2500
    # #29 optional location tagging for regional Explore discovery
    loc = (cfg.get("location_id") or row.get("location_id") or "").strip()
    if loc:
        payload["location_id"] = loc
    return payload


# ---------------- Followers / metrics ----------------

def fetch_followers_count(cfg, token):
    ig_id = cfg.get("ig_user_id") or "me"
    try:
        data = ig_request("GET", cfg, token, f"{ig_id}", params={"fields": "followers_count"})
        val = data.get("followers_count")
        return int(val) if val is not None else None
    except TokenError:
        raise
    except Exception as e:
        logger.warning("followers_count fetch fail: %s", _redact_str(str(e)[:160]))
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
    """Fetch views/likes/comments/shares/saved/reach/follows/permalink plus #71 avg
    watch time. Retries fallback view aliases when views==0 (#0430, retry-on-zero)."""
    from db import kv_get, kv_set

    out = {
        "views": None, "likes": None, "comments": None,
        "shares": None, "saved": None, "reach": None,
        "follows": None, "avg_watch_time_ms": None,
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
        logger.warning("media fields fail %s: %s", media_id, _redact_str(str(e)[:200]))

    cur_ver = cfg["api_version"]
    host = cfg.get("_host", "graph.instagram.com")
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
                    if out["views"] is None or val > out["views"]:
                        out["views"] = val
                    break
            if out["views"] is not None:
                views_err = None
                if out["views"] > 0:
                    break
        except TokenError:
            raise
        except Exception as e:
            if views_err is None:
                views_err = str(e)[:260]
            logger.warning("insights '%s'@%s fail %s: %s", v_metric, api_ver or "unver", media_id, _redact_str(str(e)[:220]))
            if _is_permission_error(e):
                perm_blocked = True
                break

    if out["views"] in (None, 0) and not perm_blocked:
        try:
            mv = ig_request("GET", cfg, token, f"{media_id}", params={"fields": "view_count"})
            vc = _to_int(mv.get("view_count"))
            if vc is not None and (out["views"] is None or vc > out["views"]):
                out["views"] = vc
                views_err = None
        except TokenError:
            raise
        except Exception:
            pass

    # #72 reach-to-followers ratio & #71 avg watch time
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
            logger.warning("insights secondary fail %s: %s", media_id, _redact_str(str(e)[:220], token))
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

        # #71 optional Reels avg watch time (ms)
        try:
            ins_wt = ig_request(
                "GET", cfg, token, f"{media_id}/insights",
                params={"metric": "ig_reels_avg_watch_time"},
            )
            for item in ins_wt.get("data", []):
                val = _extract_insight_val(item)
                if val is not None:
                    out["avg_watch_time_ms"] = val
                    break
        except TokenError:
            raise
        except Exception:
            pass

        # #0430 optional direct follows gained from this reel
        try:
            ins_fol = ig_request(
                "GET", cfg, token, f"{media_id}/insights",
                params={"metric": "follows"},
            )
            for item in ins_fol.get("data", []):
                val = _extract_insight_val(item)
                if val is not None:
                    out["follows"] = val
                    break
        except TokenError:
            raise
        except Exception:
            pass

    if out["views"] is None and views_err:
        out["insights_error"] = views_err
    return out
