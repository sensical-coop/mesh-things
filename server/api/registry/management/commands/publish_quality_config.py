"""Republish the quality configuration to mesh.quality_config.v1

Every catalog variant's default detectors and reading interval, every device's
intervals, and every channel's own alarm settings. The topic is compacted and
rebuilt from Postgres, so this fills it on a fresh install, where nothing else
publishes the catalog's defaults, and recovers it after it is lost.
registry_api runs it on every start, after seeding the catalog.

  python manage.py publish_quality_config [--best-effort]
"""
import structlog
from django.core.management.base import BaseCommand
from django.db.models import Q

from registry.kafka_publisher import get_publisher
from registry.models import Device, Measurement, TelemetryVariantMeasurement

log = structlog.get_logger()


class Command(BaseCommand):
    help = "Republish the catalog's quality defaults and every device's quality settings."

    def add_arguments(self, parser):
        parser.add_argument(
            "--best-effort",
            action="store_true",
            help="Log a failure and exit successfully, so a Kafka outage does not stop the API starting.",
        )

    def handle(self, *args, **options):
        try:
            counts = publish_all()
        except Exception as e:
            if not options["best_effort"]:
                raise
            log.warning("quality_config_republish_failed", error=str(e))
            return
        self.stdout.write(
            "Published quality config: {variants} catalog channel(s), {devices} device interval(s), "
            "{channels} channel override(s)".format(**counts)
        )


def publish_all() -> dict[str, int]:
    """Publish every quality config record Postgres holds; return how many of each kind."""
    publisher = get_publisher()
    links = TelemetryVariantMeasurement.objects.select_related("measurement_type", "telemetry_variant")
    for link in links:
        publisher.publish_variant_measurement_config(link)

    # A device or channel with nothing of its own set falls back to the catalog, which is the
    # topic's state without a record, so only the ones that set something are published.
    devices = Device.objects.filter(
        Q(reading_interval_seconds__isnull=False) | Q(publish_interval_seconds__isnull=False)
    ).select_related("mesh")
    for device in devices:
        publisher.publish_device_intervals(device)

    channels = Measurement.objects.filter(
        Q(enabled_detectors__isnull=False) | Q(valid_min__isnull=False) | Q(valid_max__isnull=False)
    ).select_related("measurement_type", "device_telemetry_variant__device__mesh")
    for measurement in channels:
        publisher.publish_measurement_alarms(measurement.device_telemetry_variant.device, measurement)

    return {"variants": len(links), "devices": len(devices), "channels": len(channels)}
