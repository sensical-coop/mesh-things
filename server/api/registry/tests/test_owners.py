from registry.models import Device

from .helpers import SIGNUP_TERMS, RegistryTestCase

PUBLIC_FIELDS = ["created_at", "id", "name"]
FULL_FIELDS = [
    "alarm_email_cooldown_seconds",
    "created_at",
    "email",
    "email_verification_sent_at",
    "email_verified_at",
    "id",
    "is_active",
    "is_staff",
    "is_superuser",
    "last_login",
    "name",
    "role",
    "source_rate_alerts_enabled",
    "status_alerts_enabled",
    "terms_accepted_at",
    "terms_accepted_version",
]


class OwnerDirectoryTests(RegistryTestCase):
    def test_signup_shows_the_key_once_and_refuses_a_taken_email(self):
        owner = self.create_owner(name="Alice", email="alice@example.com")
        self.assertGreater(len(owner["api_key"]), 20)

        self.assertNotIn("api_key", self.client.get(f"/owners/{owner['id']}").json())
        self.assertNotIn("api_key", self.client.get("/owners").json()[0])
        resp = self.client.post(
            "/owners",
            {**SIGNUP_TERMS, "name": "Bob", "email": "alice@example.com", "password": self.DEFAULT_PASSWORD},
            format="json",
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.client.get("/owners/00000000-0000-0000-0000-000000000000").status_code, 404)

    def test_each_caller_sees_the_shape_they_are_entitled_to(self):
        """Anonymous callers and other owners get the public shape: no email, nor who the superusers are."""
        owner = self.create_owner(name="Alice", email="alice@example.com")
        other = self.create_owner(name="Bob", email="bob@example.com")
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        me = self.auth_headers(owner)

        cases = [
            ("anonymous detail", f"/owners/{owner['id']}", {}, PUBLIC_FIELDS),
            ("anonymous list", "/owners", {}, PUBLIC_FIELDS),
            ("someone else's detail", f"/owners/{other['id']}", me, PUBLIC_FIELDS),
            # The list stays one shape, so an owner's own row is not widened there.
            ("the list, to an owner", "/owners", me, PUBLIC_FIELDS),
            ("own detail", f"/owners/{owner['id']}", me, FULL_FIELDS),
            ("own profile", "/owners/me", me, FULL_FIELDS),
            ("detail, to a superuser", f"/owners/{other['id']}", self.auth_headers(admin), FULL_FIELDS),
            ("list, to a superuser", "/owners", self.auth_headers(admin), FULL_FIELDS),
        ]
        for label, url, headers, fields in cases:
            with self.subTest(label):
                body = self.client.get(url, **headers).json()
                rows = body if isinstance(body, list) else [body]
                if isinstance(body, list):
                    self.assertEqual({r["id"] for r in rows}, {owner["id"], other["id"], admin["id"]})
                for row in rows:
                    self.assertEqual(sorted(row), fields)

    def test_the_full_record_reports_roles_and_verification(self):
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        unverified = self.client.post(
            "/owners",
            {**SIGNUP_TERMS, "name": "Iris", "email": "iris@example.com", "password": self.DEFAULT_PASSWORD},
            format="json",
        ).json()

        me = self.client.get("/owners/me", **self.auth_headers(admin)).json()
        # Django admin access is a separate capability: promoting to superuser does not grant it.
        self.assertEqual((me["is_superuser"], me["is_staff"]), (True, False))
        self.assertIsNotNone(me["email_verification_sent_at"])
        body = self.client.get(f"/owners/{unverified['id']}", **self.auth_headers(admin)).json()
        self.assertEqual((body["is_active"], body["email_verified_at"]), (False, None))

    def test_last_login_moves_on_a_password_login_but_not_on_bearer_requests(self):
        owner = self.create_owner(name="Nia", email="nia@example.com")

        before = self.client.get("/owners/me", **self.auth_headers(owner)).json()
        self.assertIsNotNone(before["last_login"])
        self.assertEqual(self.client.get("/owners/me", **self.auth_headers(owner)).json()["last_login"], before["last_login"])
        self.client.post("/owners/login", {"email": "nia@example.com", "password": self.DEFAULT_PASSWORD}, format="json")

        after = self.client.get("/owners/me", **self.auth_headers(owner)).json()
        self.assertGreater(after["last_login"], before["last_login"])


class OwnerMeTests(RegistryTestCase):
    def test_an_owner_updates_their_profile_and_cannot_take_a_used_email(self):
        self.create_owner(name="Bob", email="bob@example.com")
        owner = self.create_owner(name="Alice", email="alice@example.com")

        resp = self.client.put("/owners/me", {"name": "Alice Renamed"}, format="json", **self.auth_headers(owner))
        self.assertEqual((resp.json()["name"], resp.json()["email"]), ("Alice Renamed", "alice@example.com"))
        resp = self.client.put("/owners/me", {"email": "bob@example.com"}, format="json", **self.auth_headers(owner))
        self.assertEqual(resp.status_code, 409)

    def test_the_alarm_email_cooldown_is_null_by_default_and_bounded_to_thirty_days(self):
        owner = self.create_owner()
        self.assertIsNone(self.client.get("/owners/me", **self.auth_headers(owner)).json()["alarm_email_cooldown_seconds"])

        for value, status in [(7200, 200), (0, 200), (None, 200), (-1, 400), (30 * 24 * 3600 + 1, 400)]:
            with self.subTest(value):
                resp = self.client.put(
                    "/owners/me", {"alarm_email_cooldown_seconds": value}, format="json", **self.auth_headers(owner)
                )
                self.assertEqual(resp.status_code, status)
                if status == 200:
                    self.assertEqual(resp.json()["alarm_email_cooldown_seconds"], value)

    def test_rotating_the_key_invalidates_the_old_one_immediately(self):
        owner = self.create_owner()

        resp = self.client.post("/owners/me/rotate-key", **self.auth_headers(owner))

        new_key = resp.json()["api_key"]
        self.assertNotEqual(new_key, owner["api_key"])
        self.assertEqual(self.client.get("/owners/me", **self.auth_headers(owner)).status_code, 401)
        self.assertEqual(self.client.get("/owners/me", **self.auth_headers(new_key)).json()["id"], owner["id"])


class OwnerDeletionTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner(name="Alice", email="alice@example.com")
        self.admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(self.admin)

    def routes(self, owner):
        """Deleting oneself, and a superuser deleting someone else, take the same path."""
        return [
            ("own account", "/owners/me", self.auth_headers(owner)),
            ("by a superuser", f"/owners/{owner['id']}", self.auth_headers(self.admin)),
        ]

    def test_deleting_an_owner_removes_their_devices_and_clears_the_decoder(self):
        for n, label in enumerate(("own account", "by a superuser")):
            with self.subTest(label):
                owner = self.create_owner(name="Bob", email=f"bob{n}@example.com")
                mesh = self.create_mesh(owner)
                allowed = [self.create_gateway(owner, mesh, device_id=10 * n + i) for i in (1, 3)]
                rejected = self.create_gateway(owner, mesh, device_id=10 * n + 2)
                node = self.create_node(owner, mesh, device_id=5, admin_keys_b64=["AAAA"])
                for device in (rejected, node):
                    self.client.put(f"/devices/{device['uuid']}", {"is_allowed": False}, format="json", **self.auth_headers(owner))
                self.fake_publisher.reset_mock()
                _, url, headers = self.routes(owner)[n]

                self.assertEqual(self.client.delete(url, **headers).status_code, 204)

                # Every allowed gateway has a key to remove, and the rejected node a rejection to lift.
                self.assertEqual(self.fake_publisher.publish_gateway_delete.call_count, 2)
                self.assertEqual(self.fake_publisher.publish_node_unreject.call_count, 1)
                devices = [*allowed, rejected, node]
                self.assertFalse(Device.objects.filter(pk__in=[d["uuid"] for d in devices]).exists())
                self.assertEqual(self.client.get(f"/owners/{owner['id']}").status_code, 404)
                self.assertEqual(self.client.get("/owners/me", **self.auth_headers(owner)).status_code, 401)

    def test_a_failed_publish_keeps_the_owner_and_their_devices(self):
        mesh = self.create_mesh(self.owner)
        self.create_gateway(self.owner, mesh, device_id=1)
        self.fake_publisher.publish_gateway_delete.side_effect = RuntimeError("kafka down")

        for label, url, headers in self.routes(self.owner):
            with self.subTest(label):
                self.assertEqual(self.client.delete(url, **headers).status_code, 502)
                self.assertEqual(self.client.get(f"/owners/{self.owner['id']}").status_code, 200)
                self.assertTrue(Device.objects.filter(mesh_id=mesh["id"]).exists())

    def test_a_superuser_can_delete_themselves_and_not_an_unknown_owner(self):
        resp = self.client.delete("/owners/00000000-0000-0000-0000-000000000000", **self.auth_headers(self.admin))
        self.assertEqual(resp.status_code, 404)

        self.assertEqual(self.client.delete(f"/owners/{self.admin['id']}", **self.auth_headers(self.admin)).status_code, 204)
        self.assertEqual(self.client.get(f"/owners/{self.admin['id']}").status_code, 404)
