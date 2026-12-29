"""Copies the alarm settings kept on measurements, devices and the catalogue into alarm rules.
"""
import math
import os

from django.db import migrations

MIN_DURATION_SECONDS = 60
MAX_DURATION_SECONDS = 30 * 24 * 3600
BATCH = 500


def _duration(seconds: float) -> int:
    return int(min(MAX_DURATION_SECONDS, max(MIN_DURATION_SECONDS, seconds)))


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def copy(apps, schema_editor):
    AlarmRule = apps.get_model("registry", "AlarmRule")
    Device = apps.get_model("registry", "Device")
    Measurement = apps.get_model("registry", "Measurement")
    Link = apps.get_model("registry", "TelemetryVariantMeasurement")

    # The server settings that these durations came from.
    flat_seconds = float(os.environ.get("PATTERN_DETECTION__FLAT_VALUE_HOURS", "12")) * 3600
    missed_intervals = float(os.environ.get("ABSENCE_DETECTION__MISSED_INTERVALS", "3"))
    inherited = {
        (variant, measurement_type): default
        for variant, measurement_type, default in Link.objects.values_list(
            "telemetry_variant_id", "measurement_type_id", "default_enabled_detectors"
        )
    }
    rules = []
    counts = {"rules": 0, "never_fired": 0, "adjusted": 0}

    def save() -> None:
        AlarmRule.objects.bulk_create(rules)
        counts["rules"] += len(rules)
        rules.clear()

    measurements = Measurement.objects.values_list(
        "id",
        "device_telemetry_variant__device_id",
        "device_telemetry_variant__telemetry_variant_id",
        "measurement_type_id",
        "enabled_detectors",
        "valid_min",
        "valid_max",
    )
    for pk, device_id, variant, measurement_type, chosen, valid_min, valid_max in measurements.iterator():
        on = set((chosen if chosen is not None else inherited.get((variant, measurement_type))) or ())
        base = {"device_id": device_id, "measurement_id": pk}
        limits = (_finite(valid_min), _finite(valid_max))
        counts["adjusted"] += limits != (valid_min, valid_max)
        if limits != (None, None):
            rules.append(
                AlarmRule(
                    **base, detector="range", valid_min=limits[0], valid_max=limits[1], is_enabled="range" in on
                )
            )
        elif "range" in on:
            counts["never_fired"] += 1
        if "flat_value" in on:
            rules.append(AlarmRule(**base, detector="flat_value", duration_seconds=_duration(flat_seconds)))
        if "completeness" in on:
            rules.append(AlarmRule(**base, detector="completeness"))
        if len(rules) >= BATCH:
            save()

    watched = Device.objects.filter(absence_detection_enabled=True).values_list(
        "id", "publish_interval_seconds", "reading_interval_seconds"
    )
    for device_id, publish, reading in watched.iterator():
        interval = publish or reading
        if not interval:
            counts["never_fired"] += 1
            continue
        silence = interval * missed_intervals
        counts["adjusted"] += silence > MAX_DURATION_SECONDS
        rules.append(AlarmRule(device_id=device_id, detector="absence", duration_seconds=_duration(silence)))
        if len(rules) >= BATCH:
            save()
    save()
    if any(counts.values()):
        print(
            f"\n  Alarm rules: {counts['rules']} created, {counts['adjusted']} settings adjusted, "
            f"{counts['never_fired']} detectors that could never fire left out."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0029_alarm_rules"),
    ]

    operations = [
        migrations.RunPython(copy, migrations.RunPython.noop),
    ]
