from registry.models import Mesh
from registry.serializers import MeshSerializer

from .helpers import MESH_TERMS, RegistryTestCase


class MeshTests(RegistryTestCase):
    """Who sees which mesh is tested in test_mesh_visibility."""

    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()

    def put(self, mesh, body):
        return self.client.put(f"/meshes/{mesh['id']}", body, format="json", **self.auth_headers(self.owner))

    def test_a_mesh_is_created_for_the_caller_and_publishes_nothing_until_it_has_a_gateway(self):
        other = self.create_owner(name="B", email="b@example.com")

        # owner_id is read-only, and "" is a valid PSK for a plaintext channel.
        resp = self.client.post(
            "/meshes", {**MESH_TERMS, "channel_id": "Plaintext", "psk_b64": "", "label": "initial", "owner_id": other["id"]},
            format="json", **self.auth_headers(self.owner),
        )

        body = resp.json()
        self.assertEqual((resp.status_code, body["owner_id"], body["channel_id"]), (201, self.owner["id"], "Plaintext"))
        self.fake_publisher.publish_gateway_upsert.assert_not_called()
        self.assertEqual(self.put(body, {"label": "updated"}).json()["label"], "updated")
        self.assertEqual(self.client.delete(f"/meshes/{body['id']}", **self.auth_headers(self.owner)).status_code, 204)
        self.assertEqual(self.client.get("/meshes", **self.auth_headers(self.owner)).json(), [])
        missing = self.client.get("/meshes/00000000-0000-0000-0000-000000000000", **self.auth_headers(self.owner))
        self.assertEqual(missing.status_code, 404)

    def test_changing_what_the_decoder_needs_republishes_every_gateway(self):
        mesh = self.create_mesh(self.owner, psk_b64="AAAA")
        self.create_gateway(self.owner, mesh, device_id=1)
        self.create_gateway(self.owner, mesh, device_id=2)
        cases = [
            ("the key", {"psk_b64": "BBBB"}, 2, lambda m: m.psk_b64 == "BBBB"),
            ("the protocol", {"protocol": "2.8"}, 2, lambda m: m.protocol == "2.8"),
            ("only the label", {"label": "renamed"}, 0, None),
        ]
        for label, body, published, check in cases:
            with self.subTest(label):
                self.fake_publisher.publish_gateway_upsert.reset_mock()
                resp = self.put(mesh, body)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual({k: resp.json()[k] for k in body}, body)
                calls = self.fake_publisher.publish_gateway_upsert.call_args_list
                self.assertEqual(len(calls), published)
                self.assertTrue(all(check(c.args[1]) for c in calls))

    def test_deleting_a_mesh_removes_its_devices_and_clears_the_decoder(self):
        mesh = self.create_mesh(self.owner)
        self.create_gateway(self.owner, mesh, device_id=1)
        rejected_gateway = self.create_gateway(self.owner, mesh, device_id=2)
        rejected_node = self.create_node(self.owner, mesh, device_id=3)
        for device in (rejected_gateway, rejected_node):
            self.client.put(f"/devices/{device['uuid']}", {"is_allowed": False}, format="json", **self.auth_headers(self.owner))
        self.fake_publisher.reset_mock()

        self.assertEqual(self.client.delete(f"/meshes/{mesh['id']}", **self.auth_headers(self.owner)).status_code, 204)

        # Only the allowed gateway has a key to remove, and the rejected node a rejection to lift.
        self.assertEqual(self.fake_publisher.publish_gateway_delete.call_count, 1)
        self.assertEqual(self.fake_publisher.publish_node_unreject.call_count, 1)
        self.assertEqual(self.client.get("/devices", **self.auth_headers(self.owner)).json(), [])

    def test_a_mesh_whose_gateway_key_cannot_be_removed_is_kept(self):
        mesh = self.create_mesh(self.owner)
        self.create_gateway(self.owner, mesh, device_id=1)
        self.fake_publisher.publish_gateway_delete.side_effect = RuntimeError("kafka down")

        resp = self.client.delete(f"/meshes/{mesh['id']}", **self.auth_headers(self.owner))

        self.fake_publisher.publish_gateway_delete.side_effect = None
        self.assertEqual(resp.status_code, 502)
        self.assertTrue(Mesh.objects.filter(pk=mesh["id"], devices__device_id=1).exists())

    def test_a_new_mesh_runs_the_default_protocol_which_viewers_see_too(self):
        mesh = self.create_mesh(self.owner)
        self.assertEqual((mesh["protocol"], mesh["protocol_status"], mesh["protocol_sunset"]), ("2.8", "current", None))

        other = self.create_owner(name="Other", email="other@example.com")
        data = MeshSerializer(Mesh.objects.get(pk=mesh["id"]), context={"viewer_id": other["id"]}).data
        self.assertEqual((data["protocol"], data["protocol_status"]), ("2.8", "current"))
        resp = self.client.post(
            "/meshes", {**MESH_TERMS, "channel_id": "LongFast", "psk_b64": "AQ==", "protocol": "1.0"},
            format="json", **self.auth_headers(self.owner),
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("protocol", resp.json())
