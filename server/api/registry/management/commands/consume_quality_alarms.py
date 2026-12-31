"""Background worker: emails a device's owner when a quality alarm is triggered.

  python manage.py consume_quality_alarms

Consumes mesh.telemetry.alarms.v1:
- the stream checks (flat_value and range from pattern_detection_consumer, absence from run_absence_detection)
- quality_worker's batch checks (completeness).

The first alarm on a device is emailed and opens a window of
REGISTRY__ALARM_EMAIL_COOLDOWN_SECONDS (or the owner's own
`alarm_email_cooldown_seconds`). Every later alarm on that device, from any
rule, is held in Redis and sent as one summary when the window closes. A cooldown
of 0 emails every alarm. An alarm whose rule was deleted or paused since, or whose
device is no longer allowed, is not emailed, nor kept in a summary.

Exceptions:
- A `critical` alarm is emailed straight away, even during an open window, once per
  rule and window. Further ones of the same rule wait for the summary.
- `absence` is emailed straight away, even during an open window, since a
  device going silent alarms only once. At most one is emailed per rule per
  ABSENCE_EMAIL_INTERVAL_SECONDS, unless its owner was told in between that it
  publishes again; later ones are treated like `repeat`, so a device publishing
  slower than configured does not email all day.
- Alarms marked `repeat` re-raise a condition already emailed when it started.
  They are counted in an open window's summary. Outside a window, one is emailed
  as a reminder once REGISTRY__ALARM_REMINDER_HOURS (default 24, 0 for never)
  have passed since the condition was last emailed, so a long silence means the
  device is fine rather than that alarms stopped. When their rule became `critical`
  since that email, they are emailed like a new critical alarm.
- Alarms marked `replay` come from history being reprocessed, not from a
  device reporting now, and are never emailed.

A recipient gets at most REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_DAY of these emails
in any 24 hours, the last quarter only about critical alarms. An alarm over that is held
for its device's summary, which waits until the recipient may get another.

An absence that is emailed is remembered in Redis, so run_absence_detection
emails the owner once the device publishes again (send_back_online_email).

When the mail server fails, nothing is sent again straight away. A summary that
fails stays open and is retried after a delay that doubles each time, up to an hour,
with the same Message-ID, and the alarms that arrive meanwhile join it. A first
alarm email that fails is held the same way, so the device gets one summary once
sending works again rather than one email per alarm.
"""
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone

import redis
import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.migrations.recorder import MigrationRecorder

from kafka import KafkaConsumer

from mesh_things.detectors import ABSENCE, COMPLETENESS, CRITICAL, FLAT_VALUE
from registry.alarm_text import alarm_sentence, alarm_title, duration, when, when_between
from registry.consumer_loop import consume_forever
from registry.emailing import EmailPaused, console_url, default_alarm_email_cooldown_seconds, send_templated_email
from registry.models import AlarmRule, Device

log = structlog.get_logger()

# Server-wide default; an owner's own `alarm_email_cooldown_seconds` overrides this.
ALARM_EMAIL_COOLDOWN_SECONDS = default_alarm_email_cooldown_seconds()

# Sorted set of open windows ("<mesh_id>:<device_id>"), scored by when each closes.
WINDOWS_KEY = "registry:alarm-windows"
# Hash per window of rule id -> what its alarms held for the summary add up to.
HELD_KEY_PREFIX = "registry:alarm-rule-held:"
# The same by "<detector>|<channel>", from before alarm rules. Read once at start, to go in the next release.
CHANNEL_HELD_KEY_PREFIX = "registry:alarm-held:"
# Set per window of the critical rules already emailed during it.
CRITICAL_EMAILED_KEY_PREFIX = "registry:alarm-critical-emailed:"
# When an absence rule ("<window>|<rule id>") was last emailed.
ABSENCE_EMAILED_KEY_PREFIX = "registry:absence-emailed:"
# Hash of device key -> the absence emailed for its current silence, until it publishes again.
# While that email waits for a summary, summary_reports_silence is true.
ABSENCE_OPEN_KEY = "registry:absence-open"
ABSENCE_EMAIL_INTERVAL_SECONDS = 24 * 3600
# Sorted set per device of when its back online emails were sent, at most BACK_ONLINE_EMAILS_PER_DAY a day.
BACK_ONLINE_EMAILED_KEY_PREFIX = "registry:absence-back-emailed:"
BACK_ONLINE_EMAILS_PER_DAY = 3
# The last email of each ongoing condition ("<window>|<rule id>"), its time and severity, and
# when the condition started. Refreshed by its hourly re-raises, so it lapses once they stop.
CONDITION_KEY_PREFIX = "registry:alarm-condition:"
CONDITION_TTL_SECONDS = 2 * 24 * 3600
# Per window whose summary is waiting to be sent: attempts so far, an id for this window
# that its summaries' Message-IDs derive from, and whether the window's first email failed.
# Deleted with the window, never expired on its own.
RETRY_KEY_PREFIX = "registry:alarm-retry:"
# The registration (Device id) a window's held alarms belong to, so a device deleted and
# registered again under the same node number is never sent its predecessor's alarms.
REGISTRATION_KEY_PREFIX = "registry:alarm-registration:"
RETRY_MIN_SECONDS = 60
RETRY_MAX_SECONDS = 3600
ALARM_REMINDER_SECONDS = int(float(os.environ.get("REGISTRY__ALARM_REMINDER_HOURS", "24")) * 3600)

CRITICAL_CHIP = {"label": "Critical", "tone": "error"}
STILL_CHIP = {"label": "Still active", "tone": "warning"}
ADVICE = {
    ABSENCE: "Check that it has power and that a gateway is in range. We will email you when it is back.",
    FLAT_VALUE: "The sensor may be disconnected or broken.",
}

_redis = None


def redis_client() -> redis.Redis:
    """Raw client on the cache's Redis, for the sorted set and hashes the cache API lacks."""
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.CACHES["default"]["LOCATION"], decode_responses=True)
    return _redis


class Command(BaseCommand):
    help = "Consume mesh.telemetry.alarms.v1 and email the device owner - see module docstring."

    def handle(self, *args, **options):
        bootstrap_servers = os.environ["KAFKA_BOOTSTRAP"]
        topic = os.environ.get("PATTERN_DETECTION__ALARMS_TOPIC", "mesh.telemetry.alarms.v1")
        consumer = KafkaConsumer(
            bootstrap_servers=bootstrap_servers,
            group_id="registry-quality-alarms-group",
            enable_auto_commit=False,
            auto_offset_reset="latest", # avoid bursting
        )
        consumer.subscribe([topic])
        self.adopt_channel_held()
        log.info("Starting quality-alarms consumer", topic=topic)
        consume_forever(consumer, self._handle_record, "handle quality alarm", tick=self.flush_due_windows)

    @staticmethod
    def adopt_channel_held() -> None:
        """Move the alarms the previous version held to the rules copied from their settings."""
        r = redis_client()
        for key in r.scan_iter(match=CHANNEL_HELD_KEY_PREFIX + "*"):
            window = key.removeprefix(CHANNEL_HELD_KEY_PREFIX)
            mesh_id, device_id = window.rsplit(":", 1)
            by_field = Command._copied_rules(mesh_id, device_id)
            pipe = r.pipeline()
            for field, raw in r.hgetall(key).items():
                rule = by_field.get(field)
                if rule is None:
                    continue
                entry = {**json.loads(raw), "detector": rule.detector, "channel": rule.channel, "severity": rule.severity}
                pipe.hsetnx(HELD_KEY_PREFIX + window, str(rule.pk), json.dumps(entry))
            pipe.delete(key)
            pipe.execute()

    @staticmethod
    def _copied_rules(mesh_id: str, device_id: int | str) -> dict[str, AlarmRule]:
        """The active rules copied from a device's previous settings, by "<detector>|<channel>"."""
        # Rules created since then are not copies, even when they share a channel with one.
        copied_at = MigrationRecorder.Migration.objects.get(
            app="registry", name__endswith="_copy_alarm_rules"
        ).applied
        rules = AlarmRule.objects.select_related("measurement__measurement_type").filter(
            device__mesh_id=mesh_id, device__device_id=int(device_id), device__is_allowed=True,
            is_enabled=True, created_at__lte=copied_at,
        )
        return {f"{rule.detector}|{rule.channel or ''}": rule for rule in rules}

    @staticmethod
    def _handle_record(value: bytes) -> None:
        Command._handle(json.loads(value))

    @staticmethod
    def _handle(event: dict, now: float | None = None) -> None:
        now = time.time() if now is None else now
        detector = event.get("detector")
        if event.get("replay"):
            log.debug("Skipping replayed alarm", detector=detector)
            return
        mesh_id, device_id, rule_id = event.get("mesh_id"), event.get("device_id"), event.get("rule_id")
        if not detector or not mesh_id or device_id is None:
            log.debug("Skipping unroutable alarm", detector=detector)
            return
        if not rule_id:
            # Queued by the version from before alarm rules, to go in the next release.
            copied = Command._copied_rules(mesh_id, device_id).get(f"{detector}|{event.get('channel') or ''}")
            if copied is None:
                log.info("Alarm without a rule, skipping", mesh_id=mesh_id, device_id=device_id, detector=detector)
                return
            rule_id = str(copied.pk)
            event = {**event, "rule_id": rule_id, "severity": copied.severity}

        rule = (
            AlarmRule.objects.select_related("device__mesh__owner", "measurement__measurement_type")
            .filter(pk=rule_id, is_enabled=True, device__is_allowed=True)
            .filter(device__mesh_id=mesh_id, device__device_id=int(device_id))
            .first()
        )
        if rule is None:
            # Deleted or paused between the alarm trigger and now?
            log.info("Alarm without an active rule, skipping", mesh_id=mesh_id, device_id=device_id, rule_id=rule_id)
            return
        device = rule.device
        owner = device.mesh.owner
        if not owner.email or not owner.is_active:
            log.info("Owner has no verified email, skipping", owner_id=str(owner.id))
            return

        cooldown_seconds = owner.alarm_email_cooldown_seconds
        if cooldown_seconds is None:
            cooldown_seconds = ALARM_EMAIL_COOLDOWN_SECONDS

        window = f"{device.mesh_id}:{device.device_id}"
        repeat = bool(event.get("repeat"))
        if not repeat:
            Command._restart(window, event)
        absence_key = f"{ABSENCE_EMAILED_KEY_PREFIX}{window}|{rule_id}"
        if detector == ABSENCE and not repeat:
            last_emailed = redis_client().get(absence_key)
            repeat = last_emailed is not None and now - float(last_emailed) < ABSENCE_EMAIL_INTERVAL_SECONDS
            if not repeat:
                redis_client().set(absence_key, now, ex=ABSENCE_EMAIL_INTERVAL_SECONDS)
        critical = event.get("severity") == CRITICAL
        if repeat and critical and detector != ABSENCE and Command._was_warning(window, event):
            repeat = False
        elif repeat and not critical:
            Command._lower_severity(window, event)
        opened, urgent = False, detector == ABSENCE
        if cooldown_seconds > 0:
            r = redis_client()
            closes_at = r.zscore(WINDOWS_KEY, window)
            if closes_at is not None and closes_at <= now:
                # The tick hasn't closed it yet, so close it before opening a new one.
                closes_at = Command._close_or_postpone(window, now)
            urgent = urgent or (critical and not r.sismember(CRITICAL_EMAILED_KEY_PREFIX + window, rule_id))
            # While the window's summary is failing, even an urgent alarm waits for it.
            retrying = closes_at is not None and r.hexists(RETRY_KEY_PREFIX + window, "attempts")
            if closes_at is not None and (repeat or not urgent or retrying):
                Command._hold(window, event, str(device.pk), silence=None if repeat else _silence(event))
                log.debug("Alarm held for the summary", window=window, detector=detector)
                return
            if closes_at is None and not repeat:
                # Left behind by a worker that closed the window without it, as after a rollback.
                r.delete(RETRY_KEY_PREFIX + window, CRITICAL_EMAILED_KEY_PREFIX + window)
                r.zadd(WINDOWS_KEY, {window: now + cooldown_seconds})
                opened = True
        if repeat:
            if detector != ABSENCE and Command._reminder_due(window, event, now):
                try:
                    Command._send_alarm_email(rule, event, cooldown_seconds, since=Command._since(window, event), reminder=True)
                except Exception as e:
                    if cooldown_seconds <= 0:
                        raise
                    Command._defer(window, event, str(device.pk), now, e, schedule=True)
                    log.warning("Alarm reminder not sent, held for the summary", window=window, detector=detector, error=str(e))
                    return
                Command._remember(window, event, now)
                return
            log.debug("Repeat of an alarm already emailed, not sent", detector=detector)
            return

        try:
            Command._send_alarm_email(rule, event, cooldown_seconds)
            Command._remember(window, event, now)
            if critical and cooldown_seconds > 0:
                # Deleted with the window, whose length the owner may change while it is open.
                redis_client().sadd(CRITICAL_EMAILED_KEY_PREFIX + window, rule_id)
        except Exception as e:
            if cooldown_seconds <= 0:
                if detector == ABSENCE:
                    redis_client().delete(absence_key)
                raise
            Command._defer(window, event, str(device.pk), now, e, schedule=opened or urgent)
            log.warning("Alarm email not sent, held for the summary", window=window, detector=detector, error=str(e))

    @staticmethod
    def _defer(window: str, event: dict, registration: str, now: float, error: Exception, schedule: bool) -> None:
        """Hold an alarm whose email was not sent, for the window's summary.

        With `schedule`, the window is moved to its next try first, so a failure while
        holding leaves an empty window rather than an alarm that nothing will send. A
        pause or a reached daily limit is waited for without counting as an attempt.
        """
        if schedule:
            if isinstance(error, EmailPaused):
                r = redis_client()
                r.hset(RETRY_KEY_PREFIX + window, "first_unsent", 1)
                # Never later than its close, when a summary of critical alarms may still be sent.
                r.zadd(WINDOWS_KEY, {window: error.until}, lt=True)
            else:
                Command._retry_later(window, now, first_unsent=True)
        Command._hold(window, event, registration, silence=_silence(event))

    @staticmethod
    def _condition_key(window: str, event: dict) -> str:
        return f"{CONDITION_KEY_PREFIX}{window}|{event['rule_id']}"

    @staticmethod
    def _since(window: str, event: dict) -> str | None:
        raw = redis_client().get(Command._condition_key(window, event))
        return json.loads(raw).get("since") if raw else None

    @staticmethod
    def _restart(window: str, event: dict) -> None:
        """Note that a condition still remembered had ended and starts again now."""
        r = redis_client()
        key = Command._condition_key(window, event)
        if raw := r.get(key):
            r.set(key, json.dumps({**json.loads(raw), "since": event.get("triggered_at")}), keepttl=True, xx=True)

    @staticmethod
    def _was_warning(window: str, event: dict) -> bool:
        """Whether an ongoing condition was held or emailed as a warning only, before its rule became critical."""
        r = redis_client()
        records = (r.hget(HELD_KEY_PREFIX + window, event["rule_id"]), r.get(Command._condition_key(window, event)))
        severities = [json.loads(raw).get("severity") for raw in records if raw]
        return bool(severities) and CRITICAL not in severities

    @staticmethod
    def _lower_severity(window: str, event: dict) -> None:
        """Note that a condition emailed as critical is a warning now, so that raising its rule again is emailed."""
        r = redis_client()
        key = Command._condition_key(window, event)
        record = json.loads(r.get(key) or "{}")
        if record.get("severity") == CRITICAL:
            r.set(key, json.dumps({**record, "severity": event.get("severity")}), keepttl=True)

    @staticmethod
    def _remember(window: str, event: dict, now: float) -> None:
        """Note that the condition was just emailed, keeping when it started."""
        since = Command._since(window, event) or event.get("triggered_at")
        value = json.dumps({"emailed_at": now, "since": since, "severity": event.get("severity")})
        redis_client().set(Command._condition_key(window, event), value, ex=CONDITION_TTL_SECONDS)

    @staticmethod
    def _reminder_due(window: str, event: dict, now: float) -> bool:
        """Whether a re-raise should be emailed as a reminder.

        A condition with no record started before this was tracked, as after an
        upgrade, so it is reminded at once.
        """
        if ALARM_REMINDER_SECONDS <= 0:
            return False
        key = Command._condition_key(window, event)
        raw = redis_client().get(key)
        if raw is None:
            return True
        if now - json.loads(raw)["emailed_at"] >= ALARM_REMINDER_SECONDS:
            return True
        redis_client().expire(key, CONDITION_TTL_SECONDS)
        return False

    @staticmethod
    def _hold(window: str, event: dict, registration: str, silence: dict | None = None) -> None:
        """Keep an alarm for the window's summary.

        Args:
            silence: The silence an absence reports, when the summary is the email that reports it.
        """
        key = HELD_KEY_PREFIX + window
        field = event["rule_id"]
        r = redis_client()
        held_for = r.get(REGISTRATION_KEY_PREFIX + window)
        if held_for is not None and held_for != registration:
            # The device was deleted and registered again; the alarms held so far were its predecessor's.
            r.delete(key)
            # A new summary, so a new Message-ID, even if the same alarms arrive again; retries keep theirs.
            r.hdel(RETRY_KEY_PREFIX + window, "instance")
        r.set(REGISTRATION_KEY_PREFIX + window, registration)
        entry = json.loads(r.hget(key, field) or "null") or {
            "count": 0,
            # An ongoing condition started before this window.
            "first_triggered_at": (event.get("repeat") and Command._since(window, event)) or event.get("triggered_at"),
            "detector": event.get("detector"),
            "channel": event.get("channel"),
        }
        entry["severity"] = event.get("severity")
        entry["count"] += 1
        entry["last_triggered_at"] = event.get("triggered_at")
        entry["last_value"] = event.get("value")
        entry["last_window_seconds"] = event.get("window_seconds")
        entry["last_message"] = event.get("message")
        if silence is None and "silence" in entry:
            # The summary reports this later silence too, so the email that follows is about it.
            silence = _silence(event)
        if silence:
            entry["silence"] = silence
        r.hset(key, field, json.dumps(entry))
        # Recorded now, so that the time the device comes back is known even if the summary is later.
        Command._open_silence(window, silence, registration)

    @staticmethod
    def flush_due_windows(now: float | None = None) -> None:
        """Close every window that has ended, emailing a summary where alarms were held."""
        now = time.time() if now is None else now
        for window in redis_client().zrangebyscore(WINDOWS_KEY, "-inf", now):
            Command._close_or_postpone(window, now)

    @staticmethod
    def _close_or_postpone(window: str, now: float) -> float | None:
        """Close an ended window, or move its close later when its summary cannot be sent.

        Returns:
            The window's new close time, or None once it is closed.
        """
        try:
            Command._flush_window(window, now)
            return None
        except EmailPaused as e:
            # Not an attempt: nothing reached the mail server, so try again as the pause ends.
            redis_client().zadd(WINDOWS_KEY, {window: e.until})
            log.info("Alarm summary waits for the email pause to end", window=window, retry_at=e.until)
            return e.until
        except Exception as e:
            closes_at = Command._retry_later(window, now)
            log.warning("Failed to send alarm summary, retrying later", window=window, error=str(e), retry_at=closes_at)
            return closes_at

    @staticmethod
    def _retry_later(window: str, now: float, first_unsent: bool = False) -> float:
        """Move a window's close to its next retry, a delay that doubles with each attempt."""
        r = redis_client()
        key = RETRY_KEY_PREFIX + window
        attempts = r.hincrby(key, "attempts", 1)
        if first_unsent:
            r.hset(key, "first_unsent", 1)
        closes_at = now + min(RETRY_MIN_SECONDS * 2 ** (attempts - 1), RETRY_MAX_SECONDS)
        r.zadd(WINDOWS_KEY, {window: closes_at})
        return closes_at

    @staticmethod
    def _flush_window(window: str, now: float | None = None) -> None:
        r = redis_client()
        held = r.hgetall(HELD_KEY_PREFIX + window)
        if held:
            Command._send_summary_email(window, held, now)
        pipe = r.pipeline()
        pipe.delete(*(
            prefix + window
            for prefix in (HELD_KEY_PREFIX, RETRY_KEY_PREFIX, REGISTRATION_KEY_PREFIX, CRITICAL_EMAILED_KEY_PREFIX)
        ))
        pipe.zrem(WINDOWS_KEY, window)
        pipe.execute()

    @staticmethod
    def _summary_message_id(window: str, held: dict) -> str:
        """The Message-ID of a window's summary with these held alarms.

        Every retry of the same content has the same ID. A summary that gained alarms in
        between gets a new one, so a server that drops repeated IDs never drops it.
        """
        r = redis_client()
        key = RETRY_KEY_PREFIX + window
        r.hsetnx(key, "instance", uuid.uuid4().hex)
        content = json.dumps([r.hget(key, "instance"), held], sort_keys=True)
        digest = hashlib.sha256(content.encode()).hexdigest()[:32]
        domain = settings.DEFAULT_FROM_EMAIL.rpartition("@")[2].strip("> ") or "localhost"
        return f"<alarm-summary.{digest}@{domain}>"

    @staticmethod
    def _send_alarm_email(
        rule: AlarmRule, event: dict, cooldown_seconds: int, since: str | None = None, reminder: bool = False
    ) -> None:
        """Email one alarm; with `reminder`, as a condition still holding since `since`."""
        device = rule.device
        owner = device.mesh.owner
        detector, value, at = rule.detector, event.get("value"), event.get("triggered_at")
        critical = event.get("severity") == CRITICAL
        title = alarm_title(rule, value, at)
        lines = [alarm_sentence(rule, value, at, window_seconds=event.get("window_seconds"), still=reminder)]
        if advice := ADVICE.get(detector):
            lines.append(advice)
        if reminder and (started := when(since)):
            lines.append(f"It started on {started}.")
        send_templated_email(
            to_email=owner.email,
            subject=f"{'Critical: ' if critical else ''}{title}{' (still active)' if reminder else ''} - {_device_label(device)}",
            template_name="quality_alarm",
            context={
                **_device_context(device),
                "title": title,
                "chips": ([CRITICAL_CHIP] if critical else []) + ([STILL_CHIP] if reminder else []),
                "lines": lines,
                "preheader": lines[0],
                "note": _note(detector, critical, reminder, cooldown_seconds),
            },
            throttled=True,
            urgent=critical,
        )
        log.info("Sent quality alarm email", detector=detector, device_id=device.device_id)
        if not reminder:
            Command._open_silence(f"{device.mesh_id}:{device.device_id}", _silence(event), str(device.pk))

    @staticmethod
    def _open_silence(window: str, silence: dict | None, registration: str) -> None:
        """Remember a silence its owner is emailed about, to tell them when the device publishes again.

        A silence remembered already keeps the time the device came back.
        """
        if not silence:
            return
        try:
            r = redis_client()
            known = json.loads(r.hget(ABSENCE_OPEN_KEY, window) or "null")
            if known is None or known["alarmed_at"] < silence["alarmed_at"]:
                r.hset(ABSENCE_OPEN_KEY, window, json.dumps({**silence, "registration": registration}))
        except redis.RedisError as e:
            # The absence is emailed or held already; only the email saying it is back is lost.
            log.warning("Absence not remembered for its back online email", window=window, error=str(e))

    @staticmethod
    def _send_summary_email(window: str, held: dict, now: float | None = None) -> None:
        mesh_id, device_id = window.rsplit(":", 1)
        device = (
            Device.objects.select_related("mesh__owner")
            .filter(mesh_id=mesh_id, device_id=int(device_id), is_allowed=True)
            .first()
        )
        if device is None:
            log.info("Summary for a deleted or rejected device, dropping", window=window)
            return
        held_for = redis_client().get(REGISTRATION_KEY_PREFIX + window)
        if held_for is not None and held_for != str(device.pk):
            log.info("Summary for a device registered again since, dropping", window=window)
            return
        owner = device.mesh.owner
        if not owner.email or not owner.is_active:
            log.info("Owner has no verified email, dropping summary", owner_id=str(owner.id))
            return

        rules = {
            str(rule.pk): rule
            for rule in AlarmRule.objects.filter(pk__in=held, device=device, is_enabled=True)
            .select_related("measurement__measurement_type")
        }
        held = {rule_id: raw for rule_id, raw in held.items() if rule_id in rules}
        if not held:
            log.info("Summary without an active rule, dropping", window=window)
            return
        # Some were held as a warning, then emailed on their own once their rule became critical.
        emailed_critical = redis_client().smembers(CRITICAL_EMAILED_KEY_PREFIX + window)
        alarms = []
        for rule_id, raw in held.items():
            alarm = json.loads(raw)
            if rule_id in emailed_critical:
                alarm["severity"] = CRITICAL
            rule, value, last = rules[rule_id], alarm.get("last_value"), alarm.get("last_triggered_at")
            alarms.append({
                **alarm,
                "rule_id": rule_id,
                "critical": alarm.get("severity") == CRITICAL,
                "title": alarm_title(rule, value, last),
                "text": alarm_sentence(
                    rule, value, last, window_seconds=alarm.get("last_window_seconds"), dated=False
                ),
                "when": when_between(alarm.get("first_triggered_at"), last),
            })
        alarms.sort(key=lambda a: (not a["critical"], a["first_triggered_at"] or ""))
        critical = alarms[0]["critical"]
        count = f"{len(alarms)} alarm{'' if len(alarms) == 1 else 's'}"
        unsent = redis_client().hget(RETRY_KEY_PREFIX + window, "first_unsent")

        send_templated_email(
            to_email=owner.email,
            subject=f"{'Critical: ' if critical else ''}{count} - {_device_label(device)}",
            template_name="quality_alarm_summary",
            context={
                **_device_context(device),
                "title": f"{count} on {_device_label(device)}",
                "chips": [CRITICAL_CHIP] if critical else [],
                "lines": [
                    "We could not email you about this when it happened." if unsent
                    else "This is what happened since our last email about this device."
                ],
                "preheader": ", ".join(alarm["title"] for alarm in alarms),
                "alarms": alarms,
            },
            message_id=Command._summary_message_id(window, held),
            throttled=True,
            urgent=critical,
        )
        log.info("Sent quality alarm summary", device_id=device.device_id, kinds=len(alarms))
        # A summary counts as emailing each of its conditions, so no reminder follows straight away.
        for alarm in alarms:
            # Recorded when it was held, unless that failed or an older version held it.
            Command._open_silence(window, alarm.get("silence"), str(device.pk))
            Command._remember(
                window,
                {
                    "rule_id": alarm["rule_id"],
                    "triggered_at": alarm["first_triggered_at"],
                    "severity": alarm.get("severity"),
                },
                time.time() if now is None else now,
            )


def summary_reports_silence(store: redis.Redis, window: str) -> bool:
    """Whether a summary still to be sent is the email that reports a device's silence."""
    return any("silence" in json.loads(entry) for entry in store.hvals(HELD_KEY_PREFIX + window))


def _silence(event: dict) -> dict | None:
    """The silence an absence alarm reports, or None for any other alarm."""
    if event.get("detector") != ABSENCE:
        return None
    try:
        triggered = datetime.fromisoformat(event["triggered_at"])
        since = datetime.fromtimestamp(triggered.timestamp() - int(event.get("value") or 0), timezone.utc)
    except (KeyError, TypeError, ValueError) as e:
        log.warning("Absence alarm without a usable time", device_id=event.get("device_id"), error=str(e))
        return None
    return {"alarmed_at": triggered.isoformat(), "silent_since": since.isoformat()}


def send_back_online_email(device: Device, opened: dict, back_at: datetime) -> None:
    """Tell a device's owner it publishes again, after the silence an absence email reported.

    Args:
        opened: What the absence email recorded: `alarmed_at` and `silent_since`, as ISO times.
        back_at: When its first telemetry after the silence arrived.

    Raises:
        EmailPaused: The email was not tried; the caller keeps the silence and tries again.
    """
    silent_for = duration((back_at - datetime.fromisoformat(opened["silent_since"])).total_seconds())
    label = _device_label(device)
    lines = [f"It is sending readings again since {when(back_at)}, after {silent_for}."]
    send_templated_email(
        to_email=device.mesh.owner.email,
        subject=f"Back online - {label}",
        template_name="device_back_online",
        context={
            **_device_context(device),
            "title": f"{label} is back",
            "chips": [{"label": "Resolved", "tone": "success"}],
            "lines": lines,
            "preheader": lines[0],
            "note": "If the device stores its readings, the missing ones may still arrive.",
        },
        throttled=True,
    )
    log.info("Sent back online email", device_id=device.device_id)


def _device_label(device: Device) -> str:
    return device.label or device.name or str(device.device_id)


def _device_context(device: Device) -> dict:
    return {
        "device_label": _device_label(device),
        "device_link": console_url("devices", device.id),
        "mesh_label": device.mesh.label or device.mesh.channel_id,
        "mesh_link": console_url("meshes", device.mesh_id),
    }


def _note(detector: str, critical: bool, reminder: bool, cooldown_seconds: int) -> str:
    """What to expect next by email about this device."""
    if ALARM_REMINDER_SECONDS > 0 and (critical or reminder) and detector not in (ABSENCE, COMPLETENESS):
        return f"We will remind you {'again ' if reminder else ''}if it is still happening after {duration(ALARM_REMINDER_SECONDS)}."
    if cooldown_seconds > 0 and detector != ABSENCE:
        window = duration(cooldown_seconds).removeprefix("1 ")
        return f"If this device has other warnings in the next {window}, you will get them together in one email."
    return ""
