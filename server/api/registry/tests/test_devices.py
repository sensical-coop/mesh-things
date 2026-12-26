import uuid

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from registry.management.commands.consume_device_sightings import Command as SightingsCommand
from registry.models import Device, DeviceTelemetryVariant, Mesh, TelemetryVariant
from registry.serializers import DeviceReadSerializer

from .helpers import RegistryTestCase

ZERO = "00000000-0000-0000-0000-000000000000"


def _sighting(mesh: dict, device_id: int, **telemetry) -> None:
    SightingsCommand._upsert({"mesh_id": mesh["id"], "device_id": device_id, "op": "upsert", **telemetry})


class DeviceTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner)

    def put(self, device, body, owner=None):
        return self.client.put(f"/devices/{device['uuid']}", body, format="json", **self.auth_headers(owner or self.owner))

    def post(self, body, owner=None):
        return self.client.post("/devices", body, format="json", **self.auth_headers(owner or self.owner))

    def device(self, created) -> Device:
        return Device.objects.get(pk=uuid.UUID(created["uuid"]))


class DeviceLifecycleTests(DeviceTestCase):
    def test_a_gateway_is_published_on_create_and_delete_but_not_on_a_label_change(self):
        resp = self.post({"node_id": 123, "mesh_id": self.mesh["id"], "is_gateway": True, "label": "initial"})

        body = resp.json()
        self.assertEqual((resp.status_code, body["node_id"], body["is_gateway"], body["is_allowed"]), (201, 123, True, True))
        self.assertEqual(self.fake_publisher.publish_gateway_upsert.call_count, 1)
        self.assertEqual(self.put(body, {"label": "updated"}).json()["label"], "updated")
        # The decoder's state has no label.
        self.assertEqual(self.fake_publisher.publish_gateway_upsert.call_count, 1)
        self.assertEqual(self.client.delete(f"/devices/{body['uuid']}", **self.auth_headers(self.owner)).status_code, 204)
        self.assertEqual(self.fake_publisher.publish_gateway_delete.call_count, 1)
        self.assertEqual(self.client.get("/devices", **self.auth_headers(self.owner)).json(), [])

    def test_a_node_keeps_its_admin_keys_and_never_reaches_kafka_on_create(self):
        node = self.create_node(self.owner, self.mesh, device_id=111, admin_keys_b64=["AAAA", "BBBB"])

        self.assertEqual(node["admin_keys_b64"], ["AAAA", "BBBB"])
        self.fake_publisher.publish_gateway_upsert.assert_not_called()
        self.assertEqual(self.put(node, {"admin_keys_b64": ["CCCC"]}).json()["admin_keys_b64"], ["CCCC"])
        self.assertEqual(list(self.device(node).admin_keys_b64), ["CCCC"])
        listed = self.client.get("/devices?is_gateway=false", **self.auth_headers(self.owner)).json()
        self.assertEqual(listed[0]["admin_keys_b64"], ["CCCC"])

    def test_admin_keys_are_hidden_from_anyone_but_the_owner(self):
        # No route shows a plain owner someone else's device, so the serializer's own rule is checked.
        other = self.create_owner(name="Other", email="other@example.com")
        node = self.create_node(self.owner, self.mesh, device_id=42, admin_keys_b64=["SECRET"])
        device = Device.objects.select_related("mesh").get(pk=uuid.UUID(node["uuid"]))

        self.assertNotIn("admin_keys_b64", DeviceReadSerializer(device, context={"viewer_id": other["id"]}).data)

    def test_invalid_registrations_are_refused_and_publish_nothing(self):
        other = self.create_owner(name="Other", email="other@example.com")
        self.create_gateway(self.owner, self.mesh, device_id=1)
        self.create_node(self.owner, self.mesh, device_id=2)
        self.fake_publisher.reset_mock()
        mesh = self.mesh["id"]
        cases = [
            ("unknown mesh", {"node_id": 9, "mesh_id": ZERO, "is_gateway": True}, self.owner, 404),
            ("someone else's mesh", {"node_id": 9, "mesh_id": mesh, "is_gateway": True}, other, 403),
            ("no role", {"node_id": 9, "mesh_id": mesh}, self.owner, 400),
            ("four admin keys", {"node_id": 9, "mesh_id": mesh, "is_gateway": False, "admin_keys_b64": list("ABCD")}, self.owner, 400),
            ("latitude without longitude", {"node_id": 9, "mesh_id": mesh, "is_gateway": False, "latitude": 1.0}, self.owner, 400),
            ("taken gateway number", {"node_id": 1, "mesh_id": mesh, "is_gateway": True}, self.owner, 409),
            ("taken node number", {"node_id": 2, "mesh_id": mesh, "is_gateway": False}, self.owner, 409),
        ]
        for label, body, owner, status in cases:
            # A conflict surfaces as a database error; the savepoint keeps the next case usable.
            with self.subTest(label), transaction.atomic():
                self.assertEqual(self.post(body, owner).status_code, status)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()
        node = self.create_node(self.owner, self.mesh, device_id=3)
        self.assertEqual(self.put(node, {"latitude": 1.0}).status_code, 400)

    def test_another_owner_can_neither_see_nor_change_a_device(self):
        other = self.create_owner(name="Other", email="other@example.com")
        other_mesh = self.create_mesh(other, channel_id="B")
        self.create_gateway(other, other_mesh, device_id=2)
        gateway = self.create_gateway(self.owner, self.mesh, device_id=1)

        self.assertEqual(self.client.get(f"/devices/{gateway['uuid']}", **self.auth_headers(other)).status_code, 404)
        self.assertEqual(self.put(gateway, {"label": "hijacked"}, owner=other).status_code, 403)
        self.assertEqual(self.client.delete(f"/devices/{gateway['uuid']}", **self.auth_headers(other)).status_code, 403)
        self.assertEqual(self.client.get(f"/meshes/{self.mesh['id']}/devices", **self.auth_headers(other)).status_code, 404)
        for query in ("", "?is_gateway=true"):
            listed = self.client.get(f"/devices{query}", **self.auth_headers(self.owner)).json()
            self.assertEqual([d["node_id"] for d in listed], [1])
        self.assertEqual(self.client.get(f"/devices/{ZERO}", **self.auth_headers(self.owner)).status_code, 404)

    def test_the_list_filters_by_mesh_and_by_allowed(self):
        mesh_b = self.create_mesh(self.owner, channel_id="B")
        allowed = self.create_gateway(self.owner, self.mesh, device_id=1)
        rejected = self.create_gateway(self.owner, self.mesh, device_id=2)
        elsewhere = self.create_gateway(self.owner, mesh_b, device_id=3)
        self.put(rejected, {"is_allowed": False})

        ids = {name: d["uuid"] for name, d in (("allowed", allowed), ("rejected", rejected), ("elsewhere", elsewhere))}
        cases = [
            ({}, {"allowed", "rejected", "elsewhere"}),
            ({"mesh_id": mesh_b["id"]}, {"elsewhere"}),
            ({"is_allowed": "true"}, {"allowed", "elsewhere"}),
            ({"is_allowed": "false"}, {"rejected"}),
        ]
        for params, expected in cases:
            with self.subTest(params):
                listed = self.client.get("/devices", params, **self.auth_headers(self.owner)).json()
                self.assertEqual({d["uuid"] for d in listed}, {ids[name] for name in expected})


class DeviceAllowTests(DeviceTestCase):
    """A gateway's key and a node's rejection live in the decoder, so each change is published."""

    def test_allowing_and_rejecting_publishes_what_the_decoder_needs(self):
        gateway = self.create_gateway(self.owner, self.mesh, device_id=1)
        node = self.create_node(self.owner, self.mesh, device_id=2)
        cases = [
            ("reject a gateway", gateway, False, "publish_gateway_delete"),
            ("allow a gateway again", gateway, True, "publish_gateway_upsert"),
            ("reject a node", node, False, "publish_node_reject"),
            ("allow a node again", node, True, "publish_node_unreject"),
        ]
        for label, device, allowed, published in cases:
            with self.subTest(label):
                self.fake_publisher.reset_mock()
                resp = self.put(device, {"is_allowed": allowed})
                self.assertEqual(resp.json()["is_allowed"], allowed)
                calls = {name: getattr(self.fake_publisher, name).call_count for name in (
                    "publish_gateway_upsert", "publish_gateway_delete", "publish_node_reject", "publish_node_unreject")}
                self.assertEqual({name for name, n in calls.items() if n}, {published})
        # A rejected device is kept, so its history stays readable.
        self.assertEqual(len(self.client.get("/devices", **self.auth_headers(self.owner)).json()), 2)

    def test_deleting_a_node_lifts_its_rejection_only_if_it_had_one(self):
        rejected = self.create_node(self.owner, self.mesh, device_id=1)
        allowed = self.create_node(self.owner, self.mesh, device_id=2)
        self.put(rejected, {"is_allowed": False})

        for node, unrejects in ((allowed, 0), (rejected, 1)):
            self.fake_publisher.reset_mock()
            self.assertEqual(self.client.delete(f"/devices/{node['uuid']}", **self.auth_headers(self.owner)).status_code, 204)
            self.assertEqual(self.fake_publisher.publish_node_unreject.call_count, unrejects)

    def test_a_failed_publish_saves_nothing_of_the_request(self):
        gateway = self.create_gateway(self.owner, self.mesh, device_id=1)
        rejected_gateway = self.create_gateway(self.owner, self.mesh, device_id=2)
        self.put(rejected_gateway, {"is_allowed": False})
        node = self.create_node(self.owner, self.mesh, device_id=3, label="before")
        cases = [
            ("reject a gateway", gateway, {"is_allowed": False}, "publish_gateway_delete", True),
            ("allow a gateway again", rejected_gateway, {"is_allowed": True}, "publish_gateway_upsert", False),
            ("reject a node, renaming it", node, {"is_allowed": False, "label": "after"}, "publish_node_reject", True),
        ]
        for label, device, body, failing, still_allowed in cases:
            with self.subTest(label):
                getattr(self.fake_publisher, failing).side_effect = RuntimeError("kafka down")
                self.assertEqual(self.put(device, body).status_code, 502)
                getattr(self.fake_publisher, failing).side_effect = None
                self.assertEqual(self.device(device).is_allowed, still_allowed)
        self.assertEqual(self.device(node).label, "before")

        self.fake_publisher.publish_gateway_upsert.side_effect = RuntimeError("kafka down")
        resp = self.post({"node_id": 9, "mesh_id": self.mesh["id"], "is_gateway": True})
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(Device.objects.filter(device_id=9).exists())


class DeviceNumberTests(DeviceTestCase):
    """Node numbers are unique per mesh; a gateway's number is unique among allowed gateways everywhere."""

    def test_which_numbers_can_be_shared(self):
        other = self.create_owner(name="Other", email="other@example.com")
        other_mesh = self.create_mesh(other, channel_id="B")
        self.create_node(self.owner, self.mesh, device_id=5)
        self.create_gateway(self.owner, self.mesh, device_id=7)
        self.fake_publisher.reset_mock()
        cases = [
            ("a node number on another mesh", {"node_id": 5, "is_gateway": False}, 201),
            ("a gateway number on another mesh", {"node_id": 7, "is_gateway": True}, 409),
            ("a gateway's number for a node elsewhere", {"node_id": 7, "is_gateway": False}, 201),
        ]
        for label, body, status in cases:
            with self.subTest(label), transaction.atomic():
                self.assertEqual(self.post({**body, "mesh_id": other_mesh["id"]}, other).status_code, status)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()

        # A sighting registers a node even when its number is allowed on another mesh.
        _sighting(other_mesh, 99)
        self.create_node(self.owner, self.mesh, device_id=99)
        self.assertEqual(Device.objects.filter(device_id=99, is_allowed=True).count(), 2)

    def test_a_rejected_gateway_frees_its_number_until_it_is_allowed_again(self):
        mesh_b = self.create_mesh(self.owner, channel_id="B")
        old = self.create_gateway(self.owner, self.mesh, device_id=1)
        self.put(old, {"is_allowed": False})

        self.assertEqual(self.post({"node_id": 1, "mesh_id": mesh_b["id"], "is_gateway": True}).status_code, 201)
        self.fake_publisher.reset_mock()
        self.assertEqual(self.put(old, {"is_allowed": True}).status_code, 409)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()


class DeviceRoleChangeTests(DeviceTestCase):
    def test_changing_role_moves_the_device_between_gateway_keys_and_node_rejections(self):
        cases = [
            ("node to gateway", False, True, {"is_gateway": True}, {"publish_gateway_upsert"}),
            ("gateway to node", True, True, {"is_gateway": False}, {"publish_gateway_delete"}),
            ("rejected gateway to rejected node", True, False, {"is_gateway": False}, {"publish_node_reject"}),
            ("rejected node to allowed gateway", False, False, {"is_gateway": True, "is_allowed": True},
             {"publish_node_unreject", "publish_gateway_upsert"}),
        ]
        for n, (label, is_gateway, allowed, body, published) in enumerate(cases):
            with self.subTest(label):
                create = self.create_gateway if is_gateway else self.create_node
                device = create(self.owner, self.mesh, device_id=10 + n)
                if not allowed:
                    self.put(device, {"is_allowed": False})
                self.fake_publisher.reset_mock()

                resp = self.put(device, body).json()

                self.assertEqual(resp["is_gateway"], body["is_gateway"])
                self.assertEqual(resp["is_allowed"], body.get("is_allowed", allowed))

                calls = {name for name in ("publish_gateway_upsert", "publish_gateway_delete", "publish_node_reject",
                                           "publish_node_unreject") if getattr(self.fake_publisher, name).called}
                self.assertEqual(calls, published)

    def test_a_gateway_number_allowed_elsewhere_conflicts(self):
        self.create_gateway(self.owner, self.create_mesh(self.owner, channel_id="B"), device_id=7)
        node = self.create_node(self.owner, self.mesh, device_id=7)
        self.fake_publisher.reset_mock()

        self.assertEqual(self.put(node, {"is_gateway": True}).status_code, 409)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()
        self.assertFalse(self.device(node).is_gateway)

    def test_a_failed_publish_restores_the_decoder_or_says_it_may_not_match(self):
        gateway = self.create_gateway(self.owner, self.mesh, device_id=7)
        self.fake_publisher.reset_mock()
        self.fake_publisher.publish_node_reject.side_effect = RuntimeError("kafka down")

        resp = self.put(gateway, {"is_gateway": False, "is_allowed": False})

        self.assertEqual(resp.status_code, 502)
        self.assertEqual((self.device(gateway).is_gateway, self.device(gateway).is_allowed), (True, True))
        # The key removed first is registered again.
        self.assertEqual(self.fake_publisher.publish_gateway_upsert.call_count, 1)
        self.assertNotIn("may no longer match", resp.json()["detail"])

        self.fake_publisher.publish_gateway_upsert.side_effect = RuntimeError("kafka still down")
        resp = self.put(gateway, {"is_gateway": False, "is_allowed": False})
        self.assertIn("may no longer match", resp.json()["detail"])
        self.assertTrue(self.device(gateway).is_gateway)


class DeviceSightingTests(DeviceTestCase):
    def test_a_sighting_registers_an_unknown_node_and_only_bumps_a_known_one(self):
        rejected = self.create_node(self.owner, self.mesh, device_id=444, admin_keys_b64=["AAAA"])
        self.put(rejected, {"is_allowed": False})
        self.create_gateway(self.owner, self.mesh, device_id=111)

        _sighting(self.mesh, 222)
        first = Device.objects.get(device_id=222)
        _sighting(self.mesh, 222)
        _sighting(self.mesh, 111)
        _sighting(self.mesh, 444)

        again = Device.objects.get(device_id=222)
        self.assertEqual((again.id, again.created_at, again.is_gateway, again.is_allowed), (first.id, first.created_at, False, True))
        self.assertGreaterEqual(again.last_seen, first.last_seen)
        # A sighting never re-allows a rejected device, nor changes its role or keys.
        known = self.device(rejected)
        self.assertEqual((known.is_gateway, known.is_allowed, list(known.admin_keys_b64)), (False, False, ["AAAA"]))
        listed = {d["node_id"]: d["is_gateway"] for d in self.client.get(
            f"/meshes/{self.mesh['id']}/devices", **self.auth_headers(self.owner)).json()}
        self.assertEqual(listed, {111: True, 222: False, 444: False})
        self.assertEqual(self.client.delete(f"/meshes/{self.mesh['id']}", **self.auth_headers(self.owner)).status_code, 204)

    def test_sightings_fill_location_and_identity_until_they_are_set_by_hand(self):
        groups = [
            ("location", "location_overridden", {"latitude": 1.0, "longitude": 2.0},
             {"latitude": 45.5, "longitude": 9.2}, {"latitude": None, "longitude": None}),
            # One field set by hand pins the whole group.
            ("identity", "nodeinfo_overridden", {"name": "Manual"},
             {"name": "Telemetry", "short_name": "TELE", "hardware_type": "TBEAM", "role": "CLIENT"},
             {"name": None, "short_name": None, "hardware_type": None, "role": None}),
        ]
        for n, (label, flag, manual, telemetry, cleared) in enumerate(groups):
            with self.subTest(label):
                _sighting(self.mesh, 10 + n, **telemetry)
                filled = Device.objects.get(device_id=10 + n)
                self.assertEqual({k: getattr(filled, k) for k in telemetry}, telemetry)
                self.assertFalse(getattr(filled, flag))

                node = self.create_node(self.owner, self.mesh, device_id=20 + n)
                self.assertTrue(self.put(node, manual).json()[flag])
                _sighting(self.mesh, 20 + n, **telemetry)
                # The whole group stays as set by hand, the fields not given included.
                pinned = {k: manual.get(k) for k in telemetry}
                self.assertEqual({k: getattr(self.device(node), k) for k in telemetry}, pinned)

                self.assertFalse(self.put(node, cleared).json()[flag])
                _sighting(self.mesh, 20 + n, **telemetry)
                self.assertEqual({k: getattr(self.device(node), k) for k in telemetry}, telemetry)

                # Set on creation, it is pinned from the start.
                resp = self.post({"node_id": 30 + n, "mesh_id": self.mesh["id"], "is_gateway": False, **manual})
                self.assertTrue(resp.json()[flag])
                _sighting(self.mesh, 30 + n, **telemetry)
                self.assertEqual({k: getattr(self.device(resp.json()), k) for k in telemetry}, pinned)


class OwnerDevicesTests(DeviceTestCase):
    """GET /owners/me/devices: every device on the caller's meshes, rejected ones included."""

    def test_an_owner_gets_their_devices_and_a_superuser_everyone_s(self):
        gateway = self.create_gateway(self.owner, self.mesh, device_id=111, label="office")
        rejected = self.create_gateway(self.owner, self.mesh, device_id=222)
        self.put(rejected, {"is_allowed": False})
        _sighting(self.mesh, 333)
        # Once rejected, a gateway's number is free for someone else: mesh_id tells the two apart.
        other = self.create_owner(name="Other", email="other@example.com")
        other_mesh = self.create_mesh(other, channel_id="B")
        self.create_gateway(other, other_mesh, device_id=222)
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)

        mine = self.client.get("/owners/me/devices", **self.auth_headers(self.owner)).json()["devices"]
        self.assertEqual({(d["mesh_id"], d["node_id"]) for d in mine}, {(self.mesh["id"], n) for n in (111, 222, 333)})
        office = next(d for d in mine if d["uuid"] == gateway["uuid"])
        self.assertEqual((office["label"], office["is_gateway"], office["admin_keys_b64"]), ("office", True, []))
        everyone = self.client.get("/owners/me/devices", **self.auth_headers(admin)).json()["devices"]
        self.assertEqual(
            {(d["mesh_id"], d["node_id"]) for d in everyone},
            {(self.mesh["id"], n) for n in (111, 222, 333)} | {(other_mesh["id"], 222)},
        )

    def test_owned_leaves_out_public_meshes_and_a_superusers_view_of_others(self):
        self.create_gateway(self.owner, self.mesh, device_id=111)
        other = self.create_owner(name="Other", email="devids-owned@example.com")
        public = self.create_mesh(other, channel_id="OtherChan")
        self.create_gateway(other, public, device_id=999)
        Mesh.objects.filter(pk=public["id"]).update(is_public=True)

        def seen(**params):
            resp = self.client.get("/owners/me/devices", params, **self.auth_headers(self.owner))
            return {d["node_id"] for d in resp.json()["devices"]}

        self.assertEqual(seen(), {111, 999})
        self.assertEqual(seen(owned="true"), {111})
        self.promote_to_superuser(self.owner)
        self.assertEqual(seen(owned="true"), {111})


class DeviceTelemetryVariantIdsTests(DeviceTestCase):
    def setUp(self):
        super().setUp()
        self.env = TelemetryVariant.objects.create(payload_kind="telemetry:environment_metrics")
        self.air = TelemetryVariant.objects.create(payload_kind="telemetry:air_quality_metrics")
        self.both = self.create_node(self.owner, self.mesh, device_id=1)
        self.env_only = self.create_node(self.owner, self.mesh, device_id=2)
        self.create_node(self.owner, self.mesh, device_id=3)
        for device, variant in ((self.both, self.env), (self.both, self.air), (self.env_only, self.env)):
            DeviceTelemetryVariant.objects.create(device_id=device["uuid"], telemetry_variant=variant)

    def test_records_carry_the_reported_variants_in_first_seen_order(self):
        env, air = str(self.env.id), str(self.air.id)
        for path in ("/devices", f"/meshes/{self.mesh['id']}/devices"):
            by_node = {d["node_id"]: d["telemetry_variant_ids"] for d in self.client.get(path, **self.auth_headers(self.owner)).json()}
            self.assertEqual(by_node, {1: [env, air], 2: [env], 3: []})
        detail = self.client.get(f"/devices/{self.env_only['uuid']}", **self.auth_headers(self.owner)).json()
        self.assertEqual(detail["telemetry_variant_ids"], [env])

    def test_the_list_fetches_variants_in_one_query_regardless_of_device_count(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.client.get("/devices", **self.auth_headers(self.owner))
            return len(captured)

        before = queries()
        for device_id in (4, 5, 6):
            node = self.create_node(self.owner, self.mesh, device_id=device_id)
            DeviceTelemetryVariant.objects.create(device_id=node["uuid"], telemetry_variant=self.env)
        self.assertEqual(queries(), before)

    def test_variant_filters_on_both_list_endpoints(self):
        env, air, unknown = str(self.env.id), str(self.air.id), str(uuid.uuid4())
        cases = [
            ({"telemetry_variant": env}, {1, 2}),
            ({"telemetry_variant": f"{air},{unknown}"}, {1}),
            ({"telemetry_variant__all": f"{env},{air}"}, {1}),
            ({"telemetry_variant__all": f"{env},{unknown}"}, set()),
            ({"telemetry_variant__none": env}, {3}),
            ({"telemetry_variant__none": f"{air},{unknown}"}, {2, 3}),
        ]
        for path in ("/devices", f"/meshes/{self.mesh['id']}/devices"):
            for params, expected in cases:
                with self.subTest(path=path, params=params):
                    resp = self.client.get(path, params, **self.auth_headers(self.owner))
                    self.assertEqual({d["node_id"] for d in resp.json()}, expected)
        for name in ("telemetry_variant", "telemetry_variant__all", "telemetry_variant__none"):
            with self.subTest(malformed=name):
                resp = self.client.get("/devices", {name: "not-a-uuid"}, **self.auth_headers(self.owner))
                self.assertEqual(resp.status_code, 400)
                self.assertIn(name, resp.json())
