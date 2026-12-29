"""Absence detection: the alarm timeline of one device, the command that runs it, and the email once it is back."""
import json
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import redis
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase

from registry import email_health
from registry.absence import Watched, due_alarms, silences
from registry.management.commands import run_absence_detection
from registry.management.commands.run_absence_detection import (
    DEVICE_MEMORY_KEY,
    DEVICE_SEEDED_KEY,
    MEMORY_KEY,
    SEEDED_KEY,
    Command,
)
from registry.management.commands.consume_quality_alarms import ABSENCE_EMAILED_KEY_PREFIX, ABSENCE_OPEN_KEY, redis_client
from registry.management.commands.consume_quality_alarms import Command as AlarmCommand
from registry.models import AlarmRule, Device, DeviceTelemetryVariant, TelemetryVariant

from .helpers import RegistryTestCase

MINUTE = 60_000
HOUR = 60 * MINUTE
LIMIT = 900  # Silent for 15 min alarms.
KEYS = (MEMORY_KEY, SEEDED_KEY, DEVICE_MEMORY_KEY, DEVICE_SEEDED_KEY, ABSENCE_OPEN_KEY)


def watched(rule_id="r", device_id=2, limit_seconds=LIMIT, last_seen_ms=None, **fields):
    return Watched(
        rule_id=rule_id, severity="warning", mesh_id="m", device_id=device_id, limit_seconds=limit_seconds,
        last_seen_ms=last_seen_ms, **fields,
    )


def at(hour, minute):
    return (hour * 60 + minute) * MINUTE


def hhmm(ms):
    minutes = ms // MINUTE
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


class Timeline:
    """One device, checked every minute from 10:00 as the command does."""

    def __init__(self, started_at=at(10, 0), **rule):
        self.device = watched(**rule)
        self.started_at = started_at
        self.now = started_at
        self.memory = {}
        self.alarms = []

    def run_until(self, end):
        while self.now < end:
            self.now += MINUTE
            for alarm in due_alarms([self.device], self.now, self.started_at, self.memory):
                self.alarms.append((hhmm(self.now), alarm["value"]))

    def publish_at(self, time):
        self.run_until(time)
        self.device.last_seen_ms = time


class AbsenceTimelineTests(SimpleTestCase):
    def test_a_silent_device_alarms_once(self):
        timeline = Timeline()
        timeline.publish_at(at(10, 0))

        timeline.run_until(at(23, 0))

        self.assertEqual(timeline.alarms, [("10:15", 900)])

    def test_a_second_silence_soon_after_is_held_until_three_limits_past_the_first_alarm(self):
        timeline = Timeline()
        timeline.publish_at(at(10, 0))
        timeline.publish_at(at(10, 20))
        timeline.publish_at(at(10, 25))

        timeline.run_until(at(12, 0))

        # 10:40 is only 25 min after the first alarm; held to 11:00 (45 min).
        self.assertEqual(timeline.alarms, [("10:15", 900), ("11:00", 2100)])

    def test_a_held_silence_does_not_alarm_if_the_device_publishes_meanwhile(self):
        timeline = Timeline()
        for time in (at(10, 0), at(10, 20), at(10, 25), at(10, 50), *range(at(10, 55), at(12, 0), 5 * MINUTE)):
            timeline.publish_at(time)

        timeline.run_until(at(12, 0))

        self.assertEqual([when for when, _ in timeline.alarms], ["10:15"])

    def test_a_second_silence_long_after_alarms_straight_away(self):
        timeline = Timeline()
        timeline.publish_at(at(10, 0))
        timeline.publish_at(at(11, 0))

        timeline.run_until(at(12, 0))

        self.assertEqual([when for when, _ in timeline.alarms], ["10:15", "11:15"])

    def test_a_silence_found_after_a_restart_waits_one_limit_first(self):
        timeline = Timeline(started_at=at(10, 30))
        timeline.device.last_seen_ms = at(10, 0)

        timeline.run_until(at(11, 0))

        self.assertEqual(timeline.alarms, [("10:45", 2700)])

    def test_a_long_limit_is_not_waited_out_again_after_a_restart(self):
        """An hour is enough for delayed telemetry to arrive, or one interval on a slower device."""
        for interval, waited in ((None, 1), (6 * 3600, 6)):
            with self.subTest(interval=interval):
                timeline = Timeline(started_at=50 * HOUR, limit_seconds=48 * 3600, interval_seconds=interval)
                timeline.device.last_seen_ms = 0

                timeline.run_until(60 * HOUR)

                self.assertEqual(timeline.alarms, [(hhmm((50 + waited) * HOUR), (50 + waited) * 3600)])

    def test_a_second_silence_is_held_a_day_at_most(self):
        device, memory = watched(limit_seconds=20 * 3600, last_seen_ms=0), {}
        self.assertEqual(len(due_alarms([device], 20 * HOUR, 0, memory)), 1)

        device.last_seen_ms = 21 * HOUR

        # Three limits would hold it to 80 h.
        self.assertEqual(due_alarms([device], 43 * HOUR, 0, memory), [])
        self.assertEqual(len(due_alarms([device], 44 * HOUR, 0, memory)), 1)

    def test_two_rules_on_one_device_alarm_on_their_own(self):
        rules, memory = [watched("short", last_seen_ms=0), watched("long", limit_seconds=3600, last_seen_ms=0)], {}

        alarmed = [
            (now // MINUTE, alarm["rule_id"]) for now in range(0, 3 * HOUR, MINUTE) for alarm in due_alarms(rules, now, -HOUR, memory)
        ]

        self.assertEqual(alarmed, [(15, "short"), (60, "long")])

    def test_a_device_that_never_published_does_not_alarm(self):
        timeline = Timeline()

        timeline.run_until(at(12, 0))

        self.assertEqual(timeline.alarms, [])

    def test_the_alarm_matches_what_the_alarms_consumer_reads(self):
        device = watched(device_id=7, last_seen_ms=at(10, 0))

        [alarm] = due_alarms([device], at(10, 15), 0, {})

        self.assertEqual(
            {k: alarm[k] for k in ("mesh_id", "device_id", "channel", "detector", "rule_id", "severity", "source", "value")},
            {"mesh_id": "m", "device_id": 7, "channel": None, "detector": "absence", "rule_id": "r",
             "severity": "warning", "source": "stream", "value": 900},
        )
        self.assertIn("900s (limit 900s)", alarm["message"])

    def test_seeding_marks_current_silences_without_alarming_them(self):
        silent = watched("silent", last_seen_ms=at(8, 0))
        active = watched("active", last_seen_ms=at(9, 59))

        memory = silences([silent, active], at(10, 0))

        self.assertEqual(memory, {"silent": {"last_alarm": None, "alarmed_for": at(8, 0)}})
        self.assertEqual(due_alarms([silent, active], at(10, 0), 0, memory), [])


class RunAbsenceDetectionTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.store = redis_client()
        self.store.delete(*KEYS)
        self.producer = MagicMock()
        owner = self.create_owner()
        mesh = self.create_mesh(owner)
        node = self.create_node(owner, mesh, device_id=7)
        self.device = Device.objects.get(pk=node["uuid"])
        self.rule = AlarmRule.objects.create(device=self.device, detector="absence", duration_seconds=LIMIT)
        self.variant, _ = TelemetryVariant.objects.get_or_create(payload_kind="telemetry:device_metrics")
        self.link = DeviceTelemetryVariant.objects.create(device=self.device, telemetry_variant=self.variant)

    def tearDown(self):
        self.store.delete(*KEYS)
        super().tearDown()

    def last_seen(self, ms):
        DeviceTelemetryVariant.objects.filter(pk=self.link.pk).update(
            last_seen=datetime.fromtimestamp(ms / 1000, timezone.utc)
        )

    def check(self, now_ms):
        return Command.run_check(self.store, self.producer, "alarms", started_ms=0, now_ms=now_ms)

    def test_a_device_silent_on_the_first_run_is_seeded_not_alarmed(self):
        self.last_seen(at(8, 0))

        self.assertEqual(self.check(at(10, 0)), [])
        self.producer.send.assert_not_called()
        self.assertTrue(self.store.exists(SEEDED_KEY))

    def test_a_silence_after_the_first_run_alarms_once_and_is_remembered(self):
        self.last_seen(at(9, 55))
        self.check(at(10, 0))

        alarms = self.check(at(10, 10)) + self.check(at(10, 11))

        self.assertEqual([alarm["value"] for alarm in alarms], [900])
        self.producer.send.assert_called_once()
        self.assertEqual(self.producer.send.call_args.args[0], "alarms")
        self.assertEqual(list(self.store.hgetall(MEMORY_KEY)), [str(self.rule.pk)])

    def test_the_quality_channels_of_a_silent_device_do_not_count_as_telemetry(self):
        """The hourly completeness check updates them whether the device publishes or not."""
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        quality, _ = TelemetryVariant.objects.get_or_create(payload_kind="computed:quality")
        DeviceTelemetryVariant.objects.create(
            device=self.device, telemetry_variant=quality, last_seen=datetime.fromtimestamp(at(10, 9) / 1000, timezone.utc)
        )

        self.assertEqual(len(self.check(at(10, 10))), 1)

    def test_the_command_starts_through_django(self):
        """As the container runs it: Django's own checks run first, so nothing may shadow them."""
        self.last_seen(at(9, 55))

        # Closing connections would close the test's own transaction.
        with (
            patch("registry.management.commands.run_absence_detection.KafkaProducer") as producer,
            patch("registry.management.commands.run_absence_detection.close_old_connections") as close,
        ):
            call_command("run_absence_detection", "--once")

        close.assert_called_once()
        producer.return_value.close.assert_called_once()
        self.assertTrue(self.store.exists(SEEDED_KEY))

    def test_the_memory_kept_by_device_moves_to_its_rules(self):
        """Without it, an upgrade would forget a silence it already alarmed, or alarm one again."""
        self.last_seen(at(9, 0))
        key = f"{self.device.mesh_id}:7"
        # The previous version could hold a later time, from the quality channels of a silent device.
        for by_device, alarmed in (
            ({key: {"last_alarm": at(9, 15), "alarmed_for": at(9, 0)}}, 0),
            ({key: {"last_alarm": at(9, 15), "alarmed_for": at(9, 10)}}, 0),
            ({key: {"last_alarm": at(8, 15), "alarmed_for": at(8, 0)}}, 1),
            ({}, 1),
        ):
            with self.subTest(by_device=by_device):
                self.store.delete(*KEYS)
                self.store.set(DEVICE_SEEDED_KEY, 1)
                if by_device:
                    self.store.hset(DEVICE_MEMORY_KEY, mapping={k: json.dumps(v) for k, v in by_device.items()})

                self.assertEqual(len(self.check(at(10, 0))), alarmed)

    def test_a_paused_rule_is_not_watched_and_its_memory_is_dropped(self):
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        self.check(at(10, 10))
        AlarmRule.objects.filter(pk=self.rule.pk).update(is_enabled=False)

        self.assertEqual(self.check(at(12, 0)), [])
        self.assertEqual(self.store.hgetall(MEMORY_KEY), {})

    def silence_emailed(self):
        """A silence from 09:55, alarmed at 10:10 and emailed by the alarms consumer, as in production."""
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        [alarm] = self.check(at(10, 10))
        AlarmCommand._handle(alarm)
        self.assertIn("You will get an email when it publishes again", mail.outbox[-1].body)
        mail.outbox.clear()

    def test_a_device_publishing_after_an_emailed_silence_is_reported_once(self):
        self.silence_emailed()
        self.check(at(10, 30))
        self.assertEqual(mail.outbox, [])

        self.last_seen(at(10, 40))
        self.check(at(10, 41))
        self.check(at(10, 42))

        [email] = mail.outbox
        self.assertIn("Publishing again", email.subject)
        self.assertIn("after a silence of 45 min", email.body)
        self.assertEqual(self.store.hgetall(ABSENCE_OPEN_KEY), {})

    def outbox_over(self, published, until):
        """The emails, as `S` for silent and `B` for back, with a check every minute and these readings."""
        cache.clear()
        mail.outbox.clear()
        self.last_seen(published[0])
        times = []
        with patch.object(email_health, "paused_until", return_value=None):
            for now in range(published[0], until, MINUTE):
                if now in published:
                    self.last_seen(now)
                sent = len(mail.outbox)
                for alarm in self.check(now):
                    AlarmCommand._handle(alarm, now=now / 1000)
                times += [
                    ("B" if "Publishing again" in email.subject else "S") + hhmm(now) for email in mail.outbox[sent:]
                ]
        return times

    def test_a_device_registered_again_does_not_end_its_predecessors_silence(self):
        self.silence_emailed()
        again = Device.objects.get(pk=self.device.pk)
        self.device.delete()
        again.pk = uuid.uuid4()
        again.save(force_insert=True)
        AlarmRule.objects.create(device=again, detector="absence", duration_seconds=LIMIT)
        self.link = DeviceTelemetryVariant.objects.create(device=again, telemetry_variant=self.variant)

        self.last_seen(at(10, 40))
        self.check(at(10, 41))

        self.assertEqual(mail.outbox, [])
        self.assertEqual(self.store.hgetall(ABSENCE_OPEN_KEY), {})

    def test_a_silence_after_a_back_online_email_is_emailed_too(self):
        published = [at(8, 0), *range(at(10, 0), at(12, 0), 5 * MINUTE)]

        self.assertEqual(self.outbox_over(published, at(20, 0)), ["S08:15", "B10:00", "S12:10"])

    def test_a_device_slower_than_configured_does_not_email_all_day(self):
        """Its last email says it is silent, until it publishes steadily and a day has passed."""
        steady = range(at(20, 0), at(36, 0), 5 * MINUTE)
        published = [*range(at(1, 0), at(20, 0), 60 * MINUTE), *steady]

        self.assertEqual(
            self.outbox_over(published, at(36, 0)),
            ["S01:15", "B02:00", "S02:15", "B03:00", "S03:15", "B04:00", "S04:15", "B26:01"],
        )
        self.assertIn("after a silence of 1 h 0 min", mail.outbox[-1].body)

    def test_a_silence_that_was_not_emailed_gets_no_email_when_it_ends(self):
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        self.check(at(10, 10))
        mail.outbox.clear()

        self.last_seen(at(10, 40))
        self.check(at(10, 41))

        self.assertEqual(mail.outbox, [])

    def test_an_email_that_cannot_go_now_is_sent_later_with_the_same_silence(self):
        self.silence_emailed()
        self.last_seen(at(10, 40))

        with patch.object(email_health, "paused_until", return_value=at(11, 0) / 1000):
            self.check(at(10, 41))
        self.assertEqual(mail.outbox, [])
        self.last_seen(at(11, 40))
        self.check(at(11, 41))

        [email] = mail.outbox
        self.assertIn("after a silence of 45 min", email.body)

    def test_an_absence_first_emailed_in_a_summary_is_also_followed_up(self):
        """With when the device came back, whether that was before the summary or after it."""
        for summary_at in (at(10, 20), at(11, 20)):
            with self.subTest(summary_at=summary_at):
                cache.clear()
                mail.outbox.clear()
                self.last_seen(at(9, 55))
                self.check(at(10, 0))
                [alarm] = self.check(at(10, 10))
                with patch.object(email_health, "paused_until", return_value=summary_at / 1000):
                    AlarmCommand._handle(alarm, now=at(10, 10) / 1000)
                published = [at(10, 40), at(11, 15), at(11, 30)]
                for seen in [t for t in published if t < summary_at]:
                    self.last_seen(seen)
                    self.check(seen + 1000)
                self.assertEqual(mail.outbox, [])

                AlarmCommand.flush_due_windows(now=summary_at / 1000)
                for seen in [t for t in published if t > summary_at]:
                    self.last_seen(seen)
                    self.check(seen + 1000)

                summary, back = mail.outbox
                self.assertIn("Alarm summary", summary.subject)
                self.assertIn("after a silence of 45 min", back.body)

    def test_a_second_silence_before_the_summary_is_the_one_followed_up(self):
        cache.clear()
        mail.outbox.clear()
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        with patch.object(email_health, "paused_until", return_value=at(11, 20) / 1000):
            for alarmed, back in ((at(10, 10), at(10, 20)), (at(10, 55), None)):
                [alarm] = self.check(alarmed)
                AlarmCommand._handle(alarm, now=alarmed / 1000)
                if back:
                    self.last_seen(back)
                    self.check(back + 1000)

        AlarmCommand.flush_due_windows(now=at(11, 20) / 1000)
        self.check(at(11, 21))
        self.assertEqual(len(mail.outbox), 1)
        self.last_seen(at(11, 30))
        self.check(at(11, 31))

        self.assertIn("after a silence of 1 h 10 min", mail.outbox[1].body)

    def test_a_held_silence_that_was_not_recorded_is_recorded_with_its_summary(self):
        older = json.dumps({"silent_since": "1970-01-01T08:00:00+00:00", "alarmed_at": "1970-01-01T08:15:00+00:00"})
        for left in (None, older):
            with self.subTest(left=left):
                cache.clear()
                mail.outbox.clear()
                self.last_seen(at(9, 55))
                self.check(at(10, 0))
                [alarm] = self.check(at(10, 10))
                with patch.object(email_health, "paused_until", return_value=at(10, 20) / 1000):
                    AlarmCommand._handle(alarm, now=at(10, 10) / 1000)
                [key] = self.store.hkeys(ABSENCE_OPEN_KEY)
                self.store.delete(ABSENCE_OPEN_KEY)
                if left:
                    self.store.hset(ABSENCE_OPEN_KEY, key, left)

                AlarmCommand.flush_due_windows(now=at(10, 20) / 1000)
                self.last_seen(at(10, 40))
                self.check(at(10, 41))

                self.assertIn("after a silence of 45 min", mail.outbox[1].body)

    def test_an_alarm_read_twice_keeps_the_time_the_device_came_back(self):
        cache.clear()
        mail.outbox.clear()
        self.last_seen(at(9, 55))
        self.check(at(10, 0))
        [alarm] = self.check(at(10, 10))
        with patch.object(email_health, "paused_until", return_value=at(11, 20) / 1000):
            AlarmCommand._handle(alarm, now=at(10, 10) / 1000)
            self.last_seen(at(10, 40))
            self.check(at(10, 41))
            AlarmCommand._handle(alarm, now=at(10, 42) / 1000)

        AlarmCommand.flush_due_windows(now=at(11, 20) / 1000)
        self.last_seen(at(11, 30))
        self.check(at(11, 31))

        self.assertIn("after a silence of 45 min", mail.outbox[1].body)

    def test_a_sent_email_is_not_repeated_when_recording_it_fails(self):
        self.silence_emailed()
        self.last_seen(at(10, 40))

        with patch.object(email_health, "record_sent", side_effect=redis.ConnectionError):
            self.check(at(10, 41))
        self.check(at(10, 42))

        self.assertEqual(len(mail.outbox), 1)

    def test_a_silence_recorded_while_the_email_goes_out_is_kept(self):
        self.silence_emailed()
        [(key, older)] = self.store.hgetall(ABSENCE_OPEN_KEY).items()
        newer = older.replace("10:10", "11:10")
        self.last_seen(at(10, 40))

        for error in (None, redis.ConnectionError()):
            with self.subTest(error=error):
                def send(*args):
                    self.store.hset(ABSENCE_OPEN_KEY, key, newer)
                    if error:
                        raise error

                self.store.hset(ABSENCE_OPEN_KEY, key, older)
                with patch.object(run_absence_detection, "send_back_online_email", side_effect=send):
                    self.check(at(10, 41))

                self.assertEqual(self.store.hget(ABSENCE_OPEN_KEY, key), newer)
                self.assertTrue(self.store.exists(f"{ABSENCE_EMAILED_KEY_PREFIX}{key}|{self.rule.pk}"))

