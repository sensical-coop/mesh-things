"""Republish the quality configuration to mesh.quality_config.v1

Every channel's alarm rules, every allowed device's intervals and every catalog
variant's reading interval. The topic is compacted and rebuilt from Postgres, so this
fills it on a fresh install, where nothing else publishes the catalog's intervals, and
recovers it after it is lost. registry_api runs it on every
start, after seeding the catalog, with --best-effort.

  python manage.py publish_quality_config [--best-effort]
"""
import time
from collections import defaultdict

import structlog
from django.core.management.base import BaseCommand
from django.db import transaction

from registry.kafka_publisher import active_stream_rules, get_publisher, lock_node
from registry.models import Device, Measurement, TelemetryVariantMeasurement

log = structlog.get_logger()

# Each record waits for Kafka's acknowledgement, so a large registry takes a while; on
# start it stops here, well inside the API's health-check allowance, and the next start
# publishes everything again.
BEST_EFFORT_SECONDS = 60


class Command(BaseCommand):
    help = "Republish every alarm rule, every allowed device's intervals and the catalog's reading intervals."

    def add_arguments(self, parser):
        parser.add_argument(
            "--best-effort",
            action="store_true",
            help=(
                f"Log a failure and exit successfully, and stop after {BEST_EFFORT_SECONDS} seconds, "
                "so a slow or unavailable Kafka does not hold the API back."
            ),
        )

    def handle(self, *args, **options):
        best_effort = options["best_effort"]
        try:
            counts = publish_all(deadline=time.monotonic() + BEST_EFFORT_SECONDS if best_effort else None)
        except Exception as e:
            if not best_effort:
                raise
            log.warning("quality_config_republish_failed", error=str(e))
            return
        if not counts.pop("complete"):
            log.warning("quality_config_republish_incomplete", seconds=BEST_EFFORT_SECONDS, **counts)
        self.stdout.write(
            "Published quality config: {variants} catalog channel(s), {devices} device(s), "
            "{channels} channel(s)".format(**counts)
        )


def publish_all(deadline: float | None = None) -> dict:
    """Publish every quality config record Postgres holds, stopping at `deadline` (a monotonic time).

    Returns:
        How many of each kind were published, and whether every record was.
    """
    publisher = get_publisher()
    counts = {"variants": 0, "devices": 0, "channels": 0, "complete": False}

    def in_time() -> bool:
        return deadline is None or time.monotonic() < deadline

    def publish_rules(channels) -> bool:
        """Publish the current rules of (mesh_id, device_id, channel) keys, or stop when the time is up."""
        by_node = defaultdict(list)
        for mesh_id, device_id, channel in channels:
            by_node[mesh_id, device_id].append(channel)
        for (mesh_id, device_id), names in by_node.items():
            # The API keeps answering meanwhile, so each node's rules are read again under its lock.
            with transaction.atomic():
                lock_node(mesh_id, device_id)
                current = active_stream_rules(mesh_id=mesh_id, device_id=device_id)
                for name in names:
                    if not in_time():
                        return False
                    publisher.publish_alarm_rules(
                        mesh_id, device_id, name, current.get((mesh_id, device_id, name), [])
                    )
                    counts["channels"] += 1
        return True

    # Alarms first, since a slow Kafka may leave no time for the rest.
    active = active_stream_rules().keys()
    if not publish_rules(active):
        return counts

    # Only allowed registrations: a rejected one can share its mesh and node number, and so
    # its key, with the allowed one. A device or channel with nothing set is published as a
    # delete, so settings removed while Kafka was down do not linger on the topic.
    for device in Device.objects.filter(is_allowed=True).select_related("mesh"):
        if not in_time():
            return counts
        publisher.publish_device_intervals(device)
        counts["devices"] += 1

    for link in TelemetryVariantMeasurement.objects.select_related("measurement_type", "telemetry_variant"):
        if not in_time():
            return counts
        publisher.publish_variant_measurement_config(link)
        counts["variants"] += 1

    measurements = Measurement.objects.select_related("measurement_type", "device_telemetry_variant__device")
    channels = {
        (m.device_telemetry_variant.device.mesh_id, m.device_telemetry_variant.device.device_id, str(m.measurement_type))
        for m in measurements
    }
    if not publish_rules(channels - active):
        return counts

    counts["complete"] = True
    return counts
