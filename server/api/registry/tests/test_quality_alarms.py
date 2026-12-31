import json
import uuid
from datetime import datetime, timezone
from smtplib import SMTPServerDisconnected
from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives

from registry import email_health
from registry.management.commands.consume_quality_alarms import (
    ALARM_EMAIL_COOLDOWN_SECONDS,
    CHANNEL_HELD_KEY_PREFIX,
    CRITICAL_EMAILED_KEY_PREFIX,
    RETRY_MAX_SECONDS,
    RETRY_MIN_SECONDS,
    WINDOWS_KEY,
    Command as AlarmCommand,
    redis_client,
)
from registry.models import (
    AlarmRule,
    Device,
    DeviceTelemetryVariant,
    Measurement,
    MeasurementType,
    Mesh,
    Owner,
    TelemetryVariant,
)

from .helpers import SIGNUP_TERMS, RegistryTestCase

NOW = 1_800_000_000.0
SMTP_TIMEOUT = SMTPServerDisconnected("Connection unexpectedly closed: The read operation timed out")


def _is_summary(message) -> bool:
    return (message.extra_headers.get("Message-ID") or "").startswith("<alarm-summary.")


def _window(mesh, device_id=1):
    return f"{mesh['id']}:{device_id}"


SETTINGS = {"range": {"valid_max": 30}, "flat_value": {"duration_seconds": 3600}, "absence": {"duration_seconds": 900}}


def _rule(mesh_id, device_id, detector, channel, **fields):
    device = Device.objects.get(mesh_id=mesh_id, device_id=device_id)
    measurement = None
    if channel:
        kind, field = channel.split(".")
        variant, _ = TelemetryVariant.objects.get_or_create(payload_kind=f"telemetry:{kind}")
        link, _ = DeviceTelemetryVariant.objects.get_or_create(device=device, telemetry_variant=variant)
        measurement_type, _ = MeasurementType.objects.get_or_create(payload_kind=f"telemetry:{kind}", field_name=field)
        measurement, _ = Measurement.objects.get_or_create(
            device_telemetry_variant=link, measurement_type=measurement_type
        )
    rule = AlarmRule.objects.create(
        device=device, measurement=measurement, detector=detector, **SETTINGS.get(detector, {}), **fields
    )
    # Older than the alarms, which would otherwise read as raised before an edit.
    AlarmRule.objects.filter(pk=rule.pk).update(updated_at="2026-09-01T00:00:00+00:00")
    return rule


def _alarm_of(rule, **overrides):
    return _alarm(rule.device.mesh_id, rule.device.device_id, rule.detector, rule.channel, rule=rule, **overrides)


def _alarm(mesh_id, device_id=1, detector="flat_value", channel="env.temperature", rule=None, **overrides):
    """An event of `rule`, or of the device's only rule with that detector and channel, created on first use."""
    if rule is None:
        existing = AlarmRule.objects.filter(device__mesh_id=mesh_id, device__device_id=device_id, detector=detector)
        rule = next((r for r in existing if r.channel == channel), None) or _rule(mesh_id, device_id, detector, channel)
    event = {
        "rule_id": str(rule.pk),
        "severity": rule.severity,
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

    def test_the_first_alarm_emails_the_owner_what_happened_and_where(self):
        owner, mesh = self._device(label="Garden mesh")
        # No cooldown, so no case is held in a window the one before opened.
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=0)
        device = Device.objects.get(mesh_id=mesh["id"], device_id=1)
        links = [f"https://app.example.org/console/devices/{device.id}", "Garden mesh"]
        cases = [
            # detector, channel, value, subject, words in the body
            ("absence", None, 900, "No readings for 15 minutes - greenhouse",
             ["for 15 minutes, since 6 September at 11:45 UTC", "We will email you when it is back"]),
            ("range", "env.temperature", 36.0, "Temperature above 30 - greenhouse", ["Your limit is 30."]),
            ("completeness", "env.temperature", 0.5, "Missing temperature readings - greenhouse", ["Only 50 %", "in the last 24 hours"]),
            ("flat_value", "env.temperature", 21.0, "Temperature stuck at 21 - greenhouse", ["disconnected or broken"]),
        ]
        for n, (detector, channel, value, subject, body) in enumerate(cases):
            with self.subTest(detector), self.settings(PUBLIC_FRONTEND_URL="https://app.example.org", FRONTEND_CONSOLE_PATH="/console"):
                mail.outbox.clear()
                alarm = _alarm(mesh["id"], 1, detector=detector, channel=channel, value=value, window_seconds=86400)
                AlarmCommand._handle(alarm, now=NOW + n)
                [sent] = mail.outbox
                self.assertEqual((sent.to, sent.subject), (["alarm-owner@example.com"], subject))
                [(html, mimetype)] = sent.alternatives
                self.assertEqual(mimetype, "text/html")
                for words in body + links:
                    self.assertIn(words, sent.body)
                    self.assertIn(words, html)
                self.assertIn(f'href="https://app.example.org/console/meshes/{mesh["id"]}"', html)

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
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True, value=22.0), now=NOW + 10)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        [(html, _)] = mail.outbox[1].alternatives
        for part in (mail.outbox[1].body, html):
            self.assertIn("1 alarm on greenhouse", part)
            self.assertIn("stayed at exactly 22", part)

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
        self.assertNotIn("still active", mail.outbox[0].subject)
        reminder = mail.outbox[1]
        self.assertEqual(reminder.subject, "Temperature stuck at 21 (still active) - greenhouse")
        for part in (reminder.body, reminder.alternatives[0][0]):
            self.assertIn("Still active", part)
            self.assertIn("It started on 6 September at 12:00 UTC", part)
            self.assertIn("remind you again if it is still happening after 24 hours", part)

    def test_a_condition_that_predates_its_record_is_reminded_at_once(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=NOW + 3600)

        self.assertEqual(["(still active)" in m.subject for m in mail.outbox], [True])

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
        self.assertTrue(_is_summary(mail.outbox[1]))
        self.assertIn("still active", mail.outbox[2].subject)
        # The summary kept when the condition started.
        self.assertIn("It started on 6 September at 12:00 UTC", mail.outbox[2].body)

    def test_a_summary_says_when_an_ongoing_condition_started(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        later = NOW + 5 * 3600
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=later)
        AlarmCommand._handle(
            _alarm(mesh["id"], 1, repeat=True, triggered_at="2026-09-06T17:30:00+00:00"), now=later + 60
        )

        AlarmCommand.flush_due_windows(now=later + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertTrue(_is_summary(mail.outbox[-1]))
        self.assertIn("6 September, from 12:00 to 17:30 UTC", mail.outbox[-1].body)

    def test_a_reminder_gives_the_latest_start_of_a_condition_that_came_back(self):
        """Whether its second start was emailed on its own or in a summary."""
        for held in (False, True):
            with self.subTest(held=held):
                redis_client().flushdb()
                _, mesh = self._device(owner_name=f"Owner {held}", email=f"{held}@example.com".lower())
                AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
                AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
                again = NOW + 6 * 3600
                if held:
                    AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range"), now=again)
                AlarmCommand._handle(_alarm(mesh["id"], 1, triggered_at="2026-09-06T18:00:00+00:00"), now=again + 1)
                AlarmCommand.flush_due_windows(now=again + ALARM_EMAIL_COOLDOWN_SECONDS + 1)

                AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=again + 26 * 3600)

                self.assertIn("still active", mail.outbox[-1].subject)
                self.assertIn("It started on 6 September at 18:00 UTC", mail.outbox[-1].body)

    def test_an_absence_is_never_reminded(self):
        _, mesh = self._device()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None, repeat=True), now=NOW)

        self.assertEqual(len(mail.outbox), 0)

    def test_absence_is_emailed_at_most_once_a_day_per_rule(self):
        _, mesh = self._device()
        absence = _alarm(mesh["id"], 1, detector="absence", channel=None)

        AlarmCommand._handle(absence, now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        AlarmCommand._handle(absence, now=NOW + 3 * 3600)
        AlarmCommand.flush_due_windows(now=NOW + 5 * 3600)
        AlarmCommand._handle(absence, now=NOW + 25 * 3600)

        self.assertEqual(len(mail.outbox), 2)
        self.assertFalse(_is_summary(mail.outbox[1]))

    def test_a_second_absence_the_same_day_is_counted_in_an_open_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 60)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(_is_summary(mail.outbox[1]))

    def test_absence_is_emailed_straight_away_during_an_open_window(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 10)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("No readings", mail.outbox[1].subject)
        self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

    def test_the_owners_cooldown_sets_the_window_and_zero_turns_it_off(self):
        owner, mesh = self._device()
        for cooldown, closes in ((None, NOW + ALARM_EMAIL_COOLDOWN_SECONDS), (30, NOW + 30)):
            with self.subTest(cooldown):
                redis_client().delete(WINDOWS_KEY)
                Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=cooldown)
                AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
                self.assertEqual(redis_client().zscore(WINDOWS_KEY, _window(mesh)), closes)

        # Zero means an email on every alarm, with no window.
        redis_client().delete(WINDOWS_KEY)
        Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=0)
        mail.outbox.clear()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + 10**6)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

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
                    triggered_at=f"2026-09-06T12:0{i + 1}:00+00:00", value=21.0 + i,
                ),
                now=NOW + 60 * (i + 1),
            )
        AlarmCommand._handle(
            _alarm(mesh["id"], 1, detector="range", value=36.0, triggered_at="2026-09-06T12:30:00+00:00"),
            now=NOW + 1800,
        )
        AlarmCommand._handle(
            _alarm(mesh["id"], 1, detector="completeness", value=0.5, window_seconds=43200), now=NOW + 1900
        )

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS - 1)
        self.assertEqual(len(mail.outbox), 1)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        summary = mail.outbox[1]
        self.assertTrue(_is_summary(summary))
        self.assertEqual(summary.subject, "3 alarms - greenhouse")
        for part in (summary.body, summary.alternatives[0][0]):
            self.assertIn("expected in the last 12 hours arrived", part)
            self.assertIn("since our last email about this device", part)
            self.assertIn("Temperature stuck at 23", part)
            self.assertIn("6 September, from 12:01 to 12:03 UTC", part)
            self.assertIn("The temperature reached 36. Your limit is 30.", part)
            self.assertIn("6 September at 12:30 UTC", part)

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
        self.assertFalse(_is_summary(mail.outbox[2]))

    def test_alarm_after_an_unflushed_window_sends_its_summary_first(self):
        # The tick runs every few seconds, so an alarm can land on an ended window.
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)

        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS + 1)

        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(_is_summary(mail.outbox[1]))
        self.assertFalse(_is_summary(mail.outbox[2]))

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
        AlarmCommand._handle(_alarm(mesh["id"], 1, value=21.0), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, value=21.0), now=NOW + 10)
        Device.objects.filter(mesh_id=mesh["id"], device_id=1).delete()
        self.create_node(owner, mesh, device_id=1, label="new greenhouse")
        mail.outbox.clear()

        AlarmCommand._handle(_alarm(mesh["id"], 1, detector="range", value=36.0), now=NOW + 20)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("new greenhouse", mail.outbox[0].subject)
        self.assertIn("Temperature above 30", mail.outbox[0].body)
        self.assertNotIn("stuck", mail.outbox[0].body)

    def test_a_new_registration_gets_a_new_summary_identity(self):
        from registry.management.commands.consume_quality_alarms import RETRY_KEY_PREFIX

        r = redis_client()
        event = {"rule_id": "r", "detector": "range", "channel": "temperature", "triggered_at": NOW}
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
        self.assertTrue(_is_summary(mail.outbox[1]))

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
        self.assertIn("outside its limits", mail.outbox[-1].body)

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
        self.assertIn("No readings", mail.outbox[1].body)

    def test_a_reminder_that_cannot_be_sent_is_held_for_a_summary(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        due = NOW + 25 * 3600

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand._handle(_alarm(mesh["id"], 1, repeat=True), now=due)
        AlarmCommand.flush_due_windows(now=due + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(_is_summary(mail.outbox[1]))
        self.assertIn("could not email you about this when it happened", mail.outbox[1].body)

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
        self.assertNotIn("could not email you", mail.outbox[1].body)

    def test_the_next_summary_gets_a_new_message_id(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW + 10)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        later = NOW + 2 * ALARM_EMAIL_COOLDOWN_SECONDS
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=later)
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=later + 10)
        AlarmCommand.flush_due_windows(now=later + ALARM_EMAIL_COOLDOWN_SECONDS)

        summaries = [m for m in mail.outbox if _is_summary(m)]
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
        self.assertEqual(mail.outbox[1].subject, "2 alarms - greenhouse")

    def test_an_alarm_for_an_unknown_device_or_without_a_mesh_is_skipped(self):
        _, mesh = self._device()

        AlarmCommand._handle({**_alarm(mesh["id"], 1), "device_id": 999})
        AlarmCommand._handle({"node_id": 1, "field": "x", "detector": "stuck_value"})

        self.assertEqual(len(mail.outbox), 0)

    def test_an_alarm_whose_rule_no_longer_applies_is_skipped(self):
        _, mesh = self._device()
        events = {state: _alarm_of(_rule(mesh["id"], 1, "range", "env.temperature")) for state in ("paused", "deleted")}
        AlarmRule.objects.filter(pk=events["paused"]["rule_id"]).update(is_enabled=False)
        AlarmRule.objects.filter(pk=events["deleted"]["rule_id"]).delete()
        for state, event in events.items():
            with self.subTest(state):
                AlarmCommand._handle(event, now=NOW)
                self.assertEqual(len(mail.outbox), 0)
        rejected = _alarm(mesh["id"], 1)
        Device.objects.update(is_allowed=False)
        AlarmCommand._handle(rejected, now=NOW)
        self.assertEqual(len(mail.outbox), 0)

    def test_a_rules_name_and_severity_lead_its_email(self):
        _, mesh = self._device()

        AlarmCommand._handle(
            _alarm_of(_rule(mesh["id"], 1, "range", "env.temperature", name="Fridge <open>", severity="critical")), now=NOW
        )

        [sent] = mail.outbox
        self.assertEqual(sent.subject, "Critical: Fridge <open> - greenhouse")
        self.assertIn("Critical: Fridge <open>", sent.body)
        [(html, _)] = sent.alternatives
        self.assertIn(">Critical</span>", html)
        self.assertIn("Fridge &lt;open&gt;", html)

    def test_a_critical_alarm_is_emailed_at_once_during_a_window_but_once_per_rule(self):
        _, mesh = self._device()
        critical, other = (_rule(mesh["id"], 1, "range", "env.temperature", severity="critical") for _ in range(2))
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        for n, rule in enumerate((critical, critical, other, other)):
            AlarmCommand._handle(_alarm_of(rule), now=NOW + 10 + n)
        self.assertEqual(len(mail.outbox), 3)

        closes = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
        AlarmCommand.flush_due_windows(now=closes)
        self.assertEqual(len(mail.outbox), 4)
        self.assertEqual(mail.outbox[3].subject, "Critical: 2 alarms - greenhouse")

        # The next window starts afresh.
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=closes + 1)
        AlarmCommand._handle(_alarm_of(critical), now=closes + 2)
        self.assertEqual(len(mail.outbox), 6)

    def test_a_critical_alarm_that_opens_the_window_is_not_emailed_twice_in_it(self):
        _, mesh = self._device()
        critical = _rule(mesh["id"], 1, "range", "env.temperature", severity="critical")

        for n in range(3):
            AlarmCommand._handle(_alarm_of(critical), now=NOW + n)

        self.assertEqual(len(mail.outbox), 1)

    def test_a_critical_alarm_that_cannot_be_sent_is_retried_in_a_minute(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            AlarmCommand._handle(
                _alarm_of(_rule(mesh["id"], 1, "range", "env.temperature", severity="critical")), now=NOW + 10
            )
        AlarmCommand.flush_due_windows(now=NOW + 10 + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("- Critical: ", mail.outbox[1].body)

    def test_a_rule_raised_to_critical_emails_its_ongoing_alarm_once(self):
        for n, cooldown in enumerate((0, ALARM_EMAIL_COOLDOWN_SECONDS)):
            with self.subTest(cooldown=cooldown):
                owner, mesh = self._device(owner_name=f"Owner {n}", email=f"owner{n}@example.com")
                Owner.objects.filter(pk=owner["id"]).update(alarm_email_cooldown_seconds=cooldown)
                rule = _rule(mesh["id"], 1, "range", "env.temperature")
                AlarmCommand._handle(_alarm_of(rule), now=NOW)
                AlarmCommand._handle(_alarm_of(rule, repeat=True), now=NOW + 1)
                mail.outbox.clear()

                raised = _alarm_of(rule, repeat=True, severity="critical")
                for seconds in (2, 3):
                    AlarmCommand._handle(raised, now=NOW + seconds)
                [sent] = mail.outbox
                self.assertTrue(sent.subject.startswith("Critical: "), sent.subject)

                # Nor again once the window has closed.
                closed = NOW + ALARM_EMAIL_COOLDOWN_SECONDS
                AlarmCommand.flush_due_windows(now=closed)
                mail.outbox.clear()
                AlarmCommand._handle(raised, now=closed + 1)
                self.assertEqual(len(mail.outbox), 0)

                # Lowered and raised again, it is a new critical alarm.
                AlarmCommand._handle(_alarm_of(rule, repeat=True), now=closed + 2)
                AlarmCommand._handle(raised, now=closed + 3)
                self.assertEqual(len(mail.outbox), 1)

    def test_critical_rules_already_emailed_are_remembered_until_the_window_closes(self):
        """Without an expiry of their own, since the owner may lengthen the window while it is open."""
        _, mesh = self._device()
        key = CRITICAL_EMAILED_KEY_PREFIX + _window(mesh)
        AlarmCommand._handle(_alarm_of(_rule(mesh["id"], 1, "range", "env.temperature", severity="critical")), now=NOW)

        self.assertEqual(redis_client().ttl(key), -1)
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)
        self.assertFalse(redis_client().exists(key))

    def test_alarms_held_before_the_upgrade_reach_the_summary_under_their_copied_rules(self):
        _, mesh = self._device()
        AlarmCommand._handle(_alarm(mesh["id"], 1), now=NOW)
        mail.outbox.clear()
        _rule(mesh["id"], 1, "range", "env.temperature", name="Copied")
        _rule(mesh["id"], 1, "range", "env.humidity", is_enabled=False)
        # Before the migration that copied them. The copy for pressure was deleted since.
        AlarmRule.objects.update(created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        channels = ("env.temperature", "env.humidity", "env.pressure")
        for channel in channels:
            _rule(mesh["id"], 1, "range", channel, name="Added since")
        old_key = CHANNEL_HELD_KEY_PREFIX + _window(mesh)
        for channel in channels:
            entry = {
                "count": 3,
                "first_triggered_at": "2026-09-06T12:00:00+00:00",
                "last_triggered_at": "2026-09-06T13:00:00+00:00",
                "last_value": 40.0,
                "last_message": f"{channel} is over 30",
            }
            redis_client().hset(old_key, f"range|{channel}", json.dumps(entry))

        for _ in range(2):
            AlarmCommand.adopt_channel_held()
        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        [summary] = mail.outbox
        self.assertEqual(summary.subject, "1 alarm - greenhouse")
        self.assertIn("Copied", summary.body)
        self.assertIn("The temperature reached 40. Your limit is 30.", summary.body)
        for left_out in ("humidity", "pressure", "Added since"):
            self.assertNotIn(left_out, summary.body)
        self.assertFalse(redis_client().exists(old_key))

    def test_an_alarm_queued_before_the_upgrade_is_emailed_under_its_copied_rule(self):
        _, mesh = self._device()
        copied = [_alarm_of(_rule(mesh["id"], 1, "absence", None)), _alarm_of(_rule(mesh["id"], 1, "range", "env.humidity"))]
        AlarmRule.objects.update(created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        added_since = _alarm_of(_rule(mesh["id"], 1, "range", "env.temperature"))
        for event, emails in ((copied[0], 1), (copied[1], 1), (added_since, 0)):
            with self.subTest(detector=event["detector"], channel=event["channel"]):
                mail.outbox.clear()
                redis_client().delete(WINDOWS_KEY)
                queued = {k: v for k, v in event.items() if k not in ("rule_id", "severity")}
                AlarmCommand._handle(queued, now=NOW)
                self.assertEqual(len(mail.outbox), emails)

    def test_two_silence_rules_are_both_emailed(self):
        _, mesh = self._device()

        for n in range(2):
            AlarmCommand._handle(_alarm_of(_rule(mesh["id"], 1, "absence", None)), now=NOW + n)

        self.assertEqual(len(mail.outbox), 2)

    def test_a_summary_lists_the_active_rules_critical_first(self):
        _, mesh = self._device()
        warm = _rule(mesh["id"], 1, "range", "env.temperature", name="Warm")
        hot = _rule(mesh["id"], 1, "range", "env.temperature", name="Hot", severity="critical")
        gone = _rule(mesh["id"], 1, "completeness", "env.temperature", name="Deleted since")
        paused = _rule(mesh["id"], 1, "flat_value", "env.temperature", name="Paused since")
        for n, rule in enumerate((hot, warm, gone, paused, hot)):
            AlarmCommand._handle(_alarm_of(rule), now=NOW + n)
        gone.delete()
        AlarmRule.objects.filter(pk=paused.pk).update(is_enabled=False)

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        body = mail.outbox[1].body
        self.assertEqual(mail.outbox[1].subject, "Critical: 2 alarms - greenhouse")
        self.assertLess(body.index("- Critical: Hot"), body.index("- Warm"))
        for left_out in ("Deleted since", "Paused since"):
            self.assertNotIn(left_out, body)

    def test_a_summary_without_an_active_rule_is_not_sent(self):
        _, mesh = self._device()
        rule = _rule(mesh["id"], 1, "range", "env.temperature")
        for n in range(2):
            AlarmCommand._handle(_alarm_of(rule), now=NOW + n)
        rule.delete()

        AlarmCommand.flush_due_windows(now=NOW + ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(redis_client().zscore(WINDOWS_KEY, _window(mesh)))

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
            AlarmCommand._handle(_alarm(mesh["id"], 1, value=21.0), now=NOW)
        AlarmCommand._handle(_alarm(mesh["id"], 1, value=22.0), now=NOW + 10)
        self.assertEqual(len(mail.outbox), 0)

        AlarmCommand.flush_due_windows(now=NOW + RETRY_MIN_SECONDS)

        self.assertEqual(len(mail.outbox), 1)
        summary = mail.outbox[0]
        self.assertTrue(_is_summary(summary))
        self.assertIn("could not email you about this when it happened", summary.body)
        self.assertIn("stuck at 22", summary.body)
        self.assertIn("could not email you about this when it happened", summary.alternatives[0][0])

    def test_failed_absence_email_is_held_and_not_retried_on_its_own(self):
        _, mesh = self._device()

        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT) as send:
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW)
            AlarmCommand._handle(_alarm(mesh["id"], 1, detector="absence", channel=None), now=NOW + 30)
        AlarmCommand.flush_due_windows(now=NOW + RETRY_MIN_SECONDS)

        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(_is_summary(mail.outbox[0]))
        self.assertIn("No readings", mail.outbox[0].body)


class RecipientLimitAlarmTests(RegistryTestCase):
    """An owner whose devices alarm at once gets the day's number of emails, and the rest in summaries."""

    def setUp(self):
        super().setUp()
        owner = self.create_owner(name="Alice", email="many-devices@example.com")
        self.mesh = self.create_mesh(owner)
        for device_id in range(1, 8):
            self.create_node(owner, self.mesh, device_id=device_id, label=f"node {device_id}")
        mail.outbox.clear()
        limit = patch.dict("os.environ", {"REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_DAY": "4"})
        clock = patch.object(email_health, "time")
        limit.start()
        self.addCleanup(limit.stop)
        self.clock = clock.start().time
        self.addCleanup(clock.stop)

    def alarm(self, device_id, now=NOW, **rule):
        self.clock.return_value = now
        AlarmCommand._handle(_alarm_of(_rule(self.mesh["id"], device_id, "range", "env.temperature", **rule), value=36), now=now)

    def flush(self, now):
        self.clock.return_value = now
        AlarmCommand.flush_due_windows(now=now)

    def test_the_last_emails_say_what_follows_and_the_rest_waits_a_day(self):
        # A warning for five devices, then a critical alarm for three.
        for device_id in range(1, 6):
            self.alarm(device_id, now=NOW + device_id)
        for device_id in (5, 6, 7):
            self.alarm(device_id, now=NOW + 60, severity="critical")
        self.flush(NOW + 2 * ALARM_EMAIL_COOLDOWN_SECONDS)

        self.assertEqual([m.subject for m in mail.outbox], [
            "Temperature above 30 - node 1", "Temperature above 30 - node 2", "Temperature above 30 - node 3",
            "Critical: Temperature above 30 - node 5",
        ])
        for message, words in zip(mail.outbox[1:], (
            "you will get them together in one email", "we will only email you about critical alarms", "number 4 in 24 hours",
        )):
            for part in (message.body, message.alternatives[0][0]):
                self.assertIn(words, part)

        day = NOW + email_health.WINDOW_S
        self.flush(day + 1)
        self.assertEqual(len(mail.outbox), 5)
        self.flush(day + 70)

        summaries = mail.outbox[4:]
        self.assertTrue(all(_is_summary(m) for m in summaries))
        self.assertEqual({m.subject for m in summaries}, {
            "1 alarm - node 4", "1 alarm - node 5", "Critical: 1 alarm - node 6", "Critical: 1 alarm - node 7",
        })
        self.assertIn("could not email you about this when it happened", summaries[0].body)

    def test_a_critical_alarm_held_with_warnings_does_not_wait_for_their_turn(self):
        for device_id in (1, 2, 3):
            self.alarm(device_id, now=NOW + device_id)
        with patch.object(EmailMultiAlternatives, "send", side_effect=SMTP_TIMEOUT):
            self.alarm(4, now=NOW + 60, severity="critical")
        self.alarm(4, now=NOW + 70)

        self.flush(NOW + 60 + RETRY_MIN_SECONDS)

        self.assertEqual(mail.outbox[-1].subject, "Critical: 2 alarms - node 4")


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
        summaries = [m for m in mail.outbox if _is_summary(m)]
        self.assertEqual(len(summaries), 1)

    def test_a_first_alarm_during_the_outage_ends_in_one_summary(self):
        attempts = self.run_outage(open_window_first=False)

        self.assertLessEqual(attempts, 12)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("could not email you about this when it happened", mail.outbox[0].body)
