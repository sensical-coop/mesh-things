import re
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from registry.models import Owner
from registry.throttling import ResendVerificationThrottle

from .helpers import MESH_TERMS, SIGNUP_TERMS, RegistryTestCase


def _extract_token(email) -> str:
    match = re.search(r"token=(\S+)", email.body)
    assert match, email.body
    return match.group(1)


class VerificationTestCase(RegistryTestCase):
    def signup(self, email="alice@example.com", name="Alice", **extra):
        return self.client.post(
            "/owners", {**SIGNUP_TERMS, "name": name, "email": email, "password": self.DEFAULT_PASSWORD, **extra}, format="json"
        )

    def verify(self, token):
        return self.client.get(f"/owners/verify-email?token={token}")

    def resend(self, **body):
        """Uses the session that signing up opened."""
        return self.client.post("/owners/me/resend-verification", body, format="json")


class SignupVerificationTests(VerificationTestCase):
    def test_signing_up_sends_one_verification_email_with_a_text_and_an_html_link(self):
        body = self.signup(name="Seán O'Brien").json()

        self.assertEqual((body["is_active"], body["email_verified_at"]), (False, None))
        [message] = mail.outbox
        self.assertEqual(message.to, ["alice@example.com"])
        self.assertIn("Hi Seán O'Brien,", message.body)
        link = re.search(r"https?://\S+verify-email\?token=\S+", message.body).group(0)
        [(html, mimetype)] = message.alternatives
        self.assertEqual(mimetype, "text/html")
        self.assertIn(f'href="{link}"', html)

    def test_the_html_email_carries_the_logos_it_shows_inline(self):
        self.signup()

        [message] = mail.outbox
        shown = re.findall(r'src="cid:([^"]+)"', message.alternatives[0][0])
        sent = message.message()
        # RFC 2387: the related part names its root, the plain-text and HTML alternatives.
        self.assertEqual((sent.get_content_type(), sent.get_param("type")), ("multipart/related", "multipart/alternative"))
        root, *logos = sent.get_payload()
        self.assertEqual([p.get_content_type() for p in root.get_payload()], ["text/plain", "text/html"])
        self.assertEqual([logo["Content-ID"] for logo in logos], [f"<{name}>" for name in shown])
        for logo in logos:
            self.assertEqual(logo.get_content_type(), "image/png")
            self.assertTrue(logo["Content-Disposition"].startswith("inline"))
            self.assertTrue(logo.get_payload(decode=True).startswith(b"\x89PNG"))

    def test_both_parts_say_whose_project_mesh_things_is(self):
        self.signup()

        [message] = mail.outbox
        for part in (message.body, re.sub(r"<[^>]+>", "", message.alternatives[0][0])):
            self.assertIn("Mesh Things is a project by Sensical SCCL in Barcelona.", part)

    def test_a_failed_email_keeps_the_account(self):
        with patch("registry.views.send_verification_email", side_effect=RuntimeError("smtp down")):
            self.assertEqual(self.signup().status_code, 201)

        self.assertFalse(Owner.objects.get(email="alice@example.com").is_active)


class VerifyEmailTests(VerificationTestCase):
    def test_verifying_opens_the_gated_routes_and_the_link_stays_valid(self):
        self.signup()
        token = _extract_token(mail.outbox[0])
        mesh = {**MESH_TERMS, "channel_id": "X", "psk_b64": "AAAA"}
        gated = [
            ("post", "/meshes", mesh),
            ("post", "/devices", {"node_id": 1, "mesh_id": "00000000-0000-0000-0000-000000000000", "is_gateway": False}),
            ("get", "/owners/me/devices", None),
            ("get", "/owners/me/api-keys", None),
        ]
        for method, url, body in gated:
            with self.subTest(f"{method} {url}"):
                self.assertEqual(getattr(self.client, method)(url, body, format="json").status_code, 403)
        # The routes an unverified owner needs stay open.
        self.assertEqual(self.client.get("/owners/me").status_code, 200)
        self.assertEqual(self.client.put("/owners/me", {"name": "Alice B"}, format="json").status_code, 200)

        self.assertEqual(self.verify(token).status_code, 200)

        owner_row = Owner.objects.get(email="alice@example.com")
        self.assertTrue(owner_row.is_active)
        self.assertIsNotNone(owner_row.email_verified_at)
        self.assertEqual(self.client.post("/meshes", mesh, format="json").status_code, 201)
        again = self.verify(token)
        self.assertEqual((again.status_code, again.json()["detail"]), (200, "Email already verified"))

    def test_a_missing_invalid_or_expired_token_is_refused(self):
        self.signup()
        token = _extract_token(mail.outbox[0])
        Owner.objects.filter(email="alice@example.com").update(email_verification_sent_at=timezone.now() - timedelta(hours=25))

        for label, url in [("missing", "/owners/verify-email"), ("invalid", "/owners/verify-email?token=not-a-real-token"),
                           ("expired", f"/owners/verify-email?token={token}")]:
            with self.subTest(label):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 400)
                self.assertIsInstance(resp.json()["detail"], str)

    def test_an_unverified_owner_can_delete_their_account(self):
        self.signup()

        self.assertEqual(self.client.delete("/owners/me").status_code, 204)


class ResendVerificationTests(VerificationTestCase):
    def test_resending_replaces_the_token_and_does_nothing_once_verified(self):
        self.signup()
        old_token = _extract_token(mail.outbox[0])

        self.assertEqual(self.resend().status_code, 200)

        new_token = _extract_token(mail.outbox[1])
        self.assertEqual(self.verify(old_token).status_code, 400)
        self.assertEqual(self.verify(new_token).status_code, 200)
        self.assertEqual(self.resend().status_code, 200)
        self.assertEqual(len(mail.outbox), 2)

    def test_a_failed_email_is_a_502_and_resends_are_throttled(self):
        self.signup()
        with patch("registry.views.send_verification_email", side_effect=RuntimeError("smtp down")):
            self.assertEqual(self.resend().status_code, 502)
        cache.clear()

        with patch.object(ResendVerificationThrottle, "rate", "2/hour", create=True):
            for status in (200, 200, 429):
                self.assertEqual(self.resend().status_code, status)


class EmailChangeResetsVerificationTests(RegistryTestCase):
    def test_changing_the_email_needs_verifying_again_but_changing_the_name_does_not(self):
        owner = self.create_owner(email="old@example.com")
        mail.outbox.clear()

        resp = self.client.put("/owners/me", {"name": "New Name"}, format="json", **self.auth_headers(owner))
        self.assertTrue(resp.json()["is_active"])
        self.assertEqual(len(mail.outbox), 0)

        resp = self.client.put("/owners/me", {"email": "new@example.com"}, format="json", **self.auth_headers(owner))

        self.assertEqual((resp.json()["is_active"], resp.json()["email_verified_at"]), (False, None))
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        blocked = self.client.post(
            "/meshes", {**MESH_TERMS, "channel_id": "X", "psk_b64": "AAAA"}, format="json", **self.auth_headers(owner)
        )
        self.assertEqual(blocked.status_code, 403)


class ReturnPathTests(VerificationTestCase):
    def test_a_return_path_on_signup_or_resend_goes_into_the_link_and_still_verifies(self):
        resp = self.signup("a@example.com", next="/start")

        self.assertNotIn("next", resp.json())
        self.assertIn("verify-email?next=%2Fstart&token=", mail.outbox[0].body)
        self.assertEqual(self.verify(_extract_token(mail.outbox[0])).status_code, 200)
        self.signup("b@example.com")
        mail.outbox.clear()
        self.assertEqual(self.resend(next="/start").status_code, 200)
        self.assertIn("verify-email?next=%2Fstart&token=", mail.outbox[0].body)

    def test_a_path_outside_the_allowlist_is_refused(self):
        for i, bad in enumerate(["https://evil.example", "//evil.example", "/console/meshes", "/start?x=1"]):
            with self.subTest(next=bad):
                resp = self.signup(f"bad-{i}@example.com", next=bad)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("next", resp.json())
        self.assertEqual(len(mail.outbox), 0)
        self.signup("c@example.com")
        mail.outbox.clear()
        self.assertEqual(self.resend(next="https://evil.example").status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

        with self.settings(FRONTEND_RETURN_PATHS=["/welcome"]):
            self.assertEqual(self.signup("d@example.com", next="/start").status_code, 400)
            self.assertEqual(self.signup("e@example.com", next="/welcome").status_code, 201)
