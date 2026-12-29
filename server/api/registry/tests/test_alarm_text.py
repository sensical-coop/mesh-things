"""The words an alarm is reported with, from its rule and the event's value."""
from datetime import datetime, timezone

from django.test import SimpleTestCase

from registry.alarm_text import alarm_sentence, alarm_title, duration, when_between
from registry.models import AlarmRule, Device, DeviceTelemetryVariant, Measurement, MeasurementType

AT = "2026-12-28T10:21:40+00:00"


def _rule(detector, name="Temperature", unit="degC", **fields):
    measurement = None
    if detector != "absence":
        measurement = Measurement(
            device_telemetry_variant=DeviceTelemetryVariant(),
            measurement_type=MeasurementType(field_name="some_field", display_name=name, native_unit=unit),
        )
    return AlarmRule(device=Device(), measurement=measurement, detector=detector, **fields)


class AlarmTextTests(SimpleTestCase):
    def test_what_happened_reads_as_a_sentence(self):
        limits = {"valid_min": 3, "valid_max": 40}
        cases = [
            # rule, value, title, sentence
            (_rule("range", **limits), 42.79999923706055, "Temperature above 40 °C",
             "The temperature reached 42.8 °C on 28 December at 10:21 UTC. Your limit is 40 °C."),
            (_rule("range", **limits), -2.5, "Temperature below 3 °C",
             "The temperature fell to -2.5 °C on 28 December at 10:21 UTC. Your limit is 3 °C."),
            (_rule("range", **limits), 20, "Temperature outside its limits", "The temperature was 20 °C on 28 December at 10:21 UTC."),
            (_rule("range", "PM2.5 standard", "ug/m3", valid_max=25), 25.004, "PM2.5 standard above 25 µg/m³",
             "The PM2.5 standard reached 25.004 µg/m³ on 28 December at 10:21 UTC. Your limit is 25 µg/m³."),
            (_rule("range", None, None, valid_max=1), 101325.12, "Some field above 1",
             "The some field reached 101325 on 28 December at 10:21 UTC. Your limit is 1."),
            (_rule("range", name="Relative humidity", valid_max=1), None, "Relative humidity outside its limits",
             "The relative humidity set off this alarm on 28 December at 10:21 UTC."),
            (_rule("flat_value", "Wind direction", "deg", duration_seconds=900), 0, "Wind direction stuck at 0°",
             "The wind direction stayed at exactly 0° for at least 15 minutes, until 28 December at 10:21 UTC."),
            (_rule("completeness", "pH", "pH"), 0.497, "Missing pH readings",
             "Only 50 % of the pH readings expected in the last 24 hours arrived. We noticed on 28 December at 10:21 UTC."),
            (_rule("completeness"), 7260, "Missing temperature readings",
             "No temperature readings arrived for 2 hours and 1 minute. We noticed on 28 December at 10:21 UTC."),
            # A 32-bit reading barely past the limit does not read as the limit.
            (_rule("range", valid_max=40), 40.000003814697266, "Temperature above 40 °C",
             "The temperature reached 40.0000038 °C on 28 December at 10:21 UTC. Your limit is 40 °C."),
            (_rule("range", valid_max=39.9999999), 40, "Temperature above 40 °C",
             "The temperature reached 40 °C on 28 December at 10:21 UTC. Your limit is 39.9999999 °C."),
            (_rule("absence", duration_seconds=900), 3600, "No readings for 1 hour",
             "We have not received any readings for 1 hour, since 28 December at 09:21 UTC."),
        ]
        for rule, value, title, sentence in cases:
            with self.subTest(title):
                self.assertEqual(alarm_title(rule, value), title)
                self.assertEqual(alarm_sentence(rule, value, AT, window_seconds=86400), sentence)

    def test_a_name_replaces_the_title(self):
        rule = _rule("range", valid_max=40)
        rule.name = "Too hot"
        self.assertEqual(alarm_title(rule, 42), "Too hot")

    def test_a_reminder_and_a_summary_word_it_differently(self):
        hot, silent = _rule("range", valid_max=40), _rule("absence", duration_seconds=900)

        self.assertEqual(
            alarm_sentence(hot, 42, AT, still=True),
            "The temperature was still 42 °C on 28 December at 10:21 UTC. Your limit is 40 °C.",
        )
        self.assertEqual(alarm_sentence(hot, 42, AT, dated=False), "The temperature reached 42 °C. Your limit is 40 °C.")
        self.assertEqual(
            alarm_sentence(silent, 3600, AT, dated=False), "No readings arrived for 1 hour, since 28 December at 09:21 UTC."
        )

    def test_settings_changed_after_the_alarm_are_not_given_as_its_cause(self):
        edited = {"updated_at": datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)}
        for rule, value, title, sentence in (
            # 36 °C was above the limit of 30 °C there was then, not below 40 °C.
            (_rule("range", valid_min=40, valid_max=50, **edited), 36, "Temperature outside its limits", "The temperature was 36 °C."),
            (_rule("flat_value", duration_seconds=86400, **edited), 20, "Temperature stuck at 20 °C",
             "The temperature stayed at exactly 20 °C."),
        ):
            with self.subTest(rule.detector):
                self.assertEqual(alarm_title(rule, value, AT), title)
                self.assertEqual(alarm_sentence(rule, value, AT, dated=False), sentence)

    def test_a_share_of_readings_without_its_window_claims_none(self):
        # As in an alarm held by the version that did not send it.
        self.assertEqual(
            alarm_sentence(_rule("completeness"), 0.5, AT, dated=False),
            "Only 50 % of the temperature readings expected arrived.",
        )

    def test_durations_keep_their_two_largest_units(self):
        for seconds, words in (
            (20, "1 minute"), (90, "1 minute"), (5400, "1 hour and 30 minutes"), (86400, "24 hours"),
            (3 * 86400 + 7260, "3 days and 2 hours"),
        ):
            with self.subTest(seconds):
                self.assertEqual(duration(seconds), words)

    def test_the_time_of_an_alarm_that_was_triggered_again_is_a_range(self):
        for first, words in (
            (AT, "28 December at 10:21 UTC"),
            ("2026-12-28T09:05:00+01:00", "28 December, from 08:05 to 10:21 UTC"),
            ("2026-12-27T23:50:00+00:00", "27 December at 23:50 to 28 December at 10:21 UTC"),
            (None, "28 December at 10:21 UTC"),
        ):
            with self.subTest(first):
                self.assertEqual(when_between(first, AT), words)
