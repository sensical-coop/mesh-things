import re
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from registry.models import Owner
from registry.throttling import LoginThrottle, RequestPasswordResetThrottle

from .helpers import SIGNUP_TERMS, RegistryTestCase

NEW_PASSWORD = "N3w-Str0ng-Password!"


def _extract_token(email) -> str:
    match = re.search(r"token=(\S+)", email.body)
    assert match, email.body
    return match.group(1)


class SignupTests(RegistryTestCase):
    def test_a_weak_or_missing_password_is_refused(self):
        for label, password in [("missing", None), ("like the email", "similar@example.com"), ("too short", "abc123")]:
            with self.subTest(label):
                body = {**SIGNUP_TERMS, "name": "Alice", "email": "similar@example.com"}
                if password:
                    body["password"] = password
                resp = self.client.post("/owners", body, format="json")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("password", resp.json())

    def test_signing_up_signs_in_the_unverified_owner_with_a_usable_password(self):
        resp = self.client.post(
            "/owners", {**SIGNUP_TERMS, "name": "Alice", "email": "alice@example.com", "password": self.DEFAULT_PASSWORD},
            format="json",
        )

        self.assertIn("sessionid", resp.cookies)
        self.assertTrue(Owner.objects.get(email="alice@example.com").has_usable_password())
        me = self.client.get("/owners/me")
        self.assertFalse(me.json()["is_active"])
        # Unverified, so the gated routes stay shut.
        self.assertEqual(self.client.get("/owners/me/devices").status_code, 403)


class LoginTests(RegistryTestCase):
    def login(self, email, password, **headers):
        return self.client.post("/owners/login", {"email": email, "password": password}, format="json", **headers)

    def test_a_login_opens_a_session_that_logout_closes(self):
        owner = self.create_owner(name="Alice", email="alice@example.com")
        self.assertEqual(self.login("alice@example.com", "wrong").status_code, 401)
        self.assertEqual(self.login("nobody@example.com", "whatever").status_code, 401)

        resp = self.login("alice@example.com", self.DEFAULT_PASSWORD)

        self.assertEqual(resp.json()["id"], owner["id"])
        self.assertNotIn("devices", resp.json())
        self.assertIn("sessionid", resp.cookies)
        # The cookie alone authenticates the next request.
        self.assertEqual(self.client.get("/owners/me").json()["id"], owner["id"])
        self.assertEqual(self.client.post("/owners/logout").status_code, 200)
        self.assertEqual(self.client.get("/owners/me").status_code, 401)
        self.assertEqual(self.client.post("/owners/logout").status_code, 200)
        self.assertIn("csrftoken", self.client.get("/owners/csrf-cookie").cookies)

    def test_an_unverified_owner_can_log_in_but_not_reach_gated_routes(self):
        self.client.post(
            "/owners", {**SIGNUP_TERMS, "name": "Bob", "email": "bob@example.com", "password": self.DEFAULT_PASSWORD},
            format="json",
        )
        self.client.post("/owners/logout")

        self.assertFalse(self.login("bob@example.com", self.DEFAULT_PASSWORD).json()["is_active"])
        self.assertEqual(self.client.get("/owners/me").status_code, 200)
        self.assertEqual(self.client.get("/owners/me/devices").status_code, 403)

    def test_failed_logins_are_throttled_per_client_and_email(self):
        self.create_owner(name="Alice", email="alice@example.com")
        self.create_owner(name="Bob", email="bob@example.com")
        cases = [
            # first attempt, second attempt, status of the second
            ("the same client and email", ("alice@example.com", {}), ("alice@example.com", {}), 429),
            ("another client behind the proxy", ("alice@example.com", {"HTTP_X_FORWARDED_FOR": "203.0.113.1"}),
             ("alice@example.com", {"HTTP_X_FORWARDED_FOR": "203.0.113.2"}), 200),
            ("another email", ("alice@example.com", {}), ("bob@example.com", {}), 200),
            # Only the last forwarded entry, added by our proxy, counts.
            ("spoofed forwarded entries", ("alice@example.com", {"HTTP_X_FORWARDED_FOR": "198.51.100.1, 203.0.113.1"}),
             ("alice@example.com", {"HTTP_X_FORWARDED_FOR": "198.51.100.2, 203.0.113.1"}), 429),
        ]
        for label, (first_email, first_headers), (second_email, second_headers), status in cases:
            with self.subTest(label), patch.object(LoginThrottle, "rate", "1/min", create=True):
                cache.clear()
                self.login(first_email, "wrong", **first_headers)
                self.assertEqual(self.login(second_email, self.DEFAULT_PASSWORD, **second_headers).status_code, status)

class PasswordResetTests(RegistryTestCase):
    def request_reset(self, email):
        return self.client.post("/owners/request-password-reset", {"email": email}, format="json")

    def reset(self, token, password=NEW_PASSWORD):
        body = {"new_password": password} if token is None else {"token": token, "new_password": password}
        return self.client.post("/owners/reset-password", body, format="json")

    def test_a_reset_link_is_sent_only_to_a_known_email_and_sets_a_working_password_once(self):
        self.create_owner(name="Alice", email="alice@example.com")
        mail.outbox.clear()
        # The answer is the same either way, so it does not reveal who has an account.
        self.assertEqual(self.request_reset("nobody@example.com").status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

        self.assertEqual(self.request_reset("alice@example.com").status_code, 200)

        [sent] = mail.outbox
        self.assertEqual(sent.to, ["alice@example.com"])
        self.assertIn("reset-password?token=", sent.body)
        token = _extract_token(sent)
        self.assertEqual(self.reset(token).status_code, 200)
        login = self.client.post("/owners/login", {"email": "alice@example.com", "password": NEW_PASSWORD}, format="json")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(self.reset(token, "Another-Str0ng-1").status_code, 400)

    def test_a_missing_invalid_or_expired_token_is_refused(self):
        self.create_owner(name="Alice", email="alice@example.com")
        mail.outbox.clear()
        self.request_reset("alice@example.com")
        token = _extract_token(mail.outbox[0])
        Owner.objects.filter(email="alice@example.com").update(password_reset_sent_at=timezone.now() - timedelta(hours=2))

        for label, value in [("missing", None), ("invalid", "not-a-real-token"), ("expired", token)]:
            with self.subTest(label):
                self.assertEqual(self.reset(value).status_code, 400)

    def test_an_owner_without_a_usable_password_can_set_one(self):
        owner = Owner.objects.create_user(email="legacy@example.com", name="Legacy", is_active=True)
        self.assertFalse(owner.has_usable_password())
        self.request_reset("legacy@example.com")

        self.assertEqual(self.reset(_extract_token(mail.outbox[0])).status_code, 200)

        owner.refresh_from_db()
        self.assertTrue(owner.has_usable_password())

    def test_reset_requests_are_throttled_per_client(self):
        with patch.object(RequestPasswordResetThrottle, "rate", "1/min", create=True):
            self.assertEqual(self.request_reset("alice@example.com").status_code, 200)
            self.assertEqual(self.request_reset("alice@example.com").status_code, 429)


class ChangePasswordTests(RegistryTestCase):
    def change(self, current, new, **headers):
        return self.client.post(
            "/owners/me/change-password", {"current_password": current, "new_password": new}, format="json", **headers
        )

    def test_the_current_password_is_checked_and_cannot_be_reused(self):
        owner = self.create_owner()
        cases = [("a wrong current password", "wrong", NEW_PASSWORD), ("the same password", self.DEFAULT_PASSWORD, self.DEFAULT_PASSWORD)]
        for label, current, new in cases:
            with self.subTest(label):
                self.assertEqual(self.change(current, new, **self.auth_headers(owner)).status_code, 400)

    def test_changing_keeps_the_session_and_retires_the_old_password(self):
        self.create_owner(name="Alice", email="alice@example.com")
        self.client.post("/owners/login", {"email": "alice@example.com", "password": self.DEFAULT_PASSWORD}, format="json")

        self.assertEqual(self.change(self.DEFAULT_PASSWORD, NEW_PASSWORD).status_code, 200)

        self.assertEqual(self.client.get("/owners/me").status_code, 200)
        for password, status in ((self.DEFAULT_PASSWORD, 401), (NEW_PASSWORD, 200)):
            resp = self.client.post("/owners/login", {"email": "alice@example.com", "password": password}, format="json")
            self.assertEqual(resp.status_code, status)

    def test_an_api_key_client_changes_the_password_and_keeps_its_key(self):
        owner = self.create_owner(name="Bob", email="bob@example.com")

        self.assertEqual(self.change(self.DEFAULT_PASSWORD, NEW_PASSWORD, **self.auth_headers(owner)).status_code, 200)

        self.assertEqual(self.client.get("/owners/me", **self.auth_headers(owner)).status_code, 200)
        resp = self.client.post("/owners/login", {"email": "bob@example.com", "password": NEW_PASSWORD}, format="json")
        self.assertEqual(resp.status_code, 200)
