"""Reading a mesh you don't own, through `is_public`.

The rule under test throughout: reads widen, writes never do, and key material never reaches a viewer.
"""
from datetime import timedelta

from django.core import mail
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from registry.emailing import console_url, frontend_url
from registry.models import Device, DeviceTelemetryVariant, Measurement, Mesh, MeasurementType, Source, TelemetryVariant, TermsAcceptance

from .helpers import RegistryTestCase

PUBLIC_FIELDS = {
    "id", "channel_id", "label", "owner_id", "is_public", "protocol", "protocol_status", "protocol_sunset",
    "device_count", "live_device_count", "created_at", "updated_at",
}


class MeshVisibilityTestCase(RegistryTestCase):
    """An owner's mesh with a keyed node and a rejected one, and an owner with no relationship to it."""

    def setUp(self):
        super().setUp()
        self.owner = self.create_owner(name="Owner", email="mesh-owner@example.com")
        self.mesh = self.create_mesh(self.owner, channel_id="shared", label="Garden mesh")
        self.node = self.create_node(self.owner, self.mesh, device_id=1, label="greenhouse", admin_keys_b64=["AAAA"])
        self.rejected = self.create_node(self.owner, self.mesh, device_id=2)
        Device.objects.filter(pk=self.rejected["uuid"]).update(is_allowed=False, archive_enabled=True)
        self.outsider = self.create_owner(name="Outsider", email="outsider@example.com")
        mail.outbox.clear()

    def set_public(self, public=True):
        Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=public)

    def get(self, path, who):
        headers = {"owner": self.auth_headers(self.owner), "outsider": self.auth_headers(self.outsider), "anonymous": {}}[who]
        return self.client.get(path, **headers)


class ReadTests(MeshVisibilityTestCase):
    def test_a_private_mesh_is_invisible_to_everyone_but_its_owner_and_superusers(self):
        """404, not 403, which would confirm the mesh exists."""
        for who in ("outsider", "anonymous"):
            with self.subTest(who):
                for path in (f"/meshes/{self.mesh['id']}", f"/meshes/{self.mesh['id']}/devices"):
                    self.assertEqual(self.get(path, who).status_code, 404)
                self.assertEqual(self.get("/meshes", who).json(), [])
        self.assertEqual(self.get(f"/devices/{self.node['uuid']}", "outsider").status_code, 404)
        self.assertEqual(self.get("/devices", "outsider").json(), [])
        self.promote_to_superuser(self.outsider)
        self.assertEqual(self.get(f"/meshes/{self.mesh['id']}", "outsider").status_code, 200)

    def test_a_public_mesh_shows_viewers_its_public_fields_and_allowed_devices_without_keys(self):
        self.set_public()
        for who in ("outsider", "anonymous"):
            with self.subTest(who):
                detail = self.get(f"/meshes/{self.mesh['id']}", who).json()
                [listed] = self.get("/meshes", who).json()
                # channel_id is shown on purpose: without the PSK it is only half the pair.
                self.assertEqual((set(detail), set(listed), detail["channel_id"]), (PUBLIC_FIELDS, PUBLIC_FIELDS, "shared"))
                devices = self.get(f"/meshes/{self.mesh['id']}/devices", who).json()
                # The rejected registration is the owner's business, and admin keys are dropped, not blanked.
                self.assertEqual([d["node_id"] for d in devices], [1])
                self.assertNotIn("admin_keys_b64", devices[0])
                self.assertEqual(self.get("/meshes?owned=true", who).json(), [])
        one = self.get(f"/devices/{self.node['uuid']}", "outsider").json()
        self.assertNotIn("admin_keys_b64", one)
        self.assertEqual(self.get(f"/devices/{self.rejected['uuid']}", "outsider").status_code, 404)
        self.assertEqual(self.get("/devices?is_allowed=false", "outsider").json(), [])
        self.assertTrue(all("admin_keys_b64" not in d for d in self.get("/devices", "outsider").json()))

        # Otherwise the checks above could pass by hiding the fields from everyone.
        mesh = self.get(f"/meshes/{self.mesh['id']}", "owner").json()
        self.assertEqual(mesh["psk_b64"], "AAAA")
        self.assertEqual(self.get(f"/devices/{self.node['uuid']}", "owner").json()["admin_keys_b64"], ["AAAA"])
        self.assertEqual(len(self.get(f"/meshes/{self.mesh['id']}/devices", "owner").json()), 2)
        self.assertEqual([m["id"] for m in self.get("/meshes?owned=true", "owner").json()], [self.mesh["id"]])

        self.set_public(False)
        self.assertEqual(self.get(f"/meshes/{self.mesh['id']}", "outsider").status_code, 404)

    def test_the_source_filter_does_not_reveal_a_viewers_source(self):
        self.set_public()
        source = Source.objects.create(label="remote", server="mqtt.example.org", topic="msh/#")
        Mesh.objects.filter(pk=self.mesh["id"]).update(source=source)

        for who in ("outsider", "anonymous"):
            self.assertEqual(self.get(f"/meshes?source_id={source.id}", who).json(), [])


class WriteTests(MeshVisibilityTestCase):
    def test_a_viewer_can_read_but_never_write(self):
        self.set_public()
        variant = TelemetryVariant.objects.create(payload_kind="telemetry:environment_metrics")
        dtv = DeviceTelemetryVariant.objects.create(device_id=self.node["uuid"], telemetry_variant=variant)
        measurement = Measurement.objects.create(
            device_telemetry_variant=dtv,
            measurement_type=MeasurementType.objects.create(payload_kind="telemetry:environment_metrics", field_name="temperature"),
        )
        measurement_url = f"/devices/{self.node['uuid']}/measurements/{measurement.id}"
        self.assertEqual(self.get(measurement_url, "outsider").status_code, 200)
        cases = [
            ("put", f"/meshes/{self.mesh['id']}", {"label": "Mine now"}),
            ("delete", f"/meshes/{self.mesh['id']}", None),
            ("put", f"/devices/{self.node['uuid']}", {"label": "Mine"}),
            ("delete", f"/devices/{self.node['uuid']}", None),
            ("post", "/devices", {"node_id": 99, "mesh_id": self.mesh["id"], "is_gateway": False}),
            ("post", f"/devices/{self.node['uuid']}/alarm-rules", {"detector": "absence", "duration_seconds": 60}),
        ]
        for method, path, body in cases:
            with self.subTest(f"{method} {path}"):
                resp = getattr(self.client, method)(path, body, format="json", **self.auth_headers(self.outsider))
                self.assertEqual(resp.status_code, 403)
        # A private mesh refuses an outsider's writes the same way.
        self.set_public(False)
        for method, path, body in cases[:2]:
            with self.subTest(f"private {method} {path}"):
                resp = getattr(self.client, method)(path, body, format="json", **self.auth_headers(self.outsider))
                self.assertEqual(resp.status_code, 403)

    def test_a_new_mesh_is_private_and_publishing_emails_nobody_nor_touches_the_key(self):
        self.assertFalse(self.get(f"/meshes/{self.mesh['id']}", "owner").json()["is_public"])

        resp = self.client.put(f"/meshes/{self.mesh['id']}", {"is_public": True}, format="json", **self.auth_headers(self.owner))

        self.assertTrue(resp.json()["is_public"])
        self.assertEqual(self.get(f"/meshes/{self.mesh['id']}", "outsider").status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Mesh.objects.get(pk=self.mesh["id"]).psk_b64, "AAAA")


class MeshDeviceCountTests(MeshVisibilityTestCase):
    """`device_count` agrees with the device listing each caller gets; `archived_device_count` is the owner's."""

    def setUp(self):
        super().setUp()
        self.set_public()

    def test_each_caller_counts_the_devices_they_can_list(self):
        superuser = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(superuser)

        def counts(body):
            return body.get("device_count"), body.get("archived_device_count")

        cases = [
            ("owner", self.auth_headers(self.owner), (2, 1)),
            ("superuser", self.auth_headers(superuser), (2, 1)),
            ("viewer", self.auth_headers(self.outsider), (1, None)),
            ("anonymous", {}, (1, None)),
        ]
        for label, headers, expected in cases:
            with self.subTest(label):
                detail = self.client.get(f"/meshes/{self.mesh['id']}", **headers).json()
                [listed] = self.client.get("/meshes", **headers).json()
                self.assertEqual((counts(detail), counts(listed)), (expected, expected))
        self.assertEqual(counts(self.create_mesh(self.owner, channel_id="fresh")), (0, 0))

    def test_live_devices_are_the_allowed_ones_heard_within_five_publish_intervals(self):
        now = timezone.now()
        Device.objects.filter(mesh_id=self.mesh["id"]).update(last_seen=now - timedelta(hours=2))
        Device.objects.filter(mesh_id=self.mesh["id"], is_allowed=False).update(last_seen=now)
        no_interval_recent = self.create_node(self.owner, self.mesh, device_id=10)
        no_interval_old = self.create_node(self.owner, self.mesh, device_id=11)
        hourly = self.create_node(self.owner, self.mesh, device_id=12)
        self.create_node(self.owner, self.mesh, device_id=13)  # never heard
        Device.objects.filter(pk=no_interval_recent["uuid"]).update(last_seen=now - timedelta(minutes=20))
        Device.objects.filter(pk=no_interval_old["uuid"]).update(last_seen=now - timedelta(minutes=30))
        Device.objects.filter(pk=hourly["uuid"]).update(last_seen=now - timedelta(hours=4), publish_interval_seconds=3600)

        detail = self.get(f"/meshes/{self.mesh['id']}", "owner").json()
        [listed] = self.get("/meshes", "owner").json()
        public = self.get(f"/meshes/{self.mesh['id']}", "outsider").json()

        # Live: the one heard 20 minutes ago with no interval, and the hourly one heard 4 hours ago.
        # Not: one silent for 30 minutes, the rejected one heard just now, and one never heard.
        self.assertEqual([m["live_device_count"] for m in (detail, listed, public)], [2, 2, 2])
        self.assertEqual(detail["device_count"], 6)

    def test_the_list_makes_no_query_per_mesh_and_shows_the_newest_terms_to_the_owner(self):
        accepted = TermsAcceptance.objects.get(mesh_id=self.mesh["id"])
        accepted.pk = None
        accepted.terms_version = "renewed"
        accepted.accepted_at += timedelta(days=1)
        accepted.save()
        with CaptureQueriesContext(connection) as captured:
            self.get("/meshes", "owner")
        # Read now: the next request clears the query log.
        one_mesh = len(captured)
        other = self.create_mesh(self.owner, channel_id="other")
        self.create_node(self.owner, other, device_id=3)

        with self.assertNumQueries(one_mesh):
            listed = self.get("/meshes", "owner").json()

        self.assertEqual({m["id"]: m["device_count"] for m in listed}, {self.mesh["id"]: 2, other["id"]: 1})
        self.assertEqual(next(m for m in listed if m["id"] == self.mesh["id"])["terms_accepted_version"], "renewed")
        self.assertNotIn("terms_accepted_version", self.get("/meshes", "outsider").json()[0])


class FrontendUrlTests(SimpleTestCase):
    """Links are composed from the frontend base, the console prefix and the page."""

    def test_links_are_built_from_the_base_and_the_console_prefix(self):
        cases = [
            ("https://app.example.org/", "/console", console_url, ("meshes", "m1"), "https://app.example.org/console/meshes/m1"),
            ("https://app.example.org", "/", console_url, ("meshes", "m1"), "https://app.example.org/meshes/m1"),
            ("https://app.example.org", "/console", frontend_url, ("verify-email",), "https://app.example.org/verify-email"),
        ]
        for base, prefix, build, args, expected in cases:
            with self.subTest(expected), override_settings(PUBLIC_FRONTEND_URL=base, FRONTEND_CONSOLE_PATH=prefix):
                self.assertEqual(build(*args), expected)
