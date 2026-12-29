"""Alarm rules: who may change them, what is accepted, and what reaches the stream checks."""
import uuid

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from registry.kafka_publisher import lock_node
from registry.models import (
    AlarmRule,
    Device,
    DeviceTelemetryVariant,
    Measurement,
    MeasurementType,
    Mesh,
    TelemetryVariant,
)

from .helpers import RegistryTestCase

CHANNEL = "environment_metrics.temperature"


class AlarmRuleTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner)
        self.variant = TelemetryVariant.objects.create(payload_kind="telemetry:environment_metrics")
        self.measurement_type = MeasurementType.objects.create(
            payload_kind="telemetry:environment_metrics", field_name="temperature"
        )
        self.device = self.create_device(7)
        self.url = f"/devices/{self.device.pk}/alarm-rules"

    def create_device(self, node_id, **fields):
        device = Device.objects.create(device_id=node_id, mesh_id=self.mesh["id"], **fields)
        link = DeviceTelemetryVariant.objects.create(device=device, telemetry_variant=self.variant)
        Measurement.objects.create(device_telemetry_variant=link, measurement_type=self.measurement_type)
        return device

    def rule_on(self, device, **fields):
        measurement = Measurement.objects.get(device_telemetry_variant__device=device)
        return AlarmRule.objects.create(device=device, measurement=measurement, **{"detector": "range", "valid_max": 30, **fields})

    def send(self, method, url, body=None, owner=None):
        return getattr(self.client, method)(url, body, format="json", **self.auth_headers(owner or self.owner))

    def create(self, **body):
        return self.send("post", self.url, {"channel": CHANNEL, "detector": "range", "valid_max": 30, **body})

    def published(self):
        """(node id, channel, limits) of every record sent to the stream, clearing them."""
        calls = [call.args for call in self.fake_publisher.publish_alarm_rules.call_args_list]
        self.fake_publisher.publish_alarm_rules.reset_mock()
        return [(node_id, channel, [rule.valid_max for rule in rules]) for _, node_id, channel, rules in calls]


class LifecycleTests(AlarmRuleTestCase):
    def test_a_rule_is_created_changed_paused_and_deleted(self):
        created = self.create(name="Too warm", severity="critical")

        self.assertEqual(created.status_code, 201, created.content)
        rule = created.json()
        self.assertEqual(
            {k: rule[k] for k in ("device_uuid", "channel", "name", "severity", "is_enabled", "valid_min", "valid_max")},
            {"device_uuid": str(self.device.pk), "channel": CHANNEL, "name": "Too warm", "severity": "critical",
             "is_enabled": True, "valid_min": None, "valid_max": 30.0},
        )
        self.assertEqual(rule["measurement_type"]["field_name"], "temperature")
        self.assertEqual(self.published(), [(7, CHANNEL, [30.0])])

        url = f"{self.url}/{rule['id']}"
        changed = self.send("put", url, {"valid_max": 35, "detector": "flat_value", "channel": "other"}).json()
        self.assertEqual((changed["valid_max"], changed["name"], changed["detector"]), (35.0, "Too warm", "range"))
        self.assertEqual(self.published(), [(7, CHANNEL, [35.0])])

        self.assertFalse(self.send("put", url, {"is_enabled": False}).json()["is_enabled"])
        self.assertEqual(self.published(), [(7, CHANNEL, [])])

        self.assertEqual(self.send("delete", url).status_code, 204)
        self.assertEqual(self.send("get", self.url).json(), [])

    def test_null_clears_one_limit_but_not_the_last(self):
        rule = self.rule_on(self.device, valid_min=5, valid_max=30)
        url = f"{self.url}/{rule.pk}"

        self.assertIsNone(self.send("put", url, {"valid_min": None}).json()["valid_min"])
        self.assertIn("non_field_errors", self.send("put", url, {"valid_max": None}).json())

    def test_limits_copied_in_the_wrong_order_can_still_be_paused_but_not_edited(self):
        url = f"{self.url}/{self.rule_on(self.device, valid_min=40, valid_max=30).pk}"

        self.assertEqual(self.send("put", url, {"is_enabled": False, "name": "Old"}).status_code, 200)
        self.assertIn("valid_max", self.send("put", url, {"valid_min": 35}).json())

    def test_rules_outside_the_stream_are_not_published(self):
        for body in (
            {"detector": "absence", "channel": None, "valid_max": None, "duration_seconds": 3600},
            {"detector": "completeness", "valid_max": None},
        ):
            with self.subTest(body["detector"]):
                self.assertEqual(self.create(**body).status_code, 201)
        self.assertEqual(self.published(), [])


class ValidationTests(AlarmRuleTestCase):
    def test_what_is_refused_and_where_it_is_reported(self):
        flat = {"detector": "flat_value", "valid_max": None}
        absence = {"detector": "absence", "channel": None, "valid_max": None}
        cases = [
            ({"detector": "typo"}, "detector"),
            ({"channel": None}, "channel"),
            ({"channel": "environment_metrics.unseen"}, "channel"),
            ({**absence, "channel": CHANNEL, "duration_seconds": 3600}, "channel"),
            ({"valid_max": None}, "non_field_errors"),
            ({"valid_min": 30}, "valid_max"),
            ({"valid_min": 31}, "valid_max"),
            ({"valid_max": "NaN"}, "valid_max"),
            ({"valid_min": "-Infinity"}, "valid_min"),
            ({"duration_seconds": 3600}, "duration_seconds"),
            ({**flat, "valid_max": 3, "duration_seconds": 3600}, "valid_max"),
            (flat, "duration_seconds"),
            ({**flat, "duration_seconds": 59}, "duration_seconds"),
            ({**absence, "duration_seconds": 30 * 86400 + 1}, "duration_seconds"),
            ({"severity": "info"}, "severity"),
            ({"name": "x" * 81}, "name"),
            ({"name": "two\nlines"}, "name"),
            ({"name": "two\u2028lines"}, "name"),
        ]
        for body, field in cases:
            with self.subTest(body=body):
                resp = self.create(**body)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(list(resp.json()), [field])
        self.assertFalse(AlarmRule.objects.exists())
        self.assertEqual(self.published(), [])

    def test_a_channel_takes_ten_rules_paused_ones_included(self):
        for n in range(10):
            self.rule_on(self.device, is_enabled=n > 0)

        self.assertIn("non_field_errors", self.create().json())
        # The device as a whole has its own ten.
        absence = {"detector": "absence", "channel": None, "valid_max": None, "duration_seconds": 3600}
        self.assertEqual([self.create(**absence).status_code for _ in range(11)], [201] * 10 + [400])

    def test_completeness_has_one_rule_per_channel(self):
        body = {"detector": "completeness", "valid_max": None}

        self.assertEqual(self.create(**body).status_code, 201)
        self.assertIn("non_field_errors", self.create(**body).json())


class PermissionTests(AlarmRuleTestCase):
    def test_only_the_meshs_owner_changes_rules_and_viewers_read_them(self):
        rule = self.rule_on(self.device)
        viewer = self.create_owner(name="Viewer", email="viewer@example.com")
        self.assertEqual(self.send("get", self.url, owner=viewer).status_code, 404)
        Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=True)

        self.assertEqual(len(self.send("get", self.url, owner=viewer).json()), 1)
        for method, url in (("post", self.url), ("put", f"{self.url}/{rule.pk}"), ("delete", f"{self.url}/{rule.pk}")):
            with self.subTest(method):
                body = {"channel": CHANNEL, "detector": "range", "valid_max": 1}
                self.assertEqual(self.send(method, url, body, owner=viewer).status_code, 403)
        rule.refresh_from_db()
        self.assertEqual(rule.valid_max, 30)

    def test_a_rule_is_only_found_through_its_own_device(self):
        elsewhere = self.rule_on(self.create_device(8))

        for method in ("put", "delete"):
            for rule_id in (elsewhere.pk, uuid.uuid4()):
                with self.subTest(method=method, rule_id=rule_id):
                    self.assertEqual(self.send(method, f"{self.url}/{rule_id}", {}).status_code, 404)

    def test_rejected_devices_are_shown_only_to_the_owner(self):
        self.rule_on(self.device)
        rejected = self.create_device(9, is_allowed=False)
        self.rule_on(rejected)
        viewer = self.create_owner(name="Viewer", email="viewer@example.com")
        Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=True)
        url = f"/meshes/{self.mesh['id']}/alarm-rules"

        self.assertEqual([r["device_uuid"] for r in self.send("get", url, owner=viewer).json()], [str(self.device.pk)])
        self.assertEqual(self.send("get", f"/devices/{rejected.pk}/alarm-rules", owner=viewer).status_code, 404)
        self.assertEqual(len(self.send("get", url).json()), 2)
        self.assertEqual(len(self.send("get", f"/devices/{rejected.pk}/alarm-rules").json()), 1)

    def test_more_devices_cost_no_more_queries(self):
        url = f"/meshes/{self.mesh['id']}/alarm-rules"
        self.rule_on(self.device)
        with CaptureQueriesContext(connection) as one:
            self.send("get", url)
        for node_id in (8, 9):
            self.rule_on(self.create_device(node_id))
        with CaptureQueriesContext(connection) as three:
            self.assertEqual(len(self.send("get", url).json()), 3)
        self.assertEqual(len(three), len(one))


class PublishTests(AlarmRuleTestCase):
    """The stream only learns about a change through the compacted topic."""

    def test_a_failed_publish_undoes_the_change(self):
        rule = self.rule_on(self.device)
        self.fake_publisher.publish_alarm_rules.side_effect = RuntimeError("kafka down")

        for method, url in (("post", self.url), ("put", f"{self.url}/{rule.pk}"), ("delete", f"{self.url}/{rule.pk}")):
            with self.subTest(method):
                resp = self.send(method, url, {"channel": CHANNEL, "detector": "range", "valid_max": 99})
                self.assertEqual(resp.status_code, 502)
        self.assertEqual(list(AlarmRule.objects.values_list("valid_max", flat=True)), [30])

    def test_critical_rules_are_published_first(self):
        self.rule_on(self.device, valid_max=30)
        self.rule_on(self.device, valid_max=40, severity="critical")

        self.create(valid_max=35)

        self.assertEqual(self.published(), [(7, CHANNEL, [40, 30, 35])])

    def test_rejecting_or_deleting_a_device_withdraws_its_rules(self):
        self.rule_on(self.device)
        url = f"/devices/{self.device.pk}"

        for method, body, limits in (("put", {"is_allowed": False}, []), ("put", {"is_allowed": True}, [30]), ("delete", None, [])):
            with self.subTest(method=method, body=body):
                self.assertLess(self.send(method, url, body).status_code, 300)
                self.assertEqual(self.published(), [(7, CHANNEL, limits)])

    def test_a_device_is_not_allowed_without_its_rules(self):
        self.rule_on(self.device)
        Device.objects.filter(pk=self.device.pk).update(is_allowed=False)
        # The first publication fails, and the one that restores the previous rules does not.
        self.fake_publisher.publish_alarm_rules.side_effect = [RuntimeError("kafka down"), None]

        resp = self.send("put", f"/devices/{self.device.pk}", {"is_allowed": True})

        self.assertEqual(resp.status_code, 502)
        self.device.refresh_from_db()
        self.assertFalse(self.device.is_allowed)
        self.fake_publisher.publish_node_unreject.assert_not_called()
        self.assertEqual(self.published(), [(7, CHANNEL, [30]), (7, CHANNEL, [])])

    def test_every_change_locks_the_node_until_its_rules_are_published(self):
        """Or of two changes at once, the older state could be published last."""
        rule = self.rule_on(self.device)
        depths = []
        self.fake_publisher.publish_alarm_rules.side_effect = lambda *_: depths.append(len(connection.savepoint_ids))
        url = f"/devices/{self.device.pk}"

        for method, path, body in (
            ("put", f"{url}/alarm-rules/{rule.pk}", {"valid_max": 31}),
            ("put", url, {"is_allowed": False}),
            ("delete", url, None),
        ):
            with self.subTest(method=method, path=path), CaptureQueriesContext(connection) as queries:
                self.assertLess(self.send(method, path, body).status_code, 300)
                [lock] = [q["sql"] for q in queries if "FOR NO KEY UPDATE" in q["sql"]]
                self.assertIn('"device_id" = 7', lock)
                # Inside the view's transaction, one deeper than the test's own.
                self.assertGreater(depths.pop(), len(connection.savepoint_ids))

    def test_an_edit_keeps_what_another_one_saved_just_before_it(self):
        def lock_after_another_edit(*node):
            Device.objects.filter(pk=self.device.pk).update(is_allowed=False)
            return lock_node(*node)

        with patch("registry.views.lock_node", side_effect=lock_after_another_edit):
            resp = self.send("put", f"/devices/{self.device.pk}", {"label": "renamed"})

        self.assertEqual((resp.json()["label"], resp.json()["is_allowed"]), ("renamed", False))
        self.device.refresh_from_db()
        self.assertFalse(self.device.is_allowed)

    def test_an_unrelated_edit_publishes_no_rules(self):
        self.rule_on(self.device)

        self.send("put", f"/devices/{self.device.pk}", {"label": "renamed"})

        self.assertEqual(self.published(), [])

    def test_a_rejected_registration_never_replaces_the_allowed_ones_rules(self):
        """Both share the node number, and so the Kafka key."""
        rejected = self.create_device(7, is_allowed=False)
        self.rule_on(self.device, valid_max=30)
        self.rule_on(rejected, valid_max=99)

        self.send("post", f"/devices/{rejected.pk}/alarm-rules", {"channel": CHANNEL, "detector": "range", "valid_max": 98})
        self.assertEqual(self.published(), [(7, CHANNEL, [30])])
        self.send("delete", f"/devices/{rejected.pk}")
        self.assertEqual(self.published(), [(7, CHANNEL, [30])])


class DetectorListTests(AlarmRuleTestCase):
    """GET /detectors is what a UI builds its options from."""

    def test_it_lists_every_detector_with_its_scope_and_what_else_it_needs(self):
        listed = {d["name"]: (d["scope"], d["requires"]) for d in self.send("get", "/detectors").json()}

        self.assertEqual(
            listed,
            {
                "range": ("measurement", []),
                "flat_value": ("measurement", []),
                "completeness": ("measurement", ["reading_interval_seconds"]),
                "absence": ("device", []),
            },
        )
