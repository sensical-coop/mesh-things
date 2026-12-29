import os
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from registry.auth import hash_api_key
from registry.models import ApiKey, Owner, OwnerRole

from .helpers import RegistryTestCase

URL = "/owners/me/api-keys"


class ApiKeyTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()

    def create_key(self, expires_in="never", name="Laptop", auth=None):
        return self.client.post(
            URL, {"name": name, "expires_in": expires_in}, format="json", **self.auth_headers(auth or self.owner)
        )

    def whoami(self, key):
        return self.client.get("/owners/me", **self.auth_headers(key))


class ApiKeyTests(ApiKeyTestCase):
    def test_each_lifetime_sets_when_the_key_stops_working(self):
        lifetimes = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "never": None}
        for expires_in, lifetime in lifetimes.items():
            with self.subTest(expires_in):
                before = timezone.now()
                created = self.create_key(expires_in)
                self.assertEqual(created.status_code, 201)
                self.assertEqual(self.whoami(created.json()["api_key"]).json()["id"], self.owner["id"])
                expires_at = ApiKey.objects.get(pk=created.json()["id"]).expires_at
                if lifetime is None:
                    self.assertIsNone(expires_at)
                else:
                    self.assertAlmostEqual(expires_at, before + lifetime, delta=timedelta(minutes=1))

    def test_a_key_needs_a_name_and_a_known_lifetime(self):
        for body in (
            {"name": "Laptop"}, {"name": "Laptop", "expires_in": "90d"}, {"expires_in": "7d"},
            {"name": "  ", "expires_in": "7d"}, {"name": "x" * 101, "expires_in": "7d"},
        ):
            with self.subTest(body):
                resp = self.client.post(URL, body, format="json", **self.auth_headers(self.owner))
                self.assertEqual(resp.status_code, 400)

    def test_the_list_holds_the_callers_keys_newest_first_and_never_the_key(self):
        other = self.create_owner(email="other@example.com")
        self.create_key(auth=other)
        created = self.create_key("7d").json()

        listed = self.client.get(URL, **self.auth_headers(self.owner)).json()

        self.assertEqual([key["name"] for key in listed], ["Laptop", "Sign-up key"])
        self.assertEqual(listed[0], {k: v for k, v in created.items() if k != "api_key"})

    def test_revoking_a_key_stops_that_key_only(self):
        key = self.create_key().json()
        # A key from before this table is also in the column the previous release reads.
        Owner.objects.filter(pk=self.owner["id"]).update(api_key_hash=hash_api_key(key["api_key"]))

        self.assertEqual(self.client.delete(f"{URL}/{key['id']}", **self.auth_headers(self.owner)).status_code, 204)

        self.assertEqual(self.whoami(key["api_key"]).status_code, 401)
        self.assertEqual(self.whoami(self.owner).status_code, 200)
        self.assertIsNone(Owner.objects.get(pk=self.owner["id"]).api_key_hash)

    def test_only_working_keys_count_towards_the_most_an_owner_can_have(self):
        with patch("registry.views.API_KEYS_MAX", 2):
            temporary = self.create_key("24h").json()
            self.assertEqual(self.create_key().status_code, 409)
            ApiKey.objects.filter(pk=temporary["id"]).update(expires_at=timezone.now())
            self.assertEqual(self.create_key().status_code, 201)

    def test_another_owners_key_cannot_be_revoked(self):
        other = self.create_owner(email="other@example.com")
        key = self.create_key(auth=other).json()

        self.assertEqual(self.client.delete(f"{URL}/{key['id']}", **self.auth_headers(self.owner)).status_code, 404)
        self.assertEqual(self.whoami(key["api_key"]).status_code, 200)


class ExpiredKeyTests(ApiKeyTestCase):
    def test_an_expired_key_is_refused_by_name_without_using_up_the_failed_attempts(self):
        key = self.create_key("24h").json()
        ApiKey.objects.filter(pk=key["id"]).update(expires_at=timezone.now())
        with patch("registry.authentication.FAILED_AUTH_RATE_LIMIT", 1):
            for superuser in (False, True):
                Owner.objects.filter(pk=self.owner["id"]).update(is_superuser=superuser)
                for _ in range(2):
                    resp = self.whoami(key["api_key"])
                    self.assertEqual((resp.status_code, resp.json()["detail"]), (401, "This API key has expired"))
            Owner.objects.filter(pk=self.owner["id"]).update(is_superuser=False)
            self.assertEqual(self.whoami(self.owner).status_code, 200)


class TemporaryKeyTests(ApiKeyTestCase):
    def test_it_cannot_hand_out_access_that_outlives_it(self):
        temporary = self.create_key("24h").json()
        missing = "00000000-0000-0000-0000-000000000000"
        Owner.objects.filter(pk=self.owner["id"]).update(is_superuser=True, role=OwnerRole.OPERATOR)
        routes = [
            ("post", URL, {}),
            ("delete", f"{URL}/{missing}", None),
            ("put", "/owners/me", {"email": "new@example.com"}),
            ("post", "/owners/me/change-password", {}),
            ("post", "/sinks", {}),
            ("post", f"/sinks/{missing}/credentials", None),
            ("put", f"/owners/{missing}", {}),
            ("put", f"/operator-requests/{missing}", {}),
        ]
        with patch.dict(os.environ, {"REGISTRY__EMQX_API_URL": "https://emqx.test/api/v5"}):
            for method, url, body in routes:
                with self.subTest(f"{method} {url}"):
                    call = getattr(self.client, method)
                    refused = call(url, body, format="json", **self.auth_headers(temporary))
                    self.assertEqual(refused.status_code, 403)
                    self.assertIn("A key that expires cannot do this", refused.json()["detail"])
        self.assertEqual(Owner.objects.get(pk=self.owner["id"]).email, "owner@example.com")

    def test_it_keeps_the_rest_of_its_owners_access(self):
        temporary = self.create_key("24h").json()

        renamed = self.client.put(
            "/owners/me", {"name": "Alice", "email": self.owner["email"]}, format="json", **self.auth_headers(temporary)
        )

        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(self.client.get(URL, **self.auth_headers(temporary)).status_code, 200)
