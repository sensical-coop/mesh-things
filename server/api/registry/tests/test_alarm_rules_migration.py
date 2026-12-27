"""The copy of the older alarm settings into rules, and what the previous version can still do to them."""
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.db import connection

from registry.models import (
    AlarmRule,
    Device,
    DeviceTelemetryVariant,
    Measurement,
    MeasurementType,
    TelemetryVariant,
    TelemetryVariantMeasurement,
)

from .helpers import RegistryTestCase

copy = import_module("registry.migrations.0025_copy_alarm_rules").copy
MONTH = 30 * 24 * 3600


class CopyAlarmRulesTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.mesh = self.create_mesh(self.create_owner())
        self.variant = TelemetryVariant.objects.create(payload_kind="telemetry:environment_metrics")
        self.type = MeasurementType.objects.create(payload_kind="telemetry:environment_metrics", field_name="temperature")
        self.link = TelemetryVariantMeasurement.objects.create(
            telemetry_variant=self.variant, measurement_type=self.type
        )
        self.device = Device.objects.create(device_id=7, mesh_id=self.mesh["id"])
        reports = DeviceTelemetryVariant.objects.create(device=self.device, telemetry_variant=self.variant)
        self.measurement = Measurement.objects.create(device_telemetry_variant=reports, measurement_type=self.type)

    def copied(self):
        AlarmRule.objects.all().delete()
        with patch("builtins.print"):
            copy(apps, None)
        self.assertFalse(AlarmRule.objects.exclude(severity="warning", name="").exists())
        return sorted(
            AlarmRule.objects.values_list("detector", "is_enabled", "valid_min", "valid_max", "duration_seconds"),
            key=lambda row: row[0],
        )

    def test_each_channel_setting_becomes_a_rule(self):
        nan = float("nan")
        cases = [
            # catalogue default, the channel's own detectors, limits -> rules
            ([], None, (None, None), []),
            ([], ["range"], (0, 40), [("range", True, 0, 40, None)]),
            ([], ["range"], (None, None), []),
            ([], [], (0, 40), [("range", False, 0, 40, None)]),
            ([], ["range"], (40, 0), [("range", True, 40, 0, None)]),
            ([], ["range"], (nan, 40), [("range", True, None, 40, None)]),
            ([], ["range"], (nan, nan), []),
            (["flat_value"], None, (None, None), [("flat_value", True, None, None, 12 * 3600)]),
            (["flat_value"], [], (None, None), []),
            (["flat_value"], ["completeness"], (None, None), [("completeness", True, None, None, None)]),
        ]
        for default, own, (low, high), rules in cases:
            with self.subTest(default=default, own=own, limits=(low, high)):
                TelemetryVariantMeasurement.objects.update(default_enabled_detectors=default)
                Measurement.objects.update(enabled_detectors=own, valid_min=low, valid_max=high)
                self.assertEqual(self.copied(), rules)

    def test_silence_detection_becomes_a_rule_with_its_duration(self):
        cases = [
            # publish interval, reading interval -> duration
            (900, 300, 2700),
            (None, 300, 900),
            (None, None, None),
            (1, None, 60),
            (2_147_483_647, None, MONTH),
        ]
        for publish, reading, duration in cases:
            with self.subTest(publish=publish, reading=reading):
                Device.objects.update(
                    absence_detection_enabled=True, publish_interval_seconds=publish, reading_interval_seconds=reading
                )
                self.assertEqual(self.copied(), [("absence", True, None, None, duration)] if duration else [])
        Device.objects.update(absence_detection_enabled=False, publish_interval_seconds=900)
        self.assertEqual(self.copied(), [])

    def test_the_servers_own_durations_are_kept(self):
        Measurement.objects.update(enabled_detectors=["flat_value"])
        Device.objects.update(absence_detection_enabled=True, publish_interval_seconds=100)

        with patch.dict(
            "os.environ", {"PATTERN_DETECTION__FLAT_VALUE_HOURS": "0.5", "ABSENCE_DETECTION__MISSED_INTERVALS": "4"}
        ):
            rules = self.copied()

        self.assertEqual([(rule[0], rule[4]) for rule in rules], [("absence", 400), ("flat_value", 1800)])

    def test_plain_sql_deletes_a_channel_and_a_device_with_rules(self):
        """As the previous version does while it still runs: it does not know the table to delete from."""
        AlarmRule.objects.create(device=self.device, measurement=self.measurement, detector="range", valid_max=1)
        AlarmRule.objects.create(device=self.device, detector="absence", duration_seconds=60)

        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM measurements WHERE id = %s", [self.measurement.pk])
            self.assertEqual(AlarmRule.objects.count(), 1)
            cursor.execute("DELETE FROM device_telemetry_variants WHERE device_id = %s", [self.device.pk])
            cursor.execute("DELETE FROM devices WHERE id = %s", [self.device.pk])
            # Django's own foreign keys are checked at the end of the transaction.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertFalse(AlarmRule.objects.exists())
