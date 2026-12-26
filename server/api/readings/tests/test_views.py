"""The readings views"""

from datetime import datetime, timezone
from unittest import mock
from unittest.mock import MagicMock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from readings import influx_client, views
from registry.auth import hash_api_key
from registry.models import Device, MeasurementType, Mesh, Owner


@override_settings(ROOT_URLCONF="api_project.urls_readings")
class ReadingsTestCase(APITestCase):
    """Registers one owner and one device"""

    VALID_TOKEN = "valid-test-token"
    NODE_ID = 123
    # A second mesh, so tests can prove a node number alone does not grant
    # access
    OTHER_CHANNEL = "OtherMesh"

    def setUp(self):
        super().setUp()
        cache.clear()

        self.owner = Owner.objects.create_user(
            email="owner@example.com", name="Owner", api_key_hash=hash_api_key(self.VALID_TOKEN)
        )
        self.mesh = Mesh.objects.create(owner=self.owner, channel_id="LongFast", psk_b64="AQ==")
        self.device = Device.objects.create(mesh=self.mesh, device_id=self.NODE_ID, is_gateway=False)
        self.mesh_id = str(self.mesh.id)
        self.device_uuid = str(self.device.id)

        self.fake_client = MagicMock()
        self.fake_client.ping.return_value = True
        self.fake_client.timeseries.return_value = [
            {"field": "battery_level", "points": [{"time": "2026-01-01T00:00:00+00:00", "value": 87.0}]}
        ]
        self.fake_client.latest.return_value = self.fake_client.timeseries.return_value
        self.fake_client.latest_all.return_value = [
            {
                "measurement": "device_metrics",
                "field": "battery_level",
                "value": 87.0,
                "time": "2026-01-01T00:00:00+00:00",
            }
        ]
        self.fake_client.device_metrics.return_value = {
            "points_ingested": 190.0,
            "range_ratio": 0.98,
            "alarms_by_detector": {"range": 2},
            "channels": [
                {
                    "channel": "device_metrics.battery_level",
                    "completeness_ratio": 0.95,
                    "observed": 190.0,
                    "expected": 200.0,
                    "largest_gap_seconds": 300.0,
                }
            ],
        }
        self._original_client = influx_client._client
        influx_client._client = self.fake_client

    def tearDown(self):
        influx_client._client = self._original_client
        cache.clear()
        super().tearDown()

    def auth_headers(self, token=None):
        return {"HTTP_AUTHORIZATION": f"Bearer {token or self.VALID_TOKEN}"}

    def node_url(self, suffix="", mesh_id=None, node_id=None):
        base = f"/readings/meshes/{mesh_id or self.mesh_id}/nodes/{node_id or self.NODE_ID}"
        return f"{base}/{suffix}" if suffix else base

    def uuid_url(self, suffix="", device_uuid=None):
        base = f"/readings/devices/{device_uuid or self.device_uuid}"
        return f"{base}/{suffix}" if suffix else base


class HealthTests(ReadingsTestCase):
    def test_health_ok_without_auth(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    def test_health_reports_503_when_influx_unreachable(self):
        self.fake_client.ping.side_effect = RuntimeError("connection refused")
        self.assertEqual(self.client.get("/health").status_code, 503)


class AuthenticationTests(ReadingsTestCase):
    """The bearer key is checked against the owners table directly"""

    def test_missing_token_is_401(self):
        self.assertEqual(self.client.get(self.node_url(), {"channel": "device_metrics.battery_level"}).status_code, 401)
        self.assertEqual(self.client.get(self.node_url("quality")).status_code, 401)

    def test_valid_token_is_accepted(self):
        self.assertEqual(self.client.get(self.node_url("latest"), **self.auth_headers()).status_code, 200)

    def test_unknown_token_is_401(self):
        resp = self.client.get(self.node_url("latest"), **self.auth_headers("nonsense"))
        self.assertEqual(resp.status_code, 401)

    def test_access_token_query_param_fallback(self):
        resp = self.client.get(f"{self.node_url('latest')}?access_token={self.VALID_TOKEN}")
        self.assertEqual(resp.status_code, 200)

    def test_a_device_registered_now_is_queryable_now(self):
        fresh = Device.objects.create(mesh=self.mesh, device_id=999, is_gateway=False)

        resp = self.client.get(self.node_url("latest", node_id=999), **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(str(fresh.mesh_id), self.mesh_id)

    def test_an_unverified_owner_can_still_read(self):
        """Reading data needs an authenticated owner"""
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])

        self.assertEqual(self.client.get(self.node_url("latest"), **self.auth_headers()).status_code, 200)


class DeviceScopingTests(ReadingsTestCase):
    """A key reaches the meshes it owns, and nothing else."""

    def test_an_unregistered_node_on_your_own_mesh_is_readable(self):
        # Nodes are auto-discovered, so telemetry can arrive before the Device
        # row exists. The owner of the mesh it arrived on may still read it.
        resp = self.client.get(self.node_url("latest", node_id=4242), **self.auth_headers())

        self.assertEqual(resp.status_code, 200)

    def test_an_unregistered_node_on_someone_elses_mesh_is_404(self):
        other = Owner.objects.create_user(email="other-unreg@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")

        resp = self.client.get(
            self.node_url("latest", mesh_id=str(other_mesh.id), node_id=4242), **self.auth_headers()
        )

        self.assertEqual(resp.status_code, 404)

    def test_a_mesh_that_does_not_exist_is_404(self):
        resp = self.client.get(
            self.node_url("latest", mesh_id="00000000-0000-0000-0000-000000000000", node_id=1),
            **self.auth_headers(),
        )

        self.assertEqual(resp.status_code, 404)

    def test_own_device_is_allowed(self):
        self.assertEqual(self.client.get(self.node_url("latest"), **self.auth_headers()).status_code, 200)

    def test_another_owners_device_is_404(self):
        other = Owner.objects.create_user(email="other@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")
        Device.objects.create(mesh=other_mesh, device_id=777, is_gateway=False)

        resp = self.client.get(self.node_url("latest", mesh_id=str(other_mesh.id), node_id=777), **self.auth_headers())

        self.assertEqual(resp.status_code, 404)

    def test_same_node_number_in_a_mesh_you_do_not_own_is_404(self):
        """Node numbers are only unique among allowed registrations"""

        other = Owner.objects.create_user(email="other2@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")

        resp = self.client.get(
            self.node_url("latest", mesh_id=str(other_mesh.id), node_id=self.NODE_ID), **self.auth_headers()
        )

        self.assertEqual(resp.status_code, 404)

    def test_superuser_sees_devices_that_are_not_theirs(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        other = Owner.objects.create_user(email="other3@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")
        Device.objects.create(mesh=other_mesh, device_id=555, is_gateway=False)

        resp = self.client.get(self.node_url("latest", mesh_id=str(other_mesh.id), node_id=555), **self.auth_headers())

        self.assertEqual(resp.status_code, 200)

    def _someone_elses_device(self, email, node_id):
        other = Owner.objects.create_user(email=email, name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")
        device = Device.objects.create(mesh=other_mesh, device_id=node_id, is_gateway=False)
        return other_mesh, device

    def test_a_public_mesh_is_readable_by_anyone(self):
        other_mesh, _ = self._someone_elses_device("public-owner@example.com", 888)
        other_mesh.is_public = True
        other_mesh.save(update_fields=["is_public"])

        resp = self.client.get(
            self.node_url("latest", mesh_id=str(other_mesh.id), node_id=888), **self.auth_headers()
        )

        self.assertEqual(resp.status_code, 200)

    def test_a_public_device_is_reachable_by_its_uuid_too(self):
        """devices_by_uuid is cached per request, so it has to widen with is_public."""
        other_mesh, device = self._someone_elses_device("uuid-public@example.com", 2222)
        other_mesh.is_public = True
        other_mesh.save(update_fields=["is_public"])

        resp = self.client.get(f"/readings/devices/{device.id}/latest", **self.auth_headers())

        self.assertEqual(resp.status_code, 200)


class AnonymousLatestTests(ReadingsTestCase):
    """Latest readings on a public mesh are open; everything else still needs credentials."""

    def make_public(self):
        self.mesh.is_public = True
        self.mesh.save(update_fields=["is_public"])

    def test_a_public_device_is_readable_without_credentials(self):
        self.make_public()

        by_node = self.client.get(self.node_url("latest"))
        by_uuid = self.client.get(self.uuid_url("latest"))

        self.assertEqual(by_node.status_code, 200)
        self.assertEqual(by_uuid.status_code, 200)
        self.assertEqual(by_uuid.json()["mesh_id"], self.mesh_id)
        self.assertEqual(by_uuid.json()["node_id"], self.NODE_ID)

    def test_a_private_device_is_a_404(self):
        self.assertEqual(self.client.get(self.node_url("latest")).status_code, 404)
        self.assertEqual(self.client.get(self.uuid_url("latest")).status_code, 404)

    def test_a_rejected_device_is_not_reachable_by_uuid(self):
        self.make_public()
        Device.objects.filter(pk=self.device_uuid).update(is_allowed=False)

        self.assertEqual(self.client.get(self.uuid_url("latest")).status_code, 404)

    def test_timeseries_and_quality_still_need_credentials(self):
        self.make_public()

        self.assertEqual(self.client.get(self.uuid_url(), {"channel": "device_metrics.battery_level"}).status_code, 401)
        self.assertEqual(self.client.get(self.uuid_url("quality")).status_code, 401)


class ReadingsViewTests(ReadingsTestCase):
    def test_readings_shape(self):
        resp = self.client.get(self.node_url(), {"payload_kind": "telemetry:device_metrics"}, **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["mesh_id"], self.mesh_id)
        self.assertEqual(body["node_id"], self.NODE_ID)
        self.assertEqual(body["series"][0]["channel"], "device_metrics.battery_level")

    def test_measurement_is_required(self):
        self.assertEqual(self.client.get(self.node_url(), **self.auth_headers()).status_code, 400)

    def test_value_error_from_the_client_is_a_400(self):
        self.fake_client.timeseries.side_effect = ValueError("Invalid measurement")

        resp = self.client.get(self.node_url(), {"measurement": "whatever"}, **self.auth_headers())

        self.assertEqual(resp.status_code, 400)


class QualityViewTests(ReadingsTestCase):
    def test_quality_shape(self):
        resp = self.client.get(self.node_url("quality"), **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["points_ingested"], 190.0)
        self.assertEqual(body["alarms_by_detector"], {"range": 2})
        self.assertEqual(body["channels"][0]["channel"], "device_metrics.battery_level")

    def test_default_window_is_the_last_hour(self):
        self.client.get(self.node_url("quality"), **self.auth_headers())

        args = self.fake_client.device_metrics.call_args.args
        self.assertEqual((str(args[0]), args[1], args[2], args[3]), (self.mesh_id, self.NODE_ID, "-1h", "now()"))


class LatestAllTests(ReadingsTestCase):
    """Omitting ?payload_kind= returns every channel"""

    def setUp(self):
        super().setUp()
        # 0001_initial seeds the catalog, so this channel already exists.
        MeasurementType.objects.update_or_create(
            payload_kind="telemetry:device_metrics",
            field_name="battery_level",
            defaults={"native_unit": "%", "quantity_kind": "ratio"},
        )

    def test_readings_are_annotated_from_the_catalog(self):
        resp = self.client.get(self.node_url("latest"), **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        reading = resp.json()["readings"][0]
        self.assertEqual(reading["value"], 87.0)
        self.assertEqual(reading["unit"], "%")
        self.assertEqual(reading["quantity_kind"], "ratio")
        self.assertEqual(reading["origin"], "measured")

    def test_an_uncatalogued_field_still_comes_back(self):
        MeasurementType.objects.all().delete()

        reading = self.client.get(self.node_url("latest"), **self.auth_headers()).json()["readings"][0]

        self.assertEqual(reading["value"], 87.0)
        self.assertIsNone(reading["unit"])

    def test_measurement_given_uses_the_series_shape(self):
        resp = self.client.get(self.node_url("latest"), {"payload_kind": "telemetry:device_metrics"}, **self.auth_headers())

        self.assertEqual(resp.json()["payload_kind"], "telemetry:device_metrics")
        self.assertNotIn("readings", resp.json())
        self.fake_client.latest_all.assert_not_called()

    def test_a_reading_speaks_the_same_vocabulary_as_the_catalog(self):
        """Storage flattens `telemetry:device_metrics` to `device_metrics`; the API must not
        hand that back as the payload_kind."""
        reading = self.client.get(self.node_url("latest"), **self.auth_headers()).json()["readings"][0]

        self.assertEqual(reading["payload_kind"], "telemetry:device_metrics")
        self.assertEqual(reading["field_name"], "battery_level")
        self.assertEqual(reading["channel"], "device_metrics.battery_level")

    def test_an_uncatalogued_channel_still_gets_its_namespace_back(self):
        MeasurementType.objects.all().delete()

        reading = self.client.get(self.node_url("latest"), **self.auth_headers()).json()["readings"][0]

        self.assertEqual(reading["payload_kind"], "telemetry:device_metrics")
        self.assertEqual(reading["field_name"], "battery_level")

    def test_channel_is_always_payload_kind_and_field_name(self):
        """The three fields have to agree, or a consumer cannot join a reading to its catalog
        row."""
        for reading in self.client.get(self.node_url("latest"), **self.auth_headers()).json()["readings"]:
            with self.subTest(channel=reading["channel"]):
                measurement = reading["payload_kind"].split(":", 1)[-1]
                self.assertEqual(reading["channel"], f"{measurement}.{reading['field_name']}")

    def test_asking_by_channel_reports_the_namespaced_payload_kind(self):
        resp = self.client.get(
            self.node_url(), {"channel": "device_metrics.battery_level"}, **self.auth_headers()
        )

        self.assertEqual(resp.json()["payload_kind"], "telemetry:device_metrics")


class DeviceUuidAddressingTests(ReadingsTestCase):
    """Getting a device by uuid or nodeID should be the same"""

    def test_uuid_and_node_addresses_agree(self):
        by_uuid = self.client.get(self.uuid_url("latest"), **self.auth_headers())
        by_node = self.client.get(self.node_url("latest"), **self.auth_headers())

        self.assertEqual(by_uuid.status_code, 200)
        self.assertEqual(by_uuid.json(), by_node.json())

    def test_unknown_uuid_is_404(self):
        resp = self.client.get(
            self.uuid_url("latest", device_uuid="99999999-9999-9999-9999-999999999999"), **self.auth_headers()
        )
        self.assertEqual(resp.status_code, 404)

    def test_another_owners_uuid_is_404(self):
        other = Owner.objects.create_user(email="other4@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")
        theirs = Device.objects.create(mesh=other_mesh, device_id=888, is_gateway=False)

        resp = self.client.get(self.uuid_url("latest", device_uuid=str(theirs.id)), **self.auth_headers())

        self.assertEqual(resp.status_code, 404)

    def test_a_node_number_on_the_uuid_route_is_404(self):
        self.assertEqual(self.client.get("/readings/devices/123/latest", **self.auth_headers()).status_code, 404)


class RoleTrimmingTests(ReadingsTestCase):
    """The readings role can't get anything from registry"""

    def test_registry_routes_are_absent(self):
        for path in ("/owners", "/meshes", "/devices", "/metrics", "/admin", "/schema", "/docs"):
            self.assertEqual(self.client.get(path, **self.auth_headers()).status_code, 404, path)

    def test_unmatched_paths_answer_json_not_html(self):
        resp = self.client.get("/nope", **self.auth_headers())

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp["Content-Type"], "application/json")
        self.assertIn("detail", resp.json())

    def test_the_old_prefixed_paths_are_gone(self):
        for path in (f"/data/meshes/{self.mesh_id}/nodes/{self.NODE_ID}/latest", self.node_url("timeseries")):
            self.assertEqual(self.client.get(path, **self.auth_headers()).status_code, 404, path)


class MeshStatsTests(ReadingsTestCase):
    def setUp(self):
        super().setUp()
        self.gateway = Device.objects.create(mesh=self.mesh, device_id=100, is_gateway=True)
        self.fake_client.mesh_stats.return_value = {
            "traffic": {
                "67": {"packets": 2, "receptions": 4, "bytes": 80, "rejected_packets": 0, "points": []},
                "1": {"packets": 3, "receptions": 6, "bytes": 30, "rejected_packets": 0, "points": []},
                "unknown": {"packets": 1, "receptions": 1, "bytes": 40, "rejected_packets": 1, "points": []},
            },
            "nodes": {
                str(self.NODE_ID): {"packets": 2, "receptions": 4},
                "4242": {"packets": 3, "receptions": 6},
                "5": {"receptions": 1},
            },
            "gateways": {
                "100": {"receptions": 8, "direct_receptions": 3, "signal_receptions": 4, "rx_snr_sum": 20.0, "rx_rssi_sum": -400.0},
                "200": {"receptions": 2},
            },
            "hops": {"unknown": {"packets": 1}, "2": {"packets": 2}, "0": {"packets": 3}},
            "signal": {("snr", "5"): {"receptions": 3}, ("snr", "-2.5"): {"receptions": 1}, ("rssi", "-100"): {"receptions": 4}},
            "gateway_pairs": {
                ("100", "200"): {"common_packets": 3, "signal_pairs": 2, "snr_diff_sum": 5.0, "rssi_diff_sum": 20.0},
                ("100", "300"): {"common_packets": 1, "signal_pairs": 0, "snr_diff_sum": 0.0, "rssi_diff_sum": 0.0},
            },
            "relays": {("100", str(self.NODE_ID & 0xFF)): {"receptions": 4}},
            "activity": {"nodes": [{"time": "2026-10-01T00:00:00+00:00", "value": 2}], "gateways": []},
            "airtime": {"channel_utilization": {"mean": 10.0, "peak": 30.0, "points": []}},
        }

    def stats_url(self, mesh_id=None):
        return f"/readings/meshes/{mesh_id or self.mesh_id}/stats"

    def test_summarises_packets_receptions_and_nodes(self):
        resp = self.client.get(self.stats_url(), {"range": "7d"}, **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        mesh_id, start, hourly_start, window, activity_window = self.fake_client.mesh_stats.call_args.args
        self.assertEqual((mesh_id, start, window, activity_window), (self.mesh_id, "-7d", "1h", "1d"))
        self.assertTrue(hourly_start.endswith(":00:00Z"))
        self.assertEqual(
            body["summary"],
            {
                "packets": 6,
                "receptions": 11,
                "receptions_per_packet": 11 / 6,
                "bytes": 150,
                "decoded_packets": 5,
                "rejected_packets": 1,
                "active_nodes": 2,
                "channel_utilization_mean": 10.0,
                "channel_utilization_peak": 30.0,
            },
        )
        self.assertEqual(
            [(t["portnum"], t["name"]) for t in body["traffic"]],
            [(1, "TEXT_MESSAGE_APP"), (67, "TELEMETRY_APP"), (None, "ENCRYPTED")],
        )

    def test_ranks_nodes_by_packets_and_links_registered_ones(self):
        body = self.client.get(self.stats_url(), **self.auth_headers()).json()

        self.assertEqual([n["node_id"] for n in body["nodes"]], [4242, self.NODE_ID])
        self.assertIsNone(body["nodes"][0]["device_uuid"])
        self.assertEqual(body["nodes"][1]["device_uuid"], self.device_uuid)
        self.assertEqual(
            body["gateways"][0],
            {
                "node_id": 100,
                "device_uuid": str(self.gateway.id),
                "receptions": 8,
                "share": 0.8,
                "direct_receptions": 3,
                "rx_snr_mean": 5.0,
                "rx_rssi_mean": -100.0,
            },
        )
        self.assertIsNone(body["gateways"][1]["rx_snr_mean"])

    def test_orders_hops_and_signal_buckets(self):
        body = self.client.get(self.stats_url(), **self.auth_headers()).json()

        self.assertEqual([h["hops"] for h in body["hops"]], [0, 2, None])
        self.assertEqual([b["bucket"] for b in body["signal"]["snr"]], [-2.5, 5.0])
        self.assertEqual(body["signal"]["rssi"], [{"bucket": -100.0, "receptions": 4}])

    def test_pairs_gateways_and_offers_relay_candidates(self):
        body = self.client.get(self.stats_url(), **self.auth_headers()).json()

        self.assertEqual(
            body["gateway_pairs"][0],
            {
                "gateway_a": 100,
                "gateway_b": 200,
                "device_uuid_a": str(self.gateway.id),
                "device_uuid_b": None,
                "common_packets": 3,
                "snr_diff_mean": 2.5,
                "rssi_diff_mean": 10.0,
            },
        )
        self.assertIsNone(body["gateway_pairs"][1]["snr_diff_mean"])
        self.assertEqual(body["relays"][0]["relay"], self.NODE_ID & 0xFF)
        self.assertEqual(body["relays"][0]["candidates"], [{"node_id": self.NODE_ID, "device_uuid": self.device_uuid}])
        self.assertEqual(body["activity"]["nodes"][0]["value"], 2)

    def test_defaults_to_24h_and_rejects_other_ranges(self):
        self.client.get(self.stats_url(), **self.auth_headers())
        self.assertEqual(self.fake_client.mesh_stats.call_args.args[1], "-24h")

        self.assertEqual(self.client.get(self.stats_url(), {"range": "2h"}, **self.auth_headers()).status_code, 400)

    def test_repeated_calls_within_a_minute_are_served_from_the_cache(self):
        self.client.get(self.stats_url(), **self.auth_headers())
        self.client.get(self.stats_url(), **self.auth_headers())

        self.fake_client.mesh_stats.assert_called_once()

    def test_a_private_mesh_is_404_without_credentials_and_a_public_one_is_readable(self):
        self.assertEqual(self.client.get(self.stats_url()).status_code, 404)

        self.mesh.is_public = True
        self.mesh.save(update_fields=["is_public"])
        self.assertEqual(self.client.get(self.stats_url()).status_code, 200)

    def test_someone_elses_private_mesh_is_404(self):
        other = Owner.objects.create_user(email="stats-other@example.com", name="Other")
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")

        resp = self.client.get(self.stats_url(str(other_mesh.id)), **self.auth_headers())

        self.assertEqual(resp.status_code, 404)
        self.fake_client.mesh_stats.assert_not_called()


class MeshUptimeTests(ReadingsTestCase):
    NOW = datetime(2026, 10, 3, 2, 30, tzinfo=timezone.utc)

    def days(self, *heard, now=NOW):
        self.fake_client.heard_hours.return_value = [f"2026-{hour}:00:00+00:00" for hour in heard]
        body = views._mesh_uptime(str(self.mesh.id), now)
        return [(str(day["date"]), day["hours_heard"], day["hours"]) for day in body["days"]]

    def uptime_url(self, mesh_id=None):
        return f"/readings/meshes/{mesh_id or self.mesh.id}/uptime"

    def test_counts_from_the_first_hour_heard_and_lists_the_silent_days_after_it(self):
        self.assertEqual(
            self.days("09-30T22", "10-02T00", "10-02T01"),
            [("2026-09-30", 1, 2), ("2026-10-01", 0, 24), ("2026-10-02", 2, 24), ("2026-10-03", 0, 2)],
        )
        self.assertEqual(self.fake_client.heard_hours.call_args.args, (str(self.mesh.id), "2026-07-06T00:00:00Z"))

    def test_the_current_hour_counts_only_once_heard(self):
        self.assertEqual(self.days("10-03T00"), [("2026-10-03", 1, 2)])
        self.assertEqual(self.days("10-03T00", "10-03T02"), [("2026-10-03", 2, 3)])

    def test_an_hour_just_over_is_not_silent_until_it_can_have_been_written(self):
        self.assertEqual(self.days("10-03T00", now=self.NOW.replace(minute=4)), [("2026-10-03", 1, 1)])
        self.assertEqual(self.days("10-03T00", now=self.NOW.replace(minute=5)), [("2026-10-03", 1, 2)])

    def test_today_is_left_out_while_none_of_its_hours_can_be_judged(self):
        self.assertEqual(self.days("10-02T23", now=self.NOW.replace(hour=0)), [("2026-10-02", 1, 1)])

    def test_a_mesh_never_heard_has_no_days(self):
        self.assertEqual(self.days(), [])

    def test_is_readable_as_the_mesh_is_and_cached(self):
        self.fake_client.heard_hours.return_value = []
        self.assertEqual(self.client.get(self.uptime_url()).status_code, 404)
        self.fake_client.heard_hours.assert_not_called()

        resp = self.client.get(self.uptime_url(), **self.auth_headers())
        self.client.get(self.uptime_url(), **self.auth_headers())
        self.assertEqual((resp.status_code, resp.json()["days"]), (200, []))
        self.fake_client.heard_hours.assert_called_once()

        self.mesh.is_public = True
        self.mesh.save(update_fields=["is_public"])
        self.assertEqual(self.client.get(self.uptime_url()).status_code, 200)


class NodeTrafficTests(ReadingsTestCase):
    def setUp(self):
        super().setUp()
        self.fake_client.node_traffic.return_value = {
            "ports": {
                "67": {"packets": 5, "points": [{"time": "2026-10-01T00:00:00+00:00", "value": 5}]},
                "unknown": {"packets": 2, "points": [{"time": "2026-10-01T00:00:00+00:00", "value": 2}]},
                "3": {"packets": 1, "points": [{"time": "2026-10-01T00:00:00+00:00", "value": 1}]},
            },
            "totals": {"packets": 8, "receptions": 14},
            "points": [{"time": "2026-10-01T00:00:00+00:00", "value": 8}],
            "gateways": {
                "300": {"packets": 2, "direct_packets": 0, "snr_mean": None, "snr": []},
                "100": {
                    "packets": 7,
                    "direct_packets": 6,
                    "snr_mean": 5.5,
                    "snr": [{"time": "2026-10-01T00:00:00+00:00", "value": 5.5}],
                },
                "200": {"packets": 4, "direct_packets": 0, "snr_mean": None, "snr": []},
            },
        }

    def test_gateways_most_packets_first_named_when_allowed(self):
        named = Device.objects.create(mesh=self.mesh, device_id=100, is_gateway=True)
        Device.objects.create(mesh=self.mesh, device_id=200, is_gateway=True, is_allowed=False)

        body = self.client.get(self.uuid_url("traffic"), **self.auth_headers()).json()

        self.assertEqual(
            [(g["gateway_id"], g["gateway_uuid"], g["packets"]) for g in body["gateways"]],
            [(100, str(named.id), 7), (200, None, 4), (300, None, 2)],
        )
        self.assertEqual(body["gateways"][0]["snr"], [{"time": "2026-10-01T00:00:00+00:00", "value": 5.5}])

    def test_packets_by_port_busiest_first(self):
        resp = self.client.get(self.uuid_url("traffic"), {"range": "7d"}, **self.auth_headers())

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        mesh_id, node_id, _, window = self.fake_client.node_traffic.call_args.args
        self.assertEqual((mesh_id, node_id, window), (self.mesh_id, self.NODE_ID, "6h"))
        self.assertEqual((body["packets"], body["receptions"]), (8, 14))
        self.assertEqual(
            [(p["portnum"], p["name"], p["packets"]) for p in body["ports"]],
            [(67, "TELEMETRY_APP", 5), (None, "ENCRYPTED", 2), (3, "POSITION_APP", 1)],
        )
        self.assertEqual(body["ports"][0]["points"], [{"time": "2026-10-01T00:00:00+00:00", "value": 5}])

    def test_a_new_version_does_not_serve_a_body_cached_by_the_previous_one(self):
        self.client.get(self.uuid_url("traffic"), **self.auth_headers())
        with mock.patch("mesh_things.__version__", "99.0.0"):
            self.client.get(self.uuid_url("traffic"), **self.auth_headers())

        self.assertEqual(self.fake_client.node_traffic.call_count, 2)

    def test_public_meshes_only_without_credentials(self):
        self.assertEqual(self.client.get(self.node_url("traffic")).status_code, 404)
        self.mesh.is_public = True
        self.mesh.save(update_fields=["is_public"])
        self.assertEqual(self.client.get(self.node_url("traffic")).status_code, 200)
        self.assertEqual(self.client.get(self.node_url("traffic"), {"range": "2d"}).status_code, 400)


class AlarmListTests(ReadingsTestCase):
    """What fired, for a mesh or one of its devices, newest first."""

    def alarm(self, **fields):
        return {
            "time": "2026-12-24T10:00:00+00:00", "node_id": self.NODE_ID, "channel": "environment_metrics.temperature",
            "detector": "range", "value": 41.5, "message": "above 40", "source": "stream", "repeat": False, **fields,
        }

    def setUp(self):
        super().setUp()
        self.fake_client.alarms.return_value = ([
            self.alarm(),
            # A device alarm has no channel, and an unregistered node no registration.
            self.alarm(node_id=999, channel=None, detector="absence", value=None, message="silent for 2h"),
        ], None)

    def test_a_meshs_alarms_name_the_registration_of_each_node(self):
        body = self.client.get(f"/readings/meshes/{self.mesh_id}/alarms", **self.auth_headers()).json()

        first, absence = body["alarms"]
        self.assertEqual(first["device_uuid"], self.device_uuid)
        self.assertEqual((absence["channel"], absence["device_uuid"], absence["value"]), (None, None, None))
        self.assertIsNone(body["next_before"])
        self.assertEqual(self.fake_client.alarms.call_args.kwargs["node_id"], None)

    def test_a_devices_alarms_are_its_own_and_the_filters_are_passed_on(self):
        self.client.get(
            self.uuid_url("alarms"),
            {"detector": "range", "channel": "environment_metrics.temperature", "repeats": "false", "before": "2026-12-24T09:00:00Z"},
            **self.auth_headers(),
        )

        call = self.fake_client.alarms.call_args
        self.assertEqual(call.args[0], self.mesh_id)
        self.assertEqual(call.kwargs["node_id"], self.NODE_ID)
        self.assertEqual(call.kwargs["detector"], "range")
        self.assertEqual(call.kwargs["channel"], "environment_metrics.temperature")
        self.assertFalse(call.kwargs["repeats"])
        self.assertEqual(call.kwargs["before"], "2026-12-24T09:00:00Z")

    def test_a_full_page_says_where_the_next_one_starts(self):
        alarms, _ = self.fake_client.alarms.return_value
        self.fake_client.alarms.return_value = (alarms, "2026-12-24T10:00:00.000000Z~2")

        body = self.client.get(f"/readings/meshes/{self.mesh_id}/alarms", {"limit": 2}, **self.auth_headers()).json()

        self.assertEqual(body["next_before"], "2026-12-24T10:00:00.000000Z~2")
        self.assertEqual(self.fake_client.alarms.call_args.kwargs["limit"], 2)

    def test_a_bad_cursor_is_a_400(self):
        self.fake_client.alarms.side_effect = ValueError("Invalid before: 'x'")

        response = self.client.get(f"/readings/meshes/{self.mesh_id}/alarms", {"before": "x"}, **self.auth_headers())

        self.assertEqual(response.status_code, 400)

    def test_a_caller_who_cannot_see_the_mesh_gets_a_404(self):
        other = Owner.objects.create_user(email="alarms-other@example.com", name="Other", api_key_hash=hash_api_key("other-key"))
        other_mesh = Mesh.objects.create(owner=other, channel_id=self.OTHER_CHANNEL, psk_b64="AQ==")

        self.assertEqual(self.client.get(f"/readings/meshes/{other_mesh.id}/alarms", **self.auth_headers()).status_code, 404)
        self.assertEqual(self.client.get(f"/readings/meshes/{self.mesh_id}/alarms").status_code, 404)
        self.assertEqual(self.client.get(self.uuid_url("alarms")).status_code, 404)
        self.fake_client.alarms.assert_not_called()

    def test_a_public_meshs_alarms_are_readable_without_credentials(self):
        self.mesh.is_public = True
        self.mesh.save(update_fields=["is_public"])

        self.assertEqual(self.client.get(f"/readings/meshes/{self.mesh_id}/alarms").status_code, 200)
        self.assertEqual(self.client.get(self.uuid_url("alarms")).status_code, 200)

    def test_bad_parameters_are_refused(self):
        url = f"/readings/meshes/{self.mesh_id}/alarms"
        self.assertEqual(self.client.get(url, {"repeats": "maybe"}, **self.auth_headers()).status_code, 400)
        self.assertEqual(self.client.get(url, {"limit": 0}, **self.auth_headers()).status_code, 400)
        self.assertEqual(self.client.get(url, {"limit": 501}, **self.auth_headers()).status_code, 400)
        self.fake_client.alarms.side_effect = ValueError("Invalid channel")
        self.assertEqual(self.client.get(url, {"channel": "bad channel"}, **self.auth_headers()).status_code, 400)
