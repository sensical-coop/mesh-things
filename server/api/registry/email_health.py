"""Whether registry's emails are reaching the mail server, for the status route and the monitor.

Every send records its outcome in Redis: the last success and the last failure, and
one entry per send in a sorted set trimmed to a day, so a count needs no scan.

It also counts the mail server's outage failures in a row (it could not be reached, or
did not answer in time). After PAUSE_AFTER_FAILURES of them, alarm emails pause for a delay
that doubles with every further failure, so an outage at the mail provider is not met with
a send attempt for every alarm.
"""
import time
import uuid
from smtplib import SMTPConnectError, SMTPException, SMTPServerDisconnected

import redis
from django.conf import settings

HEALTH_KEY = "registry:email-health"
SENT_KEY = "registry:email-sent"
FAILED_KEY = "registry:email-failed"
WINDOW_S = 24 * 3600
# An SMTP error can carry the whole server reply; the status route needs the gist.
ERROR_MAX_CHARS = 300
PAUSE_AFTER_FAILURES = 3
PAUSE_MIN_S = 60
PAUSE_MAX_S = 3600

_redis = None


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.CACHES["default"]["LOCATION"], decode_responses=True)
    return _redis


def is_outage(error: Exception) -> bool:
    """Whether a send failed because the mail server could not be reached or did not answer.

    A refusal, such as a rejected recipient, means the server is up.
    """
    if isinstance(error, (SMTPServerDisconnected, SMTPConnectError)):
        return True
    return isinstance(error, OSError) and not isinstance(error, SMTPException)


def _record(key: str, fields: dict, now: float, outage: bool) -> None:
    pipe = _client().pipeline()
    pipe.hset(HEALTH_KEY, mapping=fields)
    if outage:
        pipe.hincrby(HEALTH_KEY, "failures_in_a_row", 1)
    else:
        pipe.hset(HEALTH_KEY, "failures_in_a_row", 0)
    pipe.zadd(key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
    pipe.zremrangebyscore(key, "-inf", now - WINDOW_S)
    pipe.expire(key, WINDOW_S)
    pipe.execute()


def record_sent(template: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    _record(SENT_KEY, {"last_sent_at": now, "last_sent_template": template}, now, outage=False)


def record_failed(template: str, error: Exception, now: float | None = None) -> None:
    now = time.time() if now is None else now
    message = f"{type(error).__name__}: {error}"[:ERROR_MAX_CHARS]
    _record(FAILED_KEY, {"last_failed_at": now, "last_failed_template": template, "last_error": message}, now, outage=is_outage(error))


# Sorted set per recipient of when the alarm emails of the last day were sent.
RECIPIENT_KEY_PREFIX = "registry:alarm-emails:"


def record_recipient(email: str, now: float | None = None) -> None:
    """Count an alarm email sent to `email`."""
    now = time.time() if now is None else now
    key = RECIPIENT_KEY_PREFIX + email.lower()
    pipe = _client().pipeline()
    pipe.zadd(key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
    pipe.zremrangebyscore(key, "-inf", now - WINDOW_S)
    pipe.expire(key, WINDOW_S)
    pipe.execute()


def recipient_full_until(email: str, limit: int, adding: int = 0, now: float | None = None) -> float | None:
    """When `email` may get another alarm email, or None when it may now.

    Args:
        limit: Alarm emails allowed in any 24 hours. 0 never limits.
        adding: Count this many more, as if sent now.
    """
    if limit <= 0:
        return None
    now = time.time() if now is None else now
    recent = _client().zrangebyscore(RECIPIENT_KEY_PREFIX + email.lower(), f"({now - WINDOW_S}", "+inf", withscores=True)
    sent = [score for _, score in recent] + [now] * adding
    return sent[-limit] + WINDOW_S if len(sent) >= limit else None


def paused_until(now: float | None = None) -> float | None:
    """When alarm emails may be tried again, or None when they are not paused."""
    now = time.time() if now is None else now
    health = _client().hgetall(HEALTH_KEY)
    failures = int(health.get("failures_in_a_row") or 0)
    if failures < PAUSE_AFTER_FAILURES or not health.get("last_failed_at"):
        return None
    delay = min(PAUSE_MIN_S * 2 ** (failures - PAUSE_AFTER_FAILURES), PAUSE_MAX_S)
    until = float(health["last_failed_at"]) + delay
    return until if until > now else None


def summary(now: float | None = None) -> dict:
    """Last success and failure, how many of each in the last day, and whether sending works.

    `ok` is false while the most recent send failed: one success afterwards clears it.
    """
    now = time.time() if now is None else now
    r = _client()
    health = r.hgetall(HEALTH_KEY)
    last_sent = float(health["last_sent_at"]) if health.get("last_sent_at") else None
    last_failed = float(health["last_failed_at"]) if health.get("last_failed_at") else None
    return {
        "ok": last_failed is None or (last_sent is not None and last_sent > last_failed),
        "last_sent_at": last_sent,
        "last_sent_template": health.get("last_sent_template"),
        "last_failed_at": last_failed,
        "last_failed_template": health.get("last_failed_template"),
        "last_error": health.get("last_error"),
        "sent_24h": r.zcount(SENT_KEY, now - WINDOW_S, "+inf"),
        "failed_24h": r.zcount(FAILED_KEY, now - WINDOW_S, "+inf"),
    }
