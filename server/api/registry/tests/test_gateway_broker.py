"""The broker and logins owners set their gateways up with: the shared one, and each mesh's own."""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from registry import emqx_client
from registry.models import ApiKey, Mesh, Owner, Source

from .helpers import RegistryTestCase

BROKER = {
    "GATEWAY_BROKER_HOST": "mqtt.example.org",
    "GATEWAY_BROKER_PORT": 8883,
    "GATEWAY_BROKER_TLS": True,
    "GATEWAY_BROKER_USERNAME": "gateways",
    "GATEWAY_BROKER_PASSWORD": "shared-secret",
}


@override_settings(**BROKER)
class GatewayBrokerTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()

    def test_a_verified_owner_gets_the_broker_and_login(self):
        resp = self.client.get("/owners/me/gateway-broker", **self.auth_headers(self.owner))

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            resp.json(),
            {"host": "mqtt.example.org", "port": 8883, "tls": True, "username": "gateways", "password": "shared-secret"},
        )

    def test_an_unverified_owner_is_refused(self):
        Owner.objects.filter(pk=self.owner["id"]).update(is_active=False)

        resp = self.client.get("/owners/me/gateway-broker", **self.auth_headers(self.owner))

        self.assertEqual(resp.status_code, 403)

    def test_an_anonymous_caller_is_refused(self):
        resp = self.client.get("/owners/me/gateway-broker")

        self.assertIn(resp.status_code, (401, 403))
        self.assertNotIn("shared-secret", resp.content.decode())

    @override_settings(GATEWAY_BROKER_USERNAME="")
    def test_an_instance_without_a_gateway_login_answers_not_found(self):
        resp = self.client.get("/owners/me/gateway-broker", **self.auth_headers(self.owner))

        self.assertEqual(resp.status_code, 404)

    @override_settings(GATEWAY_BROKER_HOST="")
    def test_an_instance_without_a_bridge_broker_answers_not_found(self):
        resp = self.client.get("/owners/me/gateway-broker", **self.auth_headers(self.owner))

        self.assertEqual(resp.status_code, 404)


@override_settings(**BROKER)
class MeshLoginTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner)
        self.url = f"/meshes/{self.mesh['id']}/gateway-broker"

    def get(self, who=None):
        return self.client.get(self.url, **self.auth_headers(who or self.owner))

    def post(self, who=None):
        return self.client.post(self.url, **self.auth_headers(who or self.owner))

    def stored_password(self):
        return Mesh.objects.get(pk=self.mesh["id"]).broker_password

    def test_a_login_is_created_and_can_be_read_again(self):
        self.assertEqual(self.get().status_code, 404)

        created = self.post()

        self.assertEqual(created.status_code, 201, created.content)
        login = created.json()
        self.assertEqual(login["host"], "mqtt.example.org")
        self.assertEqual(login["username"], f"mt-sources-mesh-{self.mesh['id']}")
        # Longer ones do not fit in the firmware's MQTT settings.
        self.assertLessEqual(len(login["username"]), 63)
        self.assertLessEqual(len(login["password"]), 31)
        self.fake_emqx.apply_mesh_login.assert_called_once_with(self.mesh["id"], login["password"])
        self.fake_emqx.kick_mesh_gateways.assert_not_called()
        self.assertEqual(self.get().json(), login)

    def test_replacing_it_changes_the_password_and_disconnects_the_gateways(self):
        old = self.post().json()

        new = self.post().json()

        self.assertEqual(new["username"], old["username"])
        self.assertNotEqual(new["password"], old["password"])
        self.fake_emqx.kick_mesh_gateways.assert_called_once_with(self.mesh["id"])

    def test_the_current_password_is_kept_when_the_broker_cannot_be_told(self):
        password = self.post().json()["password"]
        for failing in ("apply_mesh_login", "authorization_problem"):
            with self.subTest(failing=failing), patch.object(self.fake_emqx, failing, side_effect=RuntimeError("down")):
                self.assertEqual(self.post().status_code, 502)
                self.assertEqual(self.stored_password(), password)

    def test_only_the_meshs_owner_and_superusers_see_it(self):
        password = self.post().json()["password"]
        other = self.create_owner(name="Other", email="other@example.com")
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)

        for is_public, refused in ((False, 404), (True, 403)):
            Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=is_public)
            with self.subTest(is_public=is_public):
                self.assertEqual(self.get(other).status_code, refused)
                self.assertEqual(self.post(other).status_code, refused)
        self.assertEqual(self.get(admin).json()["password"], password)
        mesh = self.client.get(f"/meshes/{self.mesh['id']}", **self.auth_headers(self.owner))
        self.assertNotIn(password, mesh.content.decode())

    def test_an_expiring_key_cannot_create_one(self):
        ApiKey.objects.filter(owner_id=self.owner["id"]).update(expires_at=timezone.now() + timedelta(days=1))

        self.assertEqual(self.post().status_code, 403)
        self.fake_emqx.apply_mesh_login.assert_not_called()

    def test_a_mesh_on_a_source_has_none(self):
        self.post()
        source = Source.objects.create(label="remote", server="mqtt.example.net", topic="msh/#")
        Mesh.objects.filter(pk=self.mesh["id"]).update(source=source)

        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.post().status_code, 409)

    def test_an_instance_without_a_broker_answers_not_found(self):
        with self.subTest("no bridge broker"), override_settings(GATEWAY_BROKER_HOST=""):
            self.assertEqual(self.post().status_code, 404)
        with self.subTest("no EMQX"), patch.object(emqx_client, "emqx_configured", return_value=False):
            self.assertEqual(self.post().status_code, 404)

    def test_deleting_the_mesh_or_its_owner_revokes_it_first(self):
        self.post()
        for url in (f"/meshes/{self.mesh['id']}", "/owners/me"):
            with self.subTest(url=url):
                self.fake_emqx.delete_mesh_login.reset_mock(side_effect=True)
                self.fake_emqx.delete_mesh_login.side_effect = RuntimeError("down")
                body = {"password": self.DEFAULT_PASSWORD}

                resp = self.client.delete(url, body, format="json", **self.auth_headers(self.owner))

                self.assertEqual(resp.status_code, 502, resp.content)
                self.fake_emqx.delete_mesh_login.assert_called_once_with(self.mesh["id"])
                self.assertTrue(Mesh.objects.filter(pk=self.mesh["id"]).exists())

    def test_syncing_restores_logins_with_their_password_and_removes_orphans(self):
        password = self.post().json()["password"]
        self.create_mesh(self.owner, channel_id="no-login")
        self.fake_emqx.reset_mock()
        self.fake_emqx.managed_mesh_ids.return_value = (set(), {"orphan"})
        out = StringIO()

        with self.assertRaises(CommandError):
            call_command("sync_mesh_logins", "--check", stdout=out)
        self.assertIn(f"missing in EMQX: {self.mesh['id']}", out.getvalue())
        self.fake_emqx.apply_mesh_login.assert_not_called()

        call_command("sync_mesh_logins", stdout=StringIO())

        self.fake_emqx.apply_mesh_login.assert_called_once_with(self.mesh["id"], password)
        self.fake_emqx.delete_mesh_login.assert_called_once_with("orphan")
