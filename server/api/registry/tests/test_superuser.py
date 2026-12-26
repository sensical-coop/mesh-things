from .helpers import RegistryTestCase


class SuperuserBypassTests(RegistryTestCase):
    """What a superuser reads elsewhere is tested with each feature; this covers acting on someone else's mesh."""

    def test_a_superuser_works_on_any_mesh_and_device_and_sees_their_keys(self):
        owner = self.create_owner(name="Owner", email="owner@example.com")
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        mesh = self.create_mesh(owner, psk_b64="SECRET")
        gateway = self.create_gateway(owner, mesh, device_id=1)
        node = self.create_node(owner, mesh, device_id=2, admin_keys_b64=["SECRET"])
        headers = self.auth_headers(admin)

        self.assertEqual(self.client.get(f"/meshes/{mesh['id']}", **headers).json()["psk_b64"], "SECRET")
        self.assertEqual(self.client.get(f"/devices/{node['uuid']}", **headers).json()["admin_keys_b64"], ["SECRET"])
        for url in (f"/meshes/{mesh['id']}", f"/devices/{gateway['uuid']}"):
            with self.subTest(url):
                self.assertEqual(self.client.put(url, {"label": "renamed"}, format="json", **headers).status_code, 200)
        created = self.client.post(
            "/devices", {"node_id": 99, "mesh_id": mesh["id"], "is_gateway": True}, format="json", **headers
        )
        self.assertEqual(created.json()["mesh_id"], mesh["id"])
        self.assertEqual(len(self.client.get("/devices", **headers).json()), 3)
        # The list includes other owners' private meshes, not only public or owned ones.
        self.assertIn(mesh["id"], {m["id"] for m in self.client.get("/meshes", **headers).json()})
        self.assertEqual(self.client.delete(f"/devices/{node['uuid']}", **headers).status_code, 204)
