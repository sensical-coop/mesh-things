from io import StringIO
from unittest.mock import patch

from django.core.management import call_command

from registry.management.commands.publish_quality_config import publish_all
from registry.models import Device, DeviceTelemetryVariant, Measurement, TelemetryVariant, TelemetryVariantMeasurement

from .helpers import RegistryTestCase


class QualityConfigPublishTests(RegistryTestCase):
    """Catalog edits must reach the stream checks' config - that's what makes
    the registry catalog the single source of truth for quality thresholds."""

    def setUp(self):
        super().setUp()
        call_command("seed_measurement_catalog", stdout=StringIO())
        self.variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")
        self.link = TelemetryVariantMeasurement.objects.get(
            telemetry_variant=self.variant, measurement_type__field_name="temperature"
        )

    def test_setting_the_catalog_default_publishes_the_channel_config(self):
        owner = self.create_owner()
        self.promote_to_superuser(owner)

        self.client.put(
            f"/telemetry-variants/{self.link.telemetry_variant_id}/measurements/{self.link.id}",
            {"default_enabled_detectors": ["range"]},
            format="json",
            **self.auth_headers(owner),
        )

        self.fake_publisher.publish_variant_measurement_config.assert_called_once()
        published = self.fake_publisher.publish_variant_measurement_config.call_args[0][0]
        self.assertEqual(published.id, self.link.id)
        self.assertEqual(published.default_enabled_detectors, ["range"])

    def _device_measurement(self, owner):
        mesh = self.create_mesh(owner)
        node = self.create_node(owner, mesh, device_id=1)
        dtv = DeviceTelemetryVariant.objects.create(device_id=node["uuid"], telemetry_variant=self.variant)
        measurement = Measurement.objects.create(
            device_telemetry_variant=dtv, measurement_type=self.link.measurement_type
        )
        return node, measurement

    def test_setting_a_devices_range_publishes_the_measurement_alarms_event(self):
        """Range has no catalog equivalent - only the per-device event carries it."""
        owner = self.create_owner()
        node, measurement = self._device_measurement(owner)

        self.client.put(
            f"/devices/{node['uuid']}/measurements/{measurement.id}",
            {"valid_min": -40, "valid_max": 85},
            format="json",
            **self.auth_headers(owner),
        )

        self.fake_publisher.publish_measurement_alarms.assert_called_once()
        _, published = self.fake_publisher.publish_measurement_alarms.call_args[0]
        self.assertEqual((published.valid_min, published.valid_max), (-40, 85))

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

    def test_range_publish_failure_does_not_fail_the_api_write(self):
        # Deliberately unlike the gateway/node publishes, which roll back -
        # a stale threshold delays a detection, it doesn't leak anything.
        owner = self.create_owner()
        node, measurement = self._device_measurement(owner)
        self.fake_publisher.publish_measurement_alarms.side_effect = RuntimeError("kafka down")

        resp = self.client.put(
            f"/devices/{node['uuid']}/measurements/{measurement.id}",
            {"valid_min": -40, "valid_max": 85},
            format="json",
            **self.auth_headers(owner),
        )

        self.assertEqual(resp.status_code, 200)
        measurement.refresh_from_db()
        self.assertEqual((measurement.valid_min, measurement.valid_max), (-40, 85))


class PublishQualityConfigCommandTests(RegistryTestCase):
    """A fresh install publishes nothing until the catalog is edited, so the command fills the topic."""

    def setUp(self):
        super().setUp()
        call_command("seed_measurement_catalog", stdout=StringIO())
        self.fake_publisher.reset_mock()

    def test_every_catalog_channel_is_published(self):
        call_command("publish_quality_config", stdout=StringIO())

        published = {c.args[0].id for c in self.fake_publisher.publish_variant_measurement_config.call_args_list}
        self.assertEqual(published, set(TelemetryVariantMeasurement.objects.values_list("id", flat=True)))
        self.assertGreater(len(published), 0)

    def channel(self, device, **settings):
        variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")
        link = TelemetryVariantMeasurement.objects.filter(telemetry_variant=variant).first()
        dtv = DeviceTelemetryVariant.objects.create(device_id=device["uuid"], telemetry_variant=variant)
        return Measurement.objects.create(device_telemetry_variant=dtv, measurement_type=link.measurement_type, **settings)

    def test_every_allowed_device_and_channel_is_published_settings_or_not(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        with_settings = self.create_node(owner, mesh, device_id=1)
        without = self.create_node(owner, mesh, device_id=2)
        Device.objects.filter(pk=with_settings["uuid"]).update(reading_interval_seconds=300)
        self.channel(with_settings, valid_min=0, valid_max=50)
        self.channel(without)
        self.fake_publisher.reset_mock()

        call_command("publish_quality_config", stdout=StringIO())

        # The publisher turns a row with nothing set into a delete, so cleared settings go too.
        devices = sorted(c.args[0].device_id for c in self.fake_publisher.publish_device_intervals.call_args_list)
        self.assertEqual(devices, [1, 2])
        channels = self.fake_publisher.publish_measurement_alarms.call_args_list
        self.assertEqual(sorted((c.args[1].valid_max is None) for c in channels), [False, True])

    def test_rejected_registrations_are_not_published(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        rejected = self.create_node(owner, mesh, device_id=1)
        Device.objects.filter(pk=rejected["uuid"]).update(is_allowed=False, reading_interval_seconds=600)
        self.channel(rejected, valid_min=0, valid_max=50)
        self.fake_publisher.reset_mock()

        call_command("publish_quality_config", stdout=StringIO())

        self.fake_publisher.publish_device_intervals.assert_not_called()
        self.fake_publisher.publish_measurement_alarms.assert_not_called()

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

    def test_without_a_time_limit_everything_is_published(self):
        counts = publish_all()

        self.assertTrue(counts["complete"])
        self.assertEqual(counts["variants"], TelemetryVariantMeasurement.objects.count())
