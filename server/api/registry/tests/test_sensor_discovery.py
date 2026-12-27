import uuid

from django.db import transaction

from registry.management.commands.consume_sensor_discovery import Command as DiscoveryCommand
from registry.models import DeviceTelemetryVariant, Measurement, MeasurementType, TelemetryVariant, TelemetryVariantMeasurement

from .helpers import RegistryTestCase, SeededCatalogTestCase

def _seed_discovery(
    mesh: dict,
    device_id: int,
    payload_kind: str,
    fields: list[str],
    field_units: dict[str, str | None] | None = None,
) -> None:
    event = {
        "mesh_id": mesh["id"],
        "device_id": device_id,
        "payload_kind": payload_kind,
        "fields": fields,
        "op": "upsert",
    }
    if field_units:
        event["field_units"] = field_units
    DiscoveryCommand._upsert(event)


class SensorDiscoveryConsumerTests(SeededCatalogTestCase):
    def test_discovery_creates_variant_measurement_type_and_measurement(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "telemetry:environment_metrics", ["temperature", "relative_humidity"])

        telemetry_variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")
        device_telemetry_variant = DeviceTelemetryVariant.objects.get(device__device_id=1, telemetry_variant=telemetry_variant)
        self.assertIsNotNone(device_telemetry_variant.last_seen)
        # environment_metrics has ~23 pre-seeded MeasurementTypes - only the two
        # discovered fields should have a Measurement row for this pairing.
        discovered_fields = set(
            Measurement.objects.filter(device_telemetry_variant=device_telemetry_variant).values_list("measurement_type__field_name", flat=True)
        )
        self.assertEqual(discovered_fields, {"temperature", "relative_humidity"})

    def test_seeded_measurement_type_native_unit_is_reused_not_overwritten(self):
        # temperature is pre-seeded by seed_measurement_catalog with native_unit="degC" -
        # get_or_create must find that row, not create a second one without a unit.
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "telemetry:environment_metrics", ["temperature"])

        measurement_type = MeasurementType.objects.get(
            payload_kind="telemetry:environment_metrics", field_name="temperature"
        )
        self.assertEqual(measurement_type.native_unit, "degC")
        self.assertEqual(measurement_type.quantity_kind, "physical_property")
        self.assertEqual(
            MeasurementType.objects.filter(
                payload_kind="telemetry:environment_metrics", field_name="temperature"
            ).count(),
            1,
        )

    def test_published_units_fill_in_a_computed_channels_empty_catalog_row(self):
        """A derived channel has no protobuf field to inherit a unit from, so its producer
        sends one - otherwise the row is created bare and nothing downstream can label the
        series."""

        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "derived", ["dew_point"], {"dew_point": "degC"})

        measurement_type = MeasurementType.objects.get(payload_kind="derived", field_name="dew_point")
        self.assertEqual(measurement_type.native_unit, "degC")
        # Derived from the unit rather than sent separately - the two aren't
        # independent facts. See mesh_things.units.
        self.assertEqual(measurement_type.quantity_kind, "physical_property")

    def test_units_backfill_a_row_discovered_before_units_were_published(self):
        # The state this shipped into: rows already existed with native_unit
        # NULL. The next discovery run fills them rather than needing a migration.
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "derived", ["dew_point"])
        self.assertIsNone(MeasurementType.objects.get(payload_kind="derived", field_name="dew_point").native_unit)

        _seed_discovery(mesh, 1, "derived", ["dew_point"], {"dew_point": "degC"})

        self.assertEqual(
            MeasurementType.objects.get(payload_kind="derived", field_name="dew_point").native_unit, "degC"
        )

    def test_published_units_never_overwrite_a_curated_one(self):
        """Discovery is a default, not an authority: a superuser correcting the catalog through
        the API outranks it, and a producer republishing every run must not undo that."""

        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)
        MeasurementType.objects.create(
            payload_kind="derived", field_name="dew_point", native_unit="degF", quantity_kind="physical_property"
        )

        _seed_discovery(mesh, 1, "derived", ["dew_point"], {"dew_point": "degC"})

        self.assertEqual(
            MeasurementType.objects.get(payload_kind="derived", field_name="dew_point").native_unit, "degF"
        )

    def test_an_unresolvable_unit_is_left_absent_rather_than_guessed(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "derived", ["mystery"], {"mystery": None})

        measurement_type = MeasurementType.objects.get(payload_kind="derived", field_name="mystery")
        self.assertIsNone(measurement_type.native_unit)
        self.assertIsNone(measurement_type.quantity_kind)

    def test_events_without_field_units_still_work(self):
        # Decoded telemetry (pipeline/decode_consumer.py) publishes discovery without
        # units and must be unaffected - the field is additive.
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "telemetry:device_metrics", ["battery_level"])

        self.assertTrue(
            Measurement.objects.filter(measurement_type__field_name="battery_level").exists()
        )

    def test_rediscovery_is_idempotent(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        self.create_node(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "telemetry:device_metrics", ["voltage", "battery_level"])
        first_id = DeviceTelemetryVariant.objects.get(device__device_id=1).id
        _seed_discovery(mesh, 1, "telemetry:device_metrics", ["voltage", "battery_level"])

        self.assertEqual(DeviceTelemetryVariant.objects.filter(device__device_id=1).count(), 1)
        self.assertEqual(DeviceTelemetryVariant.objects.get(device__device_id=1).id, first_id)
        self.assertEqual(Measurement.objects.filter(device_telemetry_variant_id=first_id).count(), 2)

    def test_discovery_for_unknown_device_is_a_noop(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        # No Device row created for device_id=999 - the sightings consumer would
        # normally create it first; discovery alone must not error or create one.
        _seed_discovery(mesh, 999, "telemetry:device_metrics", ["voltage"])

        self.assertFalse(DeviceTelemetryVariant.objects.filter(device__device_id=999).exists())

    def test_a_gateways_own_telemetry_is_discovered_too(self):
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        gateway = self.create_gateway(owner, mesh, device_id=1)

        _seed_discovery(mesh, 1, "telemetry:device_metrics", ["voltage"])

        device_telemetry_variant = DeviceTelemetryVariant.objects.get(device__pk=uuid.UUID(gateway["uuid"]))
        self.assertEqual(device_telemetry_variant.telemetry_variant.payload_kind, "telemetry:device_metrics")


class DeviceChannelEndpointTests(SeededCatalogTestCase):
    """What a device reports: its telemetry variants, and the flat list of its channels across them."""

    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner)
        self.node = self.create_node(self.owner, self.mesh, device_id=1)
        self.variants_url = f"/devices/{self.node['uuid']}/telemetry-variants"
        self.measurements_url = f"/devices/{self.node['uuid']}/measurements"

    def get(self, url, owner=None):
        return self.client.get(url, **self.auth_headers(owner or self.owner))

    def test_variants_and_channels_appear_as_they_are_discovered(self):
        self.assertEqual((self.get(self.variants_url).json(), self.get(self.measurements_url).json()), ([], []))
        _seed_discovery(self.mesh, 1, "telemetry:environment_metrics", ["temperature", "relative_humidity"])
        _seed_discovery(self.mesh, 1, "telemetry:device_metrics", ["voltage"])

        variants = self.get(self.variants_url).json()
        measurements = self.get(self.measurements_url).json()
        # One row each, so a duplicate would show here before the sets below hide it.
        self.assertEqual((len(variants), len(measurements)), (2, 3))
        self.assertEqual(
            {r["telemetry_variant"]["payload_kind"] for r in variants},
            {"telemetry:environment_metrics", "telemetry:device_metrics"},
        )
        # Channels are their own resource, not nested in the variants.
        self.assertNotIn("measurements", variants[0])
        rows = {r["measurement_type"]["channel"]: r["measurement_type"] for r in measurements}
        self.assertEqual(
            set(rows), {"environment_metrics.temperature", "environment_metrics.relative_humidity", "device_metrics.voltage"}
        )
        temperature = rows["environment_metrics.temperature"]
        self.assertEqual(
            (temperature["payload_kind"], temperature["field_name"], temperature["native_unit"]),
            ("telemetry:environment_metrics", "temperature", "degC"),
        )
        other = self.create_owner(name="B", email="b@example.com")
        for url in (self.variants_url, self.measurements_url):
            self.assertEqual(self.get(url, other).status_code, 404)

    def test_an_owner_sets_their_own_devices_range_and_no_one_else(self):
        """Unlike the catalog default, this is not superuser-gated: it only affects the owner's device."""
        _seed_discovery(self.mesh, 1, "telemetry:environment_metrics", ["temperature"])
        url = f"{self.measurements_url}/{self.get(self.measurements_url).json()[0]['id']}"
        intruder = self.create_owner(name="Mallory", email="mallory@example.com")

        def put(body, owner=None):
            return self.client.put(url, body, format="json", **self.auth_headers(owner or self.owner))

        self.assertEqual(put({"valid_min": -40}).status_code, 400)
        self.assertIn(put({"valid_min": -40, "valid_max": 85}, intruder).status_code, (403, 404))
        resp = put({"valid_min": -40, "valid_max": 85})
        self.assertEqual((resp.json()["valid_min"], resp.json()["valid_max"]), (-40, 85))

    def test_computed_channels_link_to_the_device_like_measured_ones(self):
        # The worker publishes sensor-discovery events for its computed channels.
        _seed_discovery(self.mesh, 1, "telemetry:environment_metrics", ["temperature"])
        _seed_discovery(self.mesh, 1, "computed:derived", ["dew_point"])
        _seed_discovery(self.mesh, 1, "computed:quality", ["completeness_ratio"])

        rows = self.get(self.measurements_url).json()

        by_channel = {r["measurement_type"]["channel"]: r["measurement_type"]["origin"] for r in rows}
        self.assertEqual(
            by_channel,
            {
                "environment_metrics.temperature": "measured",
                "derived.dew_point": "computed",
                "quality.completeness_ratio": "computed",
            },
        )


class CatalogTests(SeededCatalogTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(self.admin)
        MeasurementType.objects.create(payload_kind="computed:derived", field_name="no2_ppb")

    def get(self, url):
        return self.client.get(url, **self.auth_headers(self.owner)).json()

    def test_measurement_types_filter_by_namespace_payload_kind_and_field(self):
        def kinds(rows):
            return {r["payload_kind"].split(":", 1)[0] for r in rows}

        cases = [
            ("", lambda rows: kinds(rows) == {"telemetry", "computed"}),
            ("?kind=computed", lambda rows: kinds(rows) == {"computed"} and "no2_ppb" in {r["field_name"] for r in rows}),
            ("?kind=telemetry", lambda rows: kinds(rows) == {"telemetry"}),
            # The filter appends the colon, so "derive" does not match "derived:".
            ("?kind=derive", lambda rows: rows == []),
            ("?kind=nonsense", lambda rows: rows == []),
            ("?payload_kind=telemetry:environment_metrics",
             lambda rows: {r["payload_kind"] for r in rows} == {"telemetry:environment_metrics"}),
            ("?field_name=temperature", lambda rows: bool(rows) and {r["field_name"] for r in rows} == {"temperature"}),
            ("?payload_kind=telemetry:environment_metrics&field_name=temperature", lambda rows: len(rows) == 1),
        ]
        for query, holds in cases:
            with self.subTest(query):
                self.assertTrue(holds(self.get(f"/measurements{query}")))

    def test_quality_metrics_are_catalogued_with_units_and_alarms_are_not(self):
        rows = {r["field_name"]: r for r in self.get("/measurements?payload_kind=computed:quality")}

        self.assertEqual(set(rows), {"completeness_ratio", "observed", "expected", "largest_gap_seconds"})
        self.assertEqual(
            (rows["completeness_ratio"]["native_unit"], rows["largest_gap_seconds"]["native_unit"]), ("ratio", "s")
        )
        # The channel must match the InfluxDB series, or a curated bound never matches real data.
        self.assertEqual(rows["completeness_ratio"]["channel"], "quality.completeness_ratio")
        # Alarms are an event log with free-text messages, not a measurement series.
        self.assertEqual(self.get("/measurements?payload_kind=computed:alarms"), [])
        by_origin = {}
        for r in self.get("/measurements"):
            by_origin.setdefault(r["origin"], set()).add(r["payload_kind"].split(":")[0])
        self.assertEqual(by_origin, {"computed": {"computed"}, "measured": {"telemetry"}})
        variant = TelemetryVariant.objects.get(payload_kind="telemetry:environment_metrics")
        links = self.get(f"/telemetry-variants/{variant.id}/measurements")
        self.assertIn("temperature", {link["measurement_type"]["field_name"] for link in links})

    def test_a_superuser_curates_measurement_types_but_not_their_identity(self):
        def call(method, url, body=None):
            return getattr(self.client, method)(url, body, format="json", **self.auth_headers(self.admin))

        created = call(
            "post", "/measurements", {"payload_kind": "telemetry:custom", "field_name": "widget_count", "native_unit": "count"}
        )
        self.assertEqual(created.status_code, 201)
        url = f"/measurements/{created.json()['id']}"
        # The conflict surfaces as a database error; the savepoint keeps the test usable.
        with transaction.atomic():
            dup = call("post", "/measurements", {"payload_kind": "telemetry:environment_metrics", "field_name": "temperature"})
        self.assertEqual(dup.status_code, 409)

        resp = call("put", url, {
            "vocabulary_uri": "https://example.org/w", "native_unit": "pieces", "payload_kind": "telemetry:hijacked", "field_name": "x",
        })
        self.assertEqual(resp.json()["vocabulary_uri"], "https://example.org/w")
        row = MeasurementType.objects.get(pk=uuid.UUID(created.json()["id"]))
        self.assertEqual((row.payload_kind, row.field_name, row.native_unit), ("telemetry:custom", "widget_count", "pieces"))
        self.assertEqual(call("delete", url).status_code, 204)
        self.assertFalse(MeasurementType.objects.filter(pk=row.pk).exists())

    def test_a_superuser_curates_telemetry_variants_but_not_their_payload_kind(self):
        variant = TelemetryVariant.objects.create(payload_kind="telemetry:custom_metrics")
        url = f"/telemetry-variants/{variant.id}"

        resp = self.client.put(
            url,
            {"payload_kind": "telemetry:hijacked", "name": "Custom", "default_reading_interval_seconds": 900},
            format="json",
            **self.auth_headers(self.admin),
        )

        self.assertEqual(resp.json()["default_reading_interval_seconds"], 900)
        variant.refresh_from_db()
        self.assertEqual(
            (variant.payload_kind, variant.name, variant.default_reading_interval_seconds),
            ("telemetry:custom_metrics", "Custom", 900),
        )
        self.assertIn(str(variant.id), {v["id"] for v in self.get("/telemetry-variants")})
        self.assertEqual(self.client.delete(url, **self.auth_headers(self.admin)).status_code, 204)
        self.assertFalse(TelemetryVariant.objects.filter(pk=variant.id).exists())
