import json
import os
import time
from datetime import datetime, timezone

import redis
import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Max, Q
from kafka import KafkaProducer

from mesh_things.channels import TELEMETRY
from mesh_things.detectors import ABSENCE
from registry.absence import Watched, due_alarms, silences
from registry.management.commands.consume_quality_alarms import (
    ABSENCE_EMAILED_KEY_PREFIX,
    ABSENCE_OPEN_KEY,
    BACK_ONLINE_EMAILED_KEY_PREFIX,
    BACK_ONLINE_EMAILS_PER_DAY,
    send_back_online_email,
    summary_reports_silence,
)
from registry.models import AlarmRule, Device

log = structlog.get_logger()

CHECK_SECONDS = 60
DAY_SECONDS = 24 * 3600
# Hash of rule id -> {"last_alarm", "alarmed_for"}, kept across restarts.
MEMORY_KEY = "registry:absence-rules"
# Set once the memory has been seeded, on the first run.
SEEDED_KEY = "registry:absence-rules:seeded"
# The memory by device key, from before alarm rules. Read once, to go with the old columns in the next release.
DEVICE_MEMORY_KEY = "registry:absence"
DEVICE_SEEDED_KEY = "registry:absence:seeded"

# Replaces one field of a hash, or deletes it when the new value is empty, only while it still holds the old one.
REPLACE_IF_UNCHANGED = """
if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
if ARGV[3] == '' then return redis.call('HDEL', KEYS[1], ARGV[1]) end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
return 1
"""

# Counts a back online email that was sent, then forgets its silence and lets the next one be emailed,
# unless a newer silence was recorded meanwhile. One script, so a failure cannot leave half of it done.
RECORD_BACK_ONLINE = """
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[3] - ARGV[4])
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[4])
if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('HDEL', KEYS[1], ARGV[1])
for i = 3, #KEYS do redis.call('DEL', KEYS[i]) end
return 1
"""


def watched_rules() -> list[Watched]:
    """The enabled `absence` rules of allowed devices, with each device's last telemetry.

    The completeness check updates a device's quality channels even while it is silent, so those do not count.
    """
    telemetry = Q(device__telemetry_variants__telemetry_variant__payload_kind__startswith=f"{TELEMETRY}:")
    rows = (
        AlarmRule.objects.filter(detector=ABSENCE, is_enabled=True, device__is_allowed=True)
        .annotate(last_telemetry=Max("device__telemetry_variants__last_seen", filter=telemetry))
        .select_related("device")
    )
    return [
        Watched(
            rule_id=str(rule.id),
            severity=rule.severity,
            mesh_id=str(rule.device.mesh_id),
            device_id=rule.device.device_id,
            limit_seconds=rule.duration_seconds,
            last_seen_ms=int(rule.last_telemetry.timestamp() * 1000) if rule.last_telemetry else None,
            interval_seconds=rule.device.publish_interval_seconds or rule.device.reading_interval_seconds,
        )
        for rule in rows
    ]


def first_memory(store, rules: list[Watched], now_ms: int) -> dict:
    """What detection already knows on its first run: the memory kept by device, or every current silence."""
    if not store.exists(DEVICE_SEEDED_KEY):
        return silences(rules, now_ms)
    by_device = store.hgetall(DEVICE_MEMORY_KEY)
    memory = {rule.rule_id: json.loads(by_device[rule.key]) for rule in rules if rule.key in by_device}
    for rule in rules:
        known = memory.get(rule.rule_id)
        # The previous version also counted the quality channels, so it can hold a later time for the same silence.
        if known and rule.last_seen_ms and (known["alarmed_for"] or 0) > rule.last_seen_ms:
            known["alarmed_for"] = rule.last_seen_ms
    return memory


class Command(BaseCommand):
    help = "Alarm on devices that have stopped publishing telemetry, checking every minute. Loops unless --once."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run one check and exit.")

    def handle(self, *args, once: bool, **options):
        store = redis.Redis.from_url(settings.CACHES["default"]["LOCATION"], decode_responses=True)
        producer = KafkaProducer(
            bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"], value_serializer=lambda v: json.dumps(v).encode()
        )
        topic = os.environ.get("PATTERN_DETECTION__ALARMS_TOPIC", "mesh.telemetry.alarms.v1")
        # A one-off check is not delayed by the start-up grace.
        started_ms = 0 if once else int(time.time() * 1000)
        log.info("Starting absence detection", topic=topic)
        while True:
            # Outside a request nothing drops a connection Postgres has closed, so every later check would fail.
            close_old_connections()
            try:
                self.run_check(store, producer, topic, started_ms)
            except Exception as e:
                if once:
                    raise
                log.warning("Absence check failed", error=str(e))
            if once:
                producer.close()
                return
            time.sleep(CHECK_SECONDS)

    @staticmethod
    def run_check(store, producer, topic: str, started_ms: int, now_ms: int | None = None) -> list[dict]:
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        rules = watched_rules()
        if not store.exists(SEEDED_KEY):
            seeded = first_memory(store, rules, now_ms)
            if seeded:
                store.hset(MEMORY_KEY, mapping={key: json.dumps(value) for key, value in seeded.items()})
            store.set(SEEDED_KEY, now_ms)
            log.info("Absence memory seeded", rules=len(seeded))
        memory = {key: json.loads(value) for key, value in store.hgetall(MEMORY_KEY).items()}
        alarms = due_alarms(rules, now_ms, started_ms, memory)
        for alarm in alarms:
            producer.send(topic, value=alarm).get(timeout=10)
            rule_id = alarm["rule_id"]
            store.hset(MEMORY_KEY, rule_id, json.dumps(memory[rule_id]))
            log.info("Absence alarm", rule_id=rule_id, node_id=alarm["device_id"], silent_seconds=alarm["value"])
        # Rules deleted or paused need no memory.
        stale = set(memory) - {rule.rule_id for rule in rules}
        if stale:
            store.hdel(MEMORY_KEY, *stale)
        Command.send_back_online(store, rules, now_ms)
        return alarms

    @staticmethod
    def send_back_online(store, rules: list[Watched], now_ms: int) -> int:
        """Email the owner of every device that publishes again after an emailed absence.

        Once per silence. A device no longer watched is forgotten without an email; one whose
        email fails, whose absence is still held for a summary, or whose owner was told
        BACK_ONLINE_EMAILS_PER_DAY times in a day, stays with the time it came back, and is
        tried again on the next check. Once the email is sent, the next silence can be emailed
        too, so the last email always says how the device is.
        """
        def replace(key: str, read: str, value: str = "") -> None:
            # The alarms consumer may have recorded a newer silence since, which stays.
            store.eval(REPLACE_IF_UNCHANGED, 1, ABSENCE_OPEN_KEY, key, read, value)

        watched: dict[str, list[Watched]] = {}
        for rule in rules:
            watched.setdefault(rule.key, []).append(rule)
        sent = 0
        for key, read in store.hgetall(ABSENCE_OPEN_KEY).items():
            device_rules = watched.get(key)
            if device_rules is None:
                replace(key, read)
                continue
            # The rule that calls it silent first.
            device = min(device_rules, key=lambda rule: rule.limit_seconds)
            silence = json.loads(read)
            alarmed_ms = int(datetime.fromisoformat(silence["alarmed_at"]).timestamp() * 1000)
            if device.last_seen_ms is None or device.last_seen_ms <= alarmed_ms:
                continue
            if now_ms - device.last_seen_ms >= device.limit_seconds * 1000:
                # Silent again before its owner was told it was back, so the email will be about this silence.
                silence.pop("back_at", None)
                silence["silent_since"] = datetime.fromtimestamp(device.last_seen_ms / 1000, timezone.utc).isoformat()
                replace(key, read, json.dumps(silence))
                continue
            # Kept with the time it came back, so that a later try does not report a longer silence.
            silence.setdefault("back_at", datetime.fromtimestamp(device.last_seen_ms / 1000, timezone.utc).isoformat())
            recent = store.zcount(BACK_ONLINE_EMAILED_KEY_PREFIX + key, now_ms / 1000 - DAY_SECONDS, "+inf")
            if recent >= BACK_ONLINE_EMAILS_PER_DAY or summary_reports_silence(store, key):
                replace(key, read, json.dumps(silence))
                continue
            registration = (
                Device.objects.select_related("mesh__owner")
                .filter(mesh_id=device.mesh_id, device_id=device.device_id).first()
            )
            if registration and silence.get("registration") not in (None, str(registration.pk)):
                # Registered again under the same node number; the silence was its predecessor's.
                registration = None
            owner = registration.mesh.owner if registration else None
            if owner is not None and owner.email and owner.is_active:
                try:
                    send_back_online_email(registration, silence, datetime.fromisoformat(silence["back_at"]))
                except Exception as e:
                    replace(key, read, json.dumps(silence))
                    log.warning("Back online email not sent, tried again next check", key=key, error=str(e))
                    continue
                sent += 1
                emailed = [f"{ABSENCE_EMAILED_KEY_PREFIX}{key}|{rule.rule_id}" for rule in device_rules]
                store.eval(
                    RECORD_BACK_ONLINE, 2 + len(emailed),
                    ABSENCE_OPEN_KEY, BACK_ONLINE_EMAILED_KEY_PREFIX + key, *emailed,
                    key, read, now_ms / 1000, DAY_SECONDS,
                )
                continue
            replace(key, read)
        return sent
