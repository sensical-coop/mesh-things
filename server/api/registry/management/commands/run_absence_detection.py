import json
import os
import time

import redis
import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Max, Q
from kafka import KafkaProducer

from registry.absence import Watched, due_alarms, silences
from registry.models import Device

log = structlog.get_logger()

CHECK_SECONDS = 60
# Hash of device key -> {"last_alarm", "alarmed_for"}, kept across restarts.
MEMORY_KEY = "registry:absence"
# Set once the memory has been seeded with the silences found on the first run.
SEEDED_KEY = "registry:absence:seeded"


def watched_devices() -> list[Watched]:
    """Devices with absence detection on and an interval, with their last telemetry."""
    rows = (
        Device.objects.filter(absence_detection_enabled=True, is_allowed=True)
        .filter(Q(publish_interval_seconds__isnull=False) | Q(reading_interval_seconds__isnull=False))
        .annotate(last_telemetry=Max("telemetry_variants__last_seen"))
        .values_list("mesh_id", "device_id", "publish_interval_seconds", "reading_interval_seconds", "last_telemetry")
    )
    return [
        Watched(
            mesh_id=str(mesh_id),
            device_id=device_id,
            interval_seconds=publish or reading,
            last_seen_ms=int(last.timestamp() * 1000) if last else None,
        )
        for mesh_id, device_id, publish, reading, last in rows
        if publish or reading
    ]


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
        devices = watched_devices()
        if not store.exists(SEEDED_KEY):
            seeded = silences(devices, now_ms)
            if seeded:
                store.hset(MEMORY_KEY, mapping={key: json.dumps(value) for key, value in seeded.items()})
            store.set(SEEDED_KEY, now_ms)
            log.info("Absence memory seeded", silent_devices=len(seeded))
        memory = {key: json.loads(value) for key, value in store.hgetall(MEMORY_KEY).items()}
        alarms = due_alarms(devices, now_ms, started_ms, memory)
        for alarm in alarms:
            producer.send(topic, value=alarm).get(timeout=10)
            key = f"{alarm['mesh_id']}:{alarm['device_id']}"
            store.hset(MEMORY_KEY, key, json.dumps(memory[key]))
            log.info("Absence alarm", key=key, silent_seconds=alarm["value"])
        # Devices no longer watched need no memory.
        stale = set(memory) - {device.key for device in devices}
        if stale:
            store.hdel(MEMORY_KEY, *stale)
        return alarms
