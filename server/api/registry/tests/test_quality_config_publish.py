from io import StringIO
from unittest.mock import patch

from django.core.management import call_command

from registry.management.commands.publish_quality_config import publish_all
from registry.models import AlarmRule, Device, DeviceTelemetryVariant, Measurement, TelemetryVariant, TelemetryVariantMeasurement

from .helpers import SeededCatalogTestCase


class QualityConfigPublishTests(SeededCatalogTestCase):
    """Catalog edits must reach the stream checks' config - that's what makes
    the registry catalog the single source of truth for quality thresholds."""

    def setUp(self):
        super().setUp()
        self.variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")

    def test_setting_the_variant_interval_republishes_every_field_under_it(self):
        # default_reading_interval_seconds lives on the variant but is consumed
        # per-channel, so one edit has to fan out.
        owner = self.create_owner()
        self.promote_to_superuser(owner)
        field_count = self.variant.measurement_links.count()
        self.assertGreater(field_count, 1)

        self.client.put(
            f"/telemetry-variants/{self.variant.id}",
            {"default_reading_interval_seconds": 900},
            format="json",
            **self.auth_headers(owner),
        )

        self.assertEqual(self.fake_publisher.publish_variant_measurement_config.call_count, field_count)

    def test_setting_device_intervals_publishes_them(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        node = self.create_node(owner, mesh, device_id=1)

        self.client.put(
            f"/devices/{node['uuid']}",
            {"reading_interval_seconds": 300, "publish_interval_seconds": 3600},
            format="json",
            **self.auth_headers(owner),
        )

        self.fake_publisher.publish_device_intervals.assert_called_once()
        published = self.fake_publisher.publish_device_intervals.call_args[0][0]
        self.assertEqual(published.reading_interval_seconds, 300)
        self.assertEqual(published.publish_interval_seconds, 3600)

    def test_intervals_default_to_null(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        node = self.create_node(owner, mesh, device_id=1)

        body = self.client.get(f"/devices/{node['uuid']}", **self.auth_headers(owner)).json()

        self.assertIsNone(body["reading_interval_seconds"])
        self.assertIsNone(body["publish_interval_seconds"])

    def test_unrelated_device_edit_does_not_publish_intervals(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        node = self.create_node(owner, mesh, device_id=1)

        self.client.put(
            f"/devices/{node['uuid']}", {"label": "renamed"}, format="json", **self.auth_headers(owner)
        )

        self.fake_publisher.publish_device_intervals.assert_not_called()


class PublishQualityConfigCommandTests(SeededCatalogTestCase):
    """A fresh install publishes nothing until the catalog is edited, so the command fills the topic."""

    def setUp(self):
        super().setUp()
        self.fake_publisher.reset_mock()

    def test_every_catalog_channel_is_published(self):
        call_command("publish_quality_config", stdout=StringIO())

        published = {c.args[0].id for c in self.fake_publisher.publish_variant_measurement_config.call_args_list}
        self.assertEqual(published, set(TelemetryVariantMeasurement.objects.values_list("id", flat=True)))
        self.assertGreater(len(published), 0)

    def channel(self, device, *rules, nth=0):
        variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")
        link = TelemetryVariantMeasurement.objects.filter(telemetry_variant=variant).order_by("pk")[nth]
        dtv, _ = DeviceTelemetryVariant.objects.get_or_create(device_id=device["uuid"], telemetry_variant=variant)
        measurement = Measurement.objects.create(device_telemetry_variant=dtv, measurement_type=link.measurement_type)
        for rule in rules:
            AlarmRule.objects.create(device_id=device["uuid"], measurement=measurement, **rule)

    def test_every_allowed_device_and_channel_is_published_settings_or_not(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        with_settings = self.create_node(owner, mesh, device_id=1)
        without = self.create_node(owner, mesh, device_id=2)
        Device.objects.filter(pk=with_settings["uuid"]).update(reading_interval_seconds=300)
        self.channel(
            with_settings,
            {"detector": "range", "valid_max": 30},
            {"detector": "range", "valid_max": 40, "severity": "critical"},
            {"detector": "range", "valid_max": 50, "is_enabled": False},
            {"detector": "completeness"},
        )
        self.channel(without)
        self.fake_publisher.reset_mock()

        call_command("publish_quality_config", stdout=StringIO())

        # The publisher turns a row with nothing set into a delete, so cleared settings go too.
        devices = sorted(c.args[0].device_id for c in self.fake_publisher.publish_device_intervals.call_args_list)
        self.assertEqual(devices, [1, 2])
        channels = [c.args for c in self.fake_publisher.publish_alarm_rules.call_args_list]
        self.assertEqual(
            [(node_id, [rule.valid_max for rule in rules]) for _, node_id, _, rules in channels], [(1, [40, 30]), (2, [])]
        )

    def test_rejected_registrations_are_not_published(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        rejected = self.create_node(owner, mesh, device_id=1)
        Device.objects.filter(pk=rejected["uuid"]).update(is_allowed=False, reading_interval_seconds=600)
        self.channel(rejected, {"detector": "range", "valid_max": 50})
        self.fake_publisher.reset_mock()

        call_command("publish_quality_config", stdout=StringIO())

        self.fake_publisher.publish_device_intervals.assert_not_called()
        # Its channel is still cleared, for rules published before it was rejected.
        self.assertEqual([c.args[3] for c in self.fake_publisher.publish_alarm_rules.call_args_list], [[]])

    def test_rules_edited_during_the_command_are_published_as_edited(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        for device_id in (1, 2):
            self.channel(self.create_node(owner, mesh, device_id=device_id), {"detector": "range", "valid_max": 30})
        published = []

        def publish(_, node_id, __, rules):
            published.append([rule.valid_max for rule in rules])
            AlarmRule.objects.exclude(device__device_id=node_id).update(valid_max=99)

        self.fake_publisher.publish_alarm_rules.side_effect = publish
        call_command("publish_quality_config", stdout=StringIO())

        self.assertEqual(published, [[30], [99]])

    def test_a_kafka_failure_stops_the_command_unless_best_effort(self):
        self.fake_publisher.publish_variant_measurement_config.side_effect = RuntimeError("kafka down")

        with self.assertRaises(RuntimeError):
            call_command("publish_quality_config", stdout=StringIO())
        call_command("publish_quality_config", "--best-effort", stdout=StringIO())

    def test_best_effort_stops_at_its_time_limit(self):
        clock = iter(range(0, 10_000, 30))
        with patch("registry.management.commands.publish_quality_config.time.monotonic", lambda: next(clock)):
            counts = publish_all(deadline=65)

        self.assertFalse(counts["complete"])
        self.assertEqual(self.fake_publisher.publish_variant_measurement_config.call_count, counts["variants"])
        self.assertLess(counts["variants"], TelemetryVariantMeasurement.objects.count())

    def test_rules_go_out_before_anything_else(self):
        owner = self.create_owner()
        self.channel(self.create_node(owner, self.create_mesh(owner), device_id=1), {"detector": "range", "valid_max": 30})
        self.fake_publisher.reset_mock()
        clock = iter([0, 10])

        with patch("registry.management.commands.publish_quality_config.time.monotonic", lambda: next(clock)):
            publish_all(deadline=5)

        self.assertEqual([call[0] for call in self.fake_publisher.method_calls], ["publish_alarm_rules"])

    def test_the_time_limit_applies_between_the_channels_of_a_node(self):
        owner = self.create_owner()
        device = self.create_node(owner, self.create_mesh(owner), device_id=1)
        self.channel(device, {"detector": "range", "valid_max": 30})
        self.channel(device, {"detector": "range", "valid_max": 30}, nth=1)
        self.fake_publisher.reset_mock()
        clock = iter([0, 10])

        with patch("registry.management.commands.publish_quality_config.time.monotonic", lambda: next(clock)):
            counts = publish_all(deadline=5)

        self.assertEqual(counts["channels"], self.fake_publisher.publish_alarm_rules.call_count)
        self.assertEqual(counts["channels"], 1)

    def test_without_a_time_limit_everything_is_published(self):
        counts = publish_all()

        self.assertTrue(counts["complete"])
        self.assertEqual(counts["variants"], TelemetryVariantMeasurement.objects.count())
