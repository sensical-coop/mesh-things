"""Every email's outcome is recorded, and superusers can read whether sending works."""
import time
from smtplib import SMTPDataError, SMTPRecipientsRefused, SMTPServerDisconnected
from unittest.mock import patch

import redis
from django.core import mail

from registry import email_health
from registry.emailing import EmailPaused, send_templated_email

from .helpers import RegistryTestCase


class EmailStatusTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.create_owner(name="Admin", email="email-status-admin@example.com")
        self.promote_to_superuser(self.admin)
        mail.outbox.clear()
        # Signing the admin up sent a verification email; start the record empty.
        email_health._client().delete(email_health.HEALTH_KEY, email_health.SENT_KEY, email_health.FAILED_KEY)

    def status(self, owner=None, expect=200):
        resp = self.client.get("/status/email", **self.auth_headers(owner or self.admin))
        self.assertEqual(resp.status_code, expect, resp.content)
        return resp.json()

    def send(self):
        send_templated_email("someone@example.com", "Subject", "password_reset", {"name": "A", "reset_link": "x", "ttl_hours": 1})

    def test_sent_emails_are_counted(self):
        self.send()

        body = self.status()

        self.assertTrue(body["ok"])
        self.assertEqual((body["sent_24h"], body["failed_24h"]), (1, 0))
        self.assertEqual(body["last_sent_template"], "password_reset")
        self.assertIsNone(body["last_failed_at"])

    def test_a_failing_mail_server_is_reported_until_a_send_succeeds(self):
        self.send()
        with patch("registry.emailing.EmailMultiAlternatives.send", side_effect=SMTPServerDisconnected("Connection unexpectedly closed")):
            with self.assertRaises(SMTPServerDisconnected):
                self.send()

        failing = self.status()
        self.send()
        recovered = self.status()

        self.assertFalse(failing["ok"])
        self.assertEqual(failing["last_error"], "SMTPServerDisconnected: Connection unexpectedly closed")
        self.assertEqual(failing["failed_24h"], 1)
        self.assertTrue(recovered["ok"])

    def test_counts_cover_one_day(self):
        email_health.record_sent("quality_alarm", now=1_000.0)
        email_health.record_sent("quality_alarm", now=1_000.0 + email_health.WINDOW_S + 10)

        self.assertEqual(email_health.summary(now=1_000.0 + email_health.WINDOW_S + 20)["sent_24h"], 1)

    def test_only_superusers_read_it(self):
        member = self.create_owner(name="Member", email="email-status-member@example.com")

        self.status(owner=member, expect=403)


class EmailPauseTests(RegistryTestCase):
    """Alarm emails pause after outage failures in a row, so an outage is not met with a retry per alarm."""

    def setUp(self):
        super().setUp()
        email_health._client().delete(email_health.HEALTH_KEY, email_health.SENT_KEY, email_health.FAILED_KEY)
        mail.outbox.clear()

    @staticmethod
    def fail_times(count: int, start: float = 1_000.0) -> float:
        for i in range(count):
            email_health.record_failed("quality_alarm", SMTPServerDisconnected("timed out"), now=start + i)
        return start + count - 1

    @staticmethod
    def send_disk_alert(throttled: bool):
        send_templated_email(
            "someone@example.com", "Subject", "disk_space",
            {"name": "A", "percent": 90, "free_gb": 1, "threshold": 80, "instance": "x"},
            throttled=throttled,
        )

    def test_not_paused_before_three_failures_in_a_row(self):
        last = self.fail_times(email_health.PAUSE_AFTER_FAILURES - 1)

        self.assertIsNone(email_health.paused_until(now=last))

    def test_pause_doubles_with_each_failure_up_to_an_hour(self):
        pauses = []
        for failures in range(email_health.PAUSE_AFTER_FAILURES, email_health.PAUSE_AFTER_FAILURES + 8):
            email_health._client().delete(email_health.HEALTH_KEY)
            last = self.fail_times(failures)
            pauses.append(email_health.paused_until(now=last) - last)

        self.assertEqual(pauses, [60, 120, 240, 480, 960, 1920, 3600, 3600])

    def test_pause_ends_after_its_delay(self):
        last = self.fail_times(email_health.PAUSE_AFTER_FAILURES)

        self.assertIsNone(email_health.paused_until(now=last + email_health.PAUSE_MIN_S))

    def test_a_success_clears_the_pause(self):
        last = self.fail_times(email_health.PAUSE_AFTER_FAILURES + 2)
        email_health.record_sent("password_reset", now=last + 1)

        self.assertIsNone(email_health.paused_until(now=last + 2))

    def test_throttled_emails_are_not_tried_while_paused(self):
        self.fail_times(email_health.PAUSE_AFTER_FAILURES, start=time.time())

        with patch("registry.emailing.EmailMultiAlternatives.send") as send:
            with self.assertRaises(EmailPaused) as raised:
                self.send_disk_alert(throttled=True)

        send.assert_not_called()
        self.assertGreater(raised.exception.until, time.time())
        # Not an attempt, so it neither counts as a failure nor lengthens the pause.
        self.assertEqual(email_health.summary()["failed_24h"], email_health.PAUSE_AFTER_FAILURES)

    def test_other_emails_are_still_tried_while_paused(self):
        # Their callers keep nothing to retry, so holding them back would lose them.
        self.fail_times(email_health.PAUSE_AFTER_FAILURES, start=time.time())

        self.send_disk_alert(throttled=False)
        send_templated_email("someone@example.com", "Subject", "password_reset", {"name": "A", "reset_link": "x", "ttl_hours": 1})

        self.assertEqual(len(mail.outbox), 2)

    def test_throttled_emails_are_sent_when_redis_is_unavailable(self):
        with patch.object(email_health, "paused_until", side_effect=redis.ConnectionError("down")):
            self.send_disk_alert(throttled=True)

        self.assertEqual(len(mail.outbox), 1)

    def test_a_refusal_is_not_an_outage_and_ends_the_run(self):
        # A rejected recipient means the server answered, so other alarms must not pause.
        self.fail_times(email_health.PAUSE_AFTER_FAILURES - 1)
        email_health.record_failed("quality_alarm", SMTPRecipientsRefused({"x@example.com": (550, b"no")}), now=2_000.0)
        email_health.record_failed("quality_alarm", SMTPServerDisconnected("timed out"), now=2_001.0)

        self.assertIsNone(email_health.paused_until(now=2_002.0))

    def test_timeouts_and_unreachable_servers_are_outages(self):
        self.assertTrue(email_health.is_outage(SMTPServerDisconnected("Connection unexpectedly closed: timed out")))
        self.assertTrue(email_health.is_outage(TimeoutError("timed out")))
        self.assertTrue(email_health.is_outage(OSError(101, "Network is unreachable")))
        self.assertFalse(email_health.is_outage(SMTPRecipientsRefused({})))
        self.assertFalse(email_health.is_outage(SMTPDataError(554, b"rejected")))

    def test_a_given_message_id_is_sent(self):
        send_templated_email(
            "someone@example.com", "Subject", "password_reset", {"name": "A", "reset_link": "x", "ttl_hours": 1},
            message_id="<fixed.1@example.com>",
        )

        self.assertEqual(mail.outbox[0].extra_headers["Message-ID"], "<fixed.1@example.com>")
        self.assertEqual(mail.outbox[0].message()["Message-ID"], "<fixed.1@example.com>")

    def test_a_line_break_in_a_name_does_not_stop_the_email(self):
        send_templated_email(
            "someone@example.com", "Air\r\nquality above 30", "password_reset",
            {"name": "A", "reset_link": "x", "ttl_hours": 1},
        )

        self.assertEqual(mail.outbox[0].message()["Subject"], "Air quality above 30")


class RecipientLimitTests(RegistryTestCase):
    """No recipient gets more than the daily limit of alarm emails."""

    LIMIT = {"REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_DAY": "4"}

    def setUp(self):
        super().setUp()
        mail.outbox.clear()

    @staticmethod
    def send_alarm(to="limited@example.com", throttled=True, urgent=False):
        send_templated_email(
            to, "Subject", "disk_space",
            {"name": "A", "percent": 90, "free_gb": 1, "threshold": 80, "instance": "x"},
            throttled=throttled, urgent=urgent,
        )

    def test_each_email_makes_room_for_another_a_day_later(self):
        start, day = 1_800_000_000.0, email_health.WINDOW_S
        for hours in (0, 1, 2):
            email_health.record_recipient("Mixed@Example.com", now=start + hours * 3600)
        now = start + 3 * 3600

        for case, args, until in (
            ("full until the first one is a day old", {"limit": 3}, start + day),
            ("room left", {"limit": 4}, None),
            ("the next one fills it", {"limit": 4, "adding": 1}, start + day),
            ("over a limit lowered since", {"limit": 2}, start + 3600 + day),
            ("no limit", {"limit": 0}, None),
            ("a day later", {"limit": 3, "now": start + day}, None),
        ):
            with self.subTest(case):
                self.assertEqual(email_health.recipient_full_until("mixed@example.com", **{"now": now, **args}), until)
        self.assertIsNone(email_health.recipient_full_until("someone-else@example.com", 1, now=now))

    def test_warnings_stop_first_and_critical_alarms_at_the_limit(self):
        with patch.dict("os.environ", self.LIMIT):
            for _ in range(3):
                self.send_alarm()
            with self.assertRaises(EmailPaused):
                self.send_alarm()
            self.send_alarm(urgent=True)
            with self.assertRaises(EmailPaused):
                self.send_alarm(urgent=True)
            self.send_alarm(to="someone-else@example.com")

        self.assertEqual([m.to[0] for m in mail.outbox], ["limited@example.com"] * 4 + ["someone-else@example.com"])

    def test_an_email_that_fails_does_not_count(self):
        refused = SMTPDataError(550, b"refused")
        with patch.dict("os.environ", self.LIMIT), patch.object(mail.EmailMultiAlternatives, "send", side_effect=refused):
            for _ in range(5):
                with self.assertRaises(SMTPDataError):
                    self.send_alarm()

        self.assertIsNone(email_health.recipient_full_until("limited@example.com", 1))

    def test_other_emails_are_not_limited(self):
        with patch.dict("os.environ", {"REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_DAY": "1"}):
            for _ in range(3):
                self.send_alarm(throttled=False)

        self.assertEqual(len(mail.outbox), 3)
