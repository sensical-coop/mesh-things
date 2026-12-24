import uuid
from smtplib import SMTPServerDisconnected
from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives

from registry import email_health
from registry.management.commands.consume_quality_alarms import (
    ALARM_EMAIL_COOLDOWN_SECONDS,
    RETRY_MAX_SECONDS,
    RETRY_MIN_SECONDS,
    WINDOWS_KEY,
    Command as AlarmCommand,
    redis_client,
)
from registry.models import Device, Mesh, Owner

from .helpers import SIGNUP_TERMS, RegistryTestCase

NOW = 1_800_000_000.0
SMTP_TIMEOUT = SMTPServerDisconnected("Connection unexpectedly closed: The read operation timed out")


def _window(mesh, device_id=1):
    return f"{mesh['id']}:{device_id}"


def _alarm(mesh_id, device_id=1, detector="flat_value", channel="env.temperature", **overrides):
    event = {
        "mesh_id": str(mesh_id),
        "device_id": device_id,
        "channel": channel,
        "detector": detector,
        "source": "stream",
        "value": 21.0,
        "message": "Value flat at 21.0 for 12.0h (145 readings)",
        "triggered_at": "2026-09-06T12:00:00+00:00",
    }
    event.update(overrides)
    return event


class QualityAlarmRoutingTests(RegistryTestCase):

    def _device(self, owner_name="Alice", email="alarm-owner@example.com", **mesh_kwargs):
        """Owner + mesh + node, with the outbox cleared"""
        owner = self.create_owner(name=owner_name, email=email)
        mesh = self.create_mesh(owner, **mesh_kwargs)
        self.create_node(owner, mesh, device_id=1, label="greenhouse")
        mail.outbox.clear()
        return owner, mesh

    def test_alarm_emails_the_device_owner(self):
        _, mesh = self._device(label="Garden mesh")

        AlarmCommand._handle(
            _alarm(mesh["id"], 1, detector="absence", channel=None, message="No telemetry received for 900s")
        )

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ["alarm-owner@example.com"])
        self.assertIn("stopped publishing", sent.subject)
        self.assertIn("greenhouse", sent.subject)
        self.assertIn("Garden mesh", sent.body)
        self.assertIn("No telemetry received for 900s", sent.body)

    def test_alarm_links_to_the_device_and_mesh_in_the_console(self):
        _, mesh = self._device()
        device = Device.objects.get(mesh_id=mesh["id"], device_id=1)

        with self.settings(PUBLIC_FRONTEND_URL="https://app.example.org", FRONTEND_CONSOLE_PATH="/console"):
            AlarmCommand._handle(_alarm(mesh["id"], 1))

        body = mail.outbox[0].body
        self.assertIn(f"https://app.example.org/console/devices/{device.id}", body)
        self.assertIn(f"https://app.example.org/console/meshes/{mesh['id']}", body)

    def test_alarm_email_has_an_html_part_linking_the_device(self):
        _, mesh = self._device(label="Garden mesh")
        device = Device.objects.get(mesh_id=mesh["id"], device_id=1)

        with self.settings(PUBLIC_FRONTEND_URL="https://app.example.org", FRONTEND_CONSOLE_PATH="/console"):
            AlarmCommand._handle(_alarm(mesh["id"], 1, channel="environment_metrics.temperature", message="Stuck <at> 21"))

        [(html, mimetype)] = mail.outbox[0].alternatives
        self.assertEqual(mimetype, "text/html")
        self.assertIn(f'href="https://app.example.org/console/devices/{device.id}"', html)
        self.assertIn("Garden mesh", html)
        self.assertIn("2026-09-06 12:00 UTC", html)
        self.assertIn("Stuck &lt;at&gt; 21", html)
        self.assertIn("Stuck <at> 21", mail.outbox[0].body)

    def test_absence_email_explains_the_publish_vs_read_distinction(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None))

        self.assertIn("may still deliver this period later", mail.outbox[0].body)

    def test_condition_email_says_when_it_will_be_reminded(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"))

        self.assertIn("a reminder like this every 24 hours", mail.outbox[0].body)

    def test_completeness_email_names_the_channel(self):
        _, mesh = self._device()

        AlarmCommand._handle(
            _alarm(mesh["id"], 1, detector="completeness", channel="environment_metrics.temperature")
        )

        self.assertIn("environment_metrics.temperature", mail.outbox[0].body)
        self.assertIn("gaps", mail.outbox[0].subject)

    def test_second_alarm_is_held_for_the_summary(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, channel="env.humidity"), now=NOW + 10)

        self.assertEqual(len(mail.outbox), 1)

    def test_replayed_alarm_is_neither_emailed_nor_held(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range", replay=True), now=NOW)

        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_a_repeat_never_opens_a_window_or_emails(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS + 1)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_a_repeat_is_counted_in_an_open_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True, message="still flat"), now=NOW + 10)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Latest: still flat", mail.outbox[1].body)
        [(html, _)] = mail.outbox[1].alternatives
        self.assertIn("1 more alarm on greenhouse", html)
        self.assertIn("still flat", html)

    def test_a_repeat_is_not_emailed_even_without_a_cooldown(self):
        owner, mesh = self._device()
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=0)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW + 60)

        self.assertEqual(len(mail.outbox), 1)

    def test_hourly_repeats_of_one_condition_email_once_a_day(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        for hour in range(1, 49):
            now = NOW + hour * 3600 + 1
            AlarmCommand.flush_due_windows(now=now)
            AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=now)

        self.assertEqual(len(mail.outbox), 3)
        self.assertNotIn("Still active", mail.outbox[0].subject)
        reminder = mail.outbox[1]
        self.assertIn("Still active: Sensor value is flat", reminder.subject)
        self.assertIn("still triggered on one of your devices, since 2026-09-06 12:00 UTC", reminder.body)
        self.assertIn("a reminder like this every 24 hours", reminder.body)
        [(html, _)] = reminder.alternatives
        self.assertIn("Still active", html)
        self.assertIn("Ongoing since", html)
        self.assertIn("a reminder like this every 24 hours", html)
        self.assertNotIn("one summary of them", reminder.body)

    def test_a_condition_that_predates_its_record_is_reminded_at_once(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW + 3600)

        self.assertEqual([m.subject.startswith("[Mesh Things] Still active") for m in mail.outbox], [True])

    def test_reminders_can_be_switched_off(self):
        _, mesh = self._device()

        with patch("registry.management.commands.consume_quality_alarms.ALARM_REMINDER_SECONDS", 0):
            AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW)

        self.assertEqual(len(mail.outbox), 0)

    def test_a_summary_counts_as_emailing_its_conditions(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW + 10)
        closed = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        AlarmCommand.flush_due_windows(now=closed)

        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=closed + 23 * 3600)
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=closed + 24 * 3600)

        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("Alarm summary", mail.outbox[1].subject)
        self.assertIn("Still active", mail.outbox[2].subject)

    def test_an_absence_is_never_reminded(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None, repeat=True), now=NOW)

        self.assertEqual(len(mail.outbox), 0)

    def test_absence_is_emailed_at_most_once_a_day_per_device(self):
        _, mesh = self._device()
        absence = _alarm(mesh["id"], 1, detector="absence", channel=None)

        AlarmCommand._handle(absence, now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        AlarmCommand._handle(absence, now=NOW + 3 * 3600)
        AlarmCommand.flush_due_windows(now=NOW + 5 * 3600)
        AlarmCommand._handle(absence, now=NOW + 25 * 3600)

        self.assertEqual(len(mail.outbox), 2)
        self.assertNotIn("Alarm summary", mail.outbox[1].subject)

    def test_a_second_absence_the_same_day_is_counted_in_an_open_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 60)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Alarm summary", mail.outbox[1].subject)

    def test_absence_is_emailed_straight_away_during_an_open_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 10)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("stopped publishing", mail.outbox[1].subject)
        self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

    def test_owner_can_disable_the_cooldown(self):
        # alarm_email_cooldown_seconds=0 means "email on every alarm".
        owner, mesh = self._device()
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=0)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + 10**6)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_owner_cooldown_overrides_the_server_default(self):
        owner, mesh = self._device()
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=30)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + 30)

    def test_owner_without_a_cooldown_set_uses_the_server_default(self):
        owner, mesh = self._device()
        self.assertIsNone(Owner.objects.get(pk=owner["id"]).alarm_email_cooldown_seconds)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        self.assertEqual(
            redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        )

    def test_other_detectors_and_channels_are_held_in_the_same_window(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="flat_value", channel="env.temperature"), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="flat_value", channel="env.humidity"), now=NOW + 1)
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=NOW + 2)

        self.assertEqual(len(mail.outbox), 1)

    def test_each_device_gets_its_own_window(self):
        owner, mesh = self._device()
        self.create_node(owner, mesh, device_id=2, label="shed")
        mail.outbox.clear()

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 2), now=NOW + 1)

        self.assertEqual(len(mail.outbox), 2)

    def test_summary_is_sent_when_the_window_closes(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="flat_value", channel="env.temperature"), now=NOW)
        for i in range(3):
            AlarmCommand._handle(
                _alarm(
                    mesh["id"], 1, detector="flat_value", channel="env.temperature",
                    triggered_at=f"2026-09-06T12:0{i + 1}:00+00:00", message=f"flat #{i}",
                ),
                now=NOW + 60 * (i + 1),
            )
        AlarmCommand._handle(
            _alarm(mesh["id"], 1, detector="range", triggered_at="2026-09-06T12:30:00+00:00"),
            now=NOW + 1800,
        )

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS - 1)
        self.assertEqual(len(mail.outbox), 1)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        summary = mail.outbox[1]
        self.assertIn("Alarm summary", summary.subject)
        self.assertIn("greenhouse", summary.subject)
        self.assertIn("4 more time(s)", summary.body)
        self.assertIn("flat_value), env.temperature", summary.body)
        self.assertIn("3 time(s), first 2026-09-06 12:01 UTC, last 2026-09-06 12:03 UTC", summary.body)
        self.assertIn("Latest: flat #2", summary.body)
        self.assertIn("(range)", summary.body)
        self.assertIn("1 time(s)", summary.body)

    def test_no_summary_when_nothing_was_held(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_alarm_after_the_summary_opens_a_new_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS + 5)
        AlarmCommand.flush_due_windows(now=NOW + 2 * ALARM_EMAIL_COOLDOWN_SECONDS + 5)

        self.assertEqual(len(mail.outbox), 3)
        self.assertNotIn("Alarm summary", mail.outbox[2].subject)

    def test_alarm_after_an_unflushed_window_sends_its_summary_first(self):
        # The tick runs every few seconds, so an alarm can land on an ended window.
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS + 1)

        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("Alarm summary", mail.outbox[1].subject)
        self.assertIn("1 more time(s)", mail.outbox[1].body)
        self.assertNotIn("Alarm summary", mail.outbox[2].subject)

    def test_summary_for_a_deleted_device_is_dropped(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        Device.objects.filter(mesh_id=mesh["id"], device_id=1).delete()

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_a_summary_is_not_sent_to_a_device_registered_again_under_the_same_node(self):
        owner, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        Device.objects.filter(mesh_id=mesh["id"], device_id=1).delete()
        self.create_node(owner, mesh, device_id=1, label="new greenhouse")
        mail.outbox.clear()

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_the_new_registrations_alarms_replace_its_predecessors(self):
        owner, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1, message="old device"), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, message="old device"), now=NOW + 10)
        Device.objects.filter(mesh_id=mesh["id"], device_id=1).delete()
        self.create_node(owner, mesh, device_id=1, label="new greenhouse")
        mail.outbox.clear()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range", message="new device"), now=NOW + 20)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("new greenhouse", mail.outbox[0].subject)
        self.assertIn("Latest: new device", mail.outbox[0].body)
        self.assertNotIn("old device", mail.outbox[0].body)

    def test_a_new_registration_gets_a_new_summary_identity(self):
        from registry.management.commands.consume_quality_alarms import RETRY_KEY_PREFIX

        r = redis_client()
        event = {"detector": "range", "channel": "temperature", "triggered_at": NOW}
        AlarmCommand._hold("window", event, "first")
        r.hset(RETRY_KEY_PREFIX + "window", mapping={"instance": "earlier-summary", "attempts": 1})

        AlarmCommand._hold("window", event, "first")
        self.assertEqual(r.hget(RETRY_KEY_PREFIX + "window", "instance"), "earlier-summary")

        AlarmCommand._hold("window", event, "second")
        self.assertIsNone(r.hget(RETRY_KEY_PREFIX + "window", "instance"))
        self.assertEqual(r.hget(RETRY_KEY_PREFIX + "window", "attempts"), "1")

    def test_failed_summary_is_retried_after_a_delay_not_on_the_next_tick(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        closes = NOW + ALARM_EMAIL_COOLDOWN_SECONDS

        with patch(
            "registry.management.commands.consume_quality_alarms.send_templated_email",
            side_effect=RuntimeError("smtp down"),
        ):
            AlarmCommand.flush_due_windows(now=closes)
        AlarmCommand.flush_due_windows(now=closes + 10)
        self.assertEqual(len(mail.outbox), 1)

        AlarmCommand.flush_due_windows(now=closes + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Alarm summary", mail.outbox[1].subject)
        self.assertIn("1 more time(s)", mail.outbox[1].body)

    def test_retry_delay_doubles_up_to_an_hour(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        now = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        delays = []

        with patch(
            "registry.management.commands.consume_quality_alarms.send_templated_email",
            side_effect=RuntimeError("smtp down"),
        ):
            for _ in range(9):
                AlarmCommand.flush_due_windows(now=now)
                next_close = redis_client().zscore(WINDOWS_KEY, _window(mesh))
                delays.append(next_close - now)
                now = next_close

        self.assertEqual(delays, [60, 120, 240, 480, 960, 1920, 3600, 3600, 3600])
        self.assertEqual(RETRY_MAX_SECONDS, 3600)

    def test_every_attempt_at_a_summary_has_the_same_message_id(self):
        # If the server took an attempt but answered too late, its retries are the same message, not new ones.
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        now = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        message_ids = []

        def fail(message, *args, **kwargs):
            message_ids.append(message.extra_headers["Message-ID"])
            raise SMTP_TIMEOUT

        with patch.object(EmailMultiAlternatives, "send", autospec=True, side_effect=fail):
            for _ in range(2):
                AlarmCommand.flush_due_windows(now=now)
                now = redis_client().zscore(WINDOWS_KEY, _window(mesh))
        AlarmCommand.flush_due_windows(now=now)

        self.assertEqual(len(set(message_ids)), 1)
        self.assertEqual(mail.outbox[-1].extra_headers["Message-ID"], message_ids[0])
        self.assertRegex(message_ids[0], r"^<alarm-summary\.[0-9a-f]{32}@[^>]+>$")

    def test_a_summary_that_gained_alarms_gets_a_new_message_id(self):
        # The server may have kept the first attempt; the retry is different content, so it must not be dropped as a copy.
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        closes = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        message_ids = []

        def fail(message, *args, **kwargs):
            message_ids.append(message.extra_headers["Message-ID"])
            raise SMTP_TIMEOUT

        with patch.object(EmailMultiAlternatives, "send", autospec=True, side_effect=fail):
            AlarmCommand.flush_due_windows(now=closes)
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=closes + 5)
        AlarmCommand.flush_due_windows(now=closes + RETRY_MIN_SECONDS)

        self.assertNotEqual(mail.outbox[-1].extra_headers["Message-ID"], message_ids[0])
        self.assertIn("(range)", mail.outbox[-1].body)

    def test_absence_waits_for_a_summary_that_is_failing(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        closes = NOW + ALARM_EMAIL_COOLDOWN_SECONDS

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT) as send:
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=closes + 1)
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None, repeat=False), now=closes + 2)

        self.assertEqual(send.call_count, 1)
        AlarmCommand.flush_due_windows(now=closes + 1 + RETRY_MIN_SECONDS)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("(absence)", mail.outbox[1].body)

    def test_a_reminder_that_cannot_be_sent_is_held_for_a_summary(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        due = NOW + 25 * 3600

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=due)
        AlarmCommand.flush_due_windows(now=due + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Alarm summary", mail.outbox[1].subject)
        self.assertIn("could not be emailed when they happened", mail.outbox[1].body)

    def test_a_paused_first_email_waits_for_the_pause_without_counting_an_attempt(self):
        _, mesh = self._device()
        with patch.object(email_health, "paused_until", return_value=NOW + 300):
            AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + 300)
        self.assertIsNone(redis_client().hget(f"registry:alarm-retry:{_window(mesh)}", "attempts"))
        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand.flush_due_windows(now=NOW + 300)
        # The first real failure waits the shortest delay.
        self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + 300 + RETRY_MIN_SECONDS)

    def test_a_reminder_is_scheduled_before_it_is_held(self):
        # If holding it fails, an empty window is left, never a held alarm nothing will send.
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        due = NOW + 25 * 3600

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT), \
                patch.object(AlarmCommand, "_hold", side_effect=RuntimeError("redis gone")):
            with self.assertRaises(RuntimeError):
                AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=due)

        self.assertIsNotNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

    def test_a_new_window_drops_retry_state_left_by_an_older_worker(self):
        _, mesh = self._device()
        redis_client().hset(f"registry:alarm-retry:{_window(mesh)}", mapping={"attempts": 5, "first_unsent": 1})

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("1 more time(s)", mail.outbox[1].body)
        self.assertNotIn("could not be emailed", mail.outbox[1].body)

    def test_the_next_summary_gets_a_new_message_id(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        later = NOW + 2 * ALARM_EMAIL_COOLDOWN_SECONDS
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=later)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=later + 10)
        AlarmCommand.flush_due_windows(now=later + ALARM_EMAIL_COOLDOWN_SECONDS)

        summaries = [m for m in mail.outbox if "Alarm summary" in m.subject]
        self.assertEqual(len(summaries), 2)
        self.assertNotEqual(summaries[0].extra_headers["Message-ID"], summaries[1].extra_headers["Message-ID"])

    def test_alarm_on_an_ended_window_whose_summary_fails_is_held_not_lost(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        closes = NOW + ALARM_EMAIL_COOLDOWN_SECONDS

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=closes + 1)
        AlarmCommand.flush_due_windows(now=closes + 1 + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("2 more time(s)", mail.outbox[1].body)
        self.assertIn("(range)", mail.outbox[1].body)

    def test_alarm_for_an_unknown_device_is_skipped(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 999))

        self.assertEqual(len(mail.outbox), 0)

    def test_legacy_alarm_without_mesh_id_is_skipped(self):
        AlarmCommand._handle({"node_id": 1, "field": "x", "detector": "stuck_value"})

        self.assertEqual(len(mail.outbox), 0)

    def test_unverified_owner_is_not_emailed(self):
        _, mesh = self._device()
        unverified = self.client.post(
            "/owners",
            {**SIGNUP_TERMS, "name": "Unverified", "email": "unverified@example.com", "password": self.DEFAULT_PASSWORD},
            format="json",
        ).json()
        mesh_row = Mesh.objects.get(pk=uuid.UUID(mesh["id"]))
        mesh_row.owner = Owner.objects.get(pk=uuid.UUID(unverified["id"]))
        mesh_row.save()
        mail.outbox.clear()

        AlarmCommand._handle(_alarm(mesh["id"], 1))

        self.assertEqual(len(mail.outbox), 0)

    def test_send_failure_without_a_cooldown_propagates_for_the_poll_loop_to_catch(self):
        # No window to hold it in; the poll loop logs it, and the consumer keeps running.
        owner, mesh = self._device()
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=0)

        with patch(
            "registry.management.commands.consume_quality_alarms.send_templated_email",
            side_effect=RuntimeError("smtp down"),
        ):
            with self.assertRaises(RuntimeError):
                AlarmCommand._handle(_alarm(mesh["id"], 1))

    def test_failed_first_email_is_held_and_sent_in_the_summary_soon_after(self):
        # Not dropped, and later alarms join it rather than each trying an email of its own.
        _, mesh = self._device()

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand._handle(_alarm(mesh["id"], 1, message="first"), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, message="second"), now=NOW + 10)
        self.assertEqual(len(mail.outbox), 0)

        AlarmCommand.flush_due_windows(now=NOW + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        summary = mail.outbox[0]
        self.assertIn("Alarm summary", summary.subject)
        self.assertIn("could not be emailed when they happened", summary.body)
        self.assertIn("triggered 2 time(s)", summary.body)
        self.assertNotIn("more time(s)", summary.body)
        self.assertIn("Latest: second", summary.body)
        html = summary.alternatives[0][0]
        self.assertIn("could not be emailed when they happened", html)

    def test_failed_absence_email_is_held_and_not_retried_on_its_own(self):
        _, mesh = self._device()

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT) as send:
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW)
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 30)
        AlarmCommand.flush_due_windows(now=NOW + RETRY_MIN_SECONDS)

        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Alarm summary", mail.outbox[0].subject)
        self.assertIn("(absence)", mail.outbox[0].body)


class RecipientCapAlarmTests(RegistryTestCase):
    """An owner whose devices alarm at once gets the capped number of emails, and the rest in summaries."""

    def test_alarms_over_the_cap_are_held_and_summarised_after_the_hour(self):
        owner = self.create_owner(name="Alice", email="many-devices@example.com")
        mesh = self.create_mesh(owner)
        for device_id in range(1, 5):
            self.create_node(owner, mesh, device_id=device_id, label=f"node {device_id}")
        mail.outbox.clear()
        hour_end = NOW - NOW % 3600 + 3600

        with patch.dict("os.environ", {"REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_HOUR": "2"}), \
                patch.object(email_health, "time") as clock:
            clock.time.return_value = NOW
            for device_id in range(1, 5):
                AlarmCommand._handle(_alarm(mesh["id"], device_id), now=NOW)
            AlarmCommand.flush_due_windows(now=NOW + RETRY_MIN_SECONDS)
            self.assertEqual(len(mail.outbox), 2)

            clock.time.return_value = hour_end
            AlarmCommand.flush_due_windows(now=hour_end)

        self.assertEqual(len(mail.outbox), 4)
        self.assertTrue(all("Alarm summary" in m.subject for m in mail.outbox[2:]))
        self.assertIn("could not be emailed when they happened", mail.outbox[2].body)


class EmailOutageTests(RegistryTestCase):
    """The mail server times out for six hours while a device keeps alarming, as on 2026-12-16."""

    TICK_SECONDS = 10
    OUTAGE_SECONDS = 6 * 3600

    def setUp(self):
        super().setUp()
        owner = self.create_owner(name="Alice", email="outage-owner@example.com")
        self.mesh = self.create_mesh(owner)
        self.create_node(owner, self.mesh, device_id=1, label="greenhouse")
        mail.outbox.clear()

    def run_outage(self, open_window_first: bool):
        """Tick every 10 s and alarm every 3 h through the outage; return the attempts made."""
        # The pause reads the clock itself, so it runs on the same simulated time.
        clock = patch.object(email_health, "time")
        self.addCleanup(clock.stop)
        clock.start().time.side_effect = lambda: self.now
        self.now = start = NOW
        if open_window_first:
            AlarmCommand._handle(_alarm(self.mesh["id"], 1), now=start - 3000)
            AlarmCommand._handle(_alarm(self.mesh["id"], 1), now=start - 2000)
            start = NOW - 3000 + ALARM_EMAIL_COOLDOWN_SECONDS
        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT) as send:
            now = start
            while now < start + self.OUTAGE_SECONDS:
                self.now = now
                if (now - start) % (3 * 3600) == 0:
                    AlarmCommand._handle(_alarm(self.mesh["id"], 1, detector="absence", channel=None), now=now)
                AlarmCommand.flush_due_windows(now=now)
                now += self.TICK_SECONDS
        attempts = send.call_count
        for _ in range(int(RETRY_MAX_SECONDS / self.TICK_SECONDS) + 1):
            self.now = now
            AlarmCommand.flush_due_windows(now=now)
            now += self.TICK_SECONDS
        return attempts

    def test_an_open_window_does_not_retry_on_every_tick(self):
        attempts = self.run_outage(open_window_first=True)

        # The pause and the per-window delay keep it to a handful, not the 1930 of that day.
        self.assertLessEqual(attempts, 12)
        summaries = [m for m in mail.outbox if "Alarm summary" in m.subject]
        self.assertEqual(len(summaries), 1)

    def test_a_first_alarm_during_the_outage_ends_in_one_summary(self):
        attempts = self.run_outage(open_window_first=False)

        self.assertLessEqual(attempts, 12)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("could not be emailed when they happened", mail.outbox[0].body)
