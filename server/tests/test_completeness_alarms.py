"""Completeness alarms across repeated scans of the same 24 h of history.

Needs Celery, so it runs in the quality worker image rather than in CI.
"""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("celery")

from quality_worker import tasks  # noqa: E402

CHANNEL = "environment_metrics.temperature"
START = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _every(minutes, start, end):
    t, out = start, []
    while t <= end:
        out.append((t, 20.0))
        t += timedelta(minutes=minutes)
    return out


class FakeRegistry:
    def __init__(self, interval, absence):
        self.interval = interval
        self.registered_at = START - timedelta(days=30)
        self.rules = [
            {"id": "c", "channel": CHANNEL, "detector": "completeness", "severity": "warning", "is_enabled": True,
             "duration_seconds": None}
        ]
        if absence:
            self.rules.append(
                {"id": "a", "channel": None, "detector": "absence", "severity": "warning", "is_enabled": True,
                 "duration_seconds": absence}
            )
        self.calls = []

    def devices(self, **_):
        self.calls.append("devices")
        return [self.device("d")]

    def device(self, uuid):
        self.calls.append("device")
        if uuid != "d":
            return None
        return {
            "uuid": "d",
            "mesh_id": "m",
            "node_id": 1,
            "reading_interval_seconds": self.interval,
            "created_at": self.registered_at.isoformat(),
        }

    def device_alarm_rules(self, _):
        return self.rules

    def telemetry_variants(self):
        self.calls.append("telemetry_variants")
        return []

    def device_measurements(self, _):
        return [
            {
                "id": "r",
                "measurement_type": {"channel": CHANNEL, "origin": "measured", "payload_kind": "telemetry:x"},
            }
        ]


class FakeInflux:
    def __init__(self):
        self.series = []
        # When the device's absence alarms were raised, and when its other channels reported.
        self.absences = []
        self.other_readings = []

    def read_channel(self, *_):
        return self.series

    def read_alarms(self, bucket, start, stop, detector, device):
        assert (detector, device) == ("absence", ("m", 1))
        return [{"time": t} for t in self.absences if start <= t < stop]

    def first_reading_after(self, mesh_id, node_id, start, stop):
        return next(iter(self.reading_times(mesh_id, node_id, start, stop)), None)

    def reading_times(self, mesh_id, node_id, start, stop):
        return sorted(t for t in {t for t, _ in self.series} | set(self.other_readings) if start <= t < stop)

    def write_quality_metric(self, *_):
        pass


class FakePublisher:
    def __init__(self):
        self.alarms = []
        self.is_down = False

    def publish(self, alarm):
        if self.is_down:
            raise RuntimeError("kafka down")
        self.alarms.append(alarm)

    def publish_discovery(self, *_, **__):
        pass


class FakeMemory:
    def __init__(self):
        self.seen = set()

    def first_time(self, key, ttl_seconds):
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    def forget(self, keys):
        self.seen -= set(keys)


@pytest.fixture(autouse=True)
def _fresh_variants_cache(monkeypatch):
    monkeypatch.setattr(tasks, "_variants_cache", None)


@pytest.fixture
def worker(monkeypatch):
    """Returns make(interval, absence), `absence` being the seconds of the device's silence rule, if any."""
    def make(interval, absence=None):
        influx, publisher, memory = FakeInflux(), FakePublisher(), FakeMemory()
        registry = make.registry = FakeRegistry(interval, absence)
        # Scans run just after the last reading, as they would live.
        monkeypatch.setattr(tasks, "_utcnow", lambda: influx.series[-1][0] + timedelta(minutes=1))
        monkeypatch.setattr(tasks, "get_registry_client", lambda: registry)
        monkeypatch.setattr(tasks, "get_influx_io", lambda: influx)
        monkeypatch.setattr(tasks, "get_alarm_publisher", lambda: publisher)
        monkeypatch.setattr(tasks, "get_alarm_memory", lambda: memory)
        return influx, publisher

    return make


def test_a_gap_alarms_once_across_hourly_scans(worker):
    influx, publisher = worker(interval=300)
    # 5 min readings with one 45 min hole, over 6 intervals and the 30 min floor.
    influx.series = _every(5, START, START + timedelta(hours=10)) + _every(
        5, START + timedelta(hours=10, minutes=45), START + timedelta(hours=24)
    )

    for _ in range(24):
        tasks.check_completeness("d")

    assert len(publisher.alarms) == 1
    assert publisher.alarms[0]["value"] == 45 * 60


def test_a_new_gap_alarms_after_an_old_one(worker):
    influx, publisher = worker(interval=300)
    influx.series = _every(5, START, START + timedelta(hours=10)) + _every(
        5, START + timedelta(hours=10, minutes=45), START + timedelta(hours=24)
    )
    tasks.check_completeness("d")

    influx.series = influx.series + _every(5, START + timedelta(hours=25), START + timedelta(hours=26))
    tasks.check_completeness("d")

    assert len(publisher.alarms) == 2


def test_the_gap_limit_scales_with_the_reading_interval(worker):
    influx, publisher = worker(interval=1800)
    # A 2.5 h hole at a 30 min interval is only 5 intervals: not a gap.
    influx.series = _every(30, START, START + timedelta(hours=10)) + _every(
        30, START + timedelta(hours=12, minutes=30), START + timedelta(hours=24)
    )

    tasks.check_completeness("d")

    assert publisher.alarms == []


def test_a_low_ratio_alarms_once_while_it_stays_low(worker):
    influx, publisher = worker(interval=300)
    # Half the expected readings, evenly spread, so no single gap.
    influx.series = _every(10, START, START + timedelta(hours=24))

    for _ in range(24):
        tasks.check_completeness("d")

    assert len(publisher.alarms) == 1
    assert publisher.alarms[0]["value"] < 0.8
    assert publisher.alarms[0]["window_seconds"] == 24 * 3600


def test_only_the_part_of_a_gap_that_absence_reported_is_left_out(worker):
    raised = [START + timedelta(hours=10, minutes=16)]
    # The device's other channels are back after 20 minutes, and this one after 2 hours.
    others = [START + timedelta(hours=10, minutes=20)]
    for absences, other_readings, alarms in (([], [], 1), (raised, [], 0), (raised, others, 1)):
        influx, publisher = worker(interval=300, absence=900)
        influx.absences, influx.other_readings = absences, other_readings
        influx.series = _every(5, START, START + timedelta(hours=10)) + _every(
            5, START + timedelta(hours=12), START + timedelta(hours=24)
        )

        tasks.check_completeness("d")

        assert len(publisher.alarms) == alarms


def test_an_absence_from_before_the_window_counts_while_the_device_stays_silent(worker):
    # The channel reports during the last 12 h of the window only.
    for other_readings, alarms in (([], 0), ([START - timedelta(hours=1)], 1)):
        influx, publisher = worker(interval=300, absence=900)
        influx.absences = [START - timedelta(hours=5)]
        influx.other_readings = other_readings
        influx.series = _every(5, START + timedelta(hours=12), START + timedelta(hours=24))

        tasks.check_completeness("d")

        assert len(publisher.alarms) == alarms


def test_an_absence_of_an_earlier_device_with_the_same_node_number_hides_nothing(worker):
    influx, publisher = worker(interval=300, absence=900)
    influx.absences = [START - timedelta(hours=5)]
    worker.registry.registered_at = START - timedelta(hours=1)
    influx.series = _every(5, START + timedelta(hours=12), START + timedelta(hours=24))

    tasks.check_completeness("d")

    assert len(publisher.alarms) == 1


def test_an_alarm_that_could_not_be_published_is_raised_by_the_next_scan(worker):
    gaps = _every(5, START, START + timedelta(hours=10)) + _every(
        5, START + timedelta(hours=10, minutes=45), START + timedelta(hours=24)
    )
    low_ratio = _every(10, START, START + timedelta(hours=24))
    for series in (gaps, low_ratio):
        influx, publisher = worker(interval=300)
        influx.series = series

        publisher.is_down = True
        with pytest.raises(RuntimeError):
            tasks.check_completeness("d")
        publisher.is_down = False
        tasks.check_completeness("d")
        tasks.check_completeness("d")

        assert len(publisher.alarms) == 1


def test_a_low_ratio_alarms_again_once_its_rule_is_raised_to_critical(worker):
    influx, publisher = worker(interval=300)
    influx.series = _every(10, START, START + timedelta(hours=24))

    for severity in ("warning", "critical", "critical"):
        worker.registry.rules[0]["severity"] = severity
        tasks.check_completeness("d")

    assert [alarm["severity"] for alarm in publisher.alarms] == ["warning", "critical"]


def test_a_rule_created_again_alarms_again(worker):
    influx, publisher = worker(interval=300)
    influx.series = _every(10, START, START + timedelta(hours=24))
    tasks.check_completeness("d")

    worker.registry.rules[0]["id"] = "c2"
    tasks.check_completeness("d")

    assert [alarm["rule_id"] for alarm in publisher.alarms] == ["c", "c2"]


def test_a_shorter_silence_rule_than_the_reading_interval_does_not_hide_missing_readings(worker):
    influx, publisher = worker(interval=300, absence=60)
    influx.absences = [t + timedelta(minutes=2) for t, _ in _every(10, START, START + timedelta(hours=24))]
    # Half the expected readings: every 10 min hole outlasts the silence rule, but not 3 intervals.
    influx.series = _every(10, START, START + timedelta(hours=24))

    tasks.check_completeness("d")

    assert [alarm["value"] < 0.8 for alarm in publisher.alarms] == [True]


def test_a_gap_seen_while_paused_does_not_alarm_once_resumed(worker):
    influx, publisher = worker(interval=300)
    influx.series = _every(5, START, START + timedelta(hours=10)) + _every(
        5, START + timedelta(hours=10, minutes=45), START + timedelta(hours=24)
    )
    [rule] = worker.registry.rules

    for enabled in (False, True):
        rule["is_enabled"] = enabled
        tasks.check_completeness("d")

    assert publisher.alarms == []


def test_a_channel_without_a_rule_raises_nothing(worker):
    influx, publisher = worker(interval=300)
    worker.registry.rules.clear()
    influx.series = _every(10, START, START + timedelta(hours=24))

    tasks.check_completeness("d")

    assert publisher.alarms == []


def test_a_silent_channel_is_left_to_absence(worker, monkeypatch):
    influx, publisher = worker(interval=300)
    influx.series = _every(5, START, START + timedelta(hours=10))
    monkeypatch.setattr(tasks, "_utcnow", lambda: START + timedelta(hours=24))

    tasks.check_completeness("d")

    assert publisher.alarms == []


def test_the_ratio_is_not_applied_to_slow_devices(worker):
    influx, publisher = worker(interval=7200)
    # 9 of 12 readings, spread out, so no gap over 6 intervals either.
    influx.series = [
        (START + timedelta(hours=h), 1.0) for h in range(0, 24, 2) if h not in (4, 12, 18)
    ]

    tasks.check_completeness("d")

    assert publisher.alarms == []


def test_an_outage_absence_reported_does_not_lower_the_ratio(worker):
    influx, publisher = worker(interval=300, absence=900)
    # Silent 8 h: 67% of the day, but absence already covered those hours.
    influx.absences = [START + timedelta(hours=10, minutes=16)]
    influx.series = _every(5, START, START + timedelta(hours=10)) + _every(
        5, START + timedelta(hours=18), START + timedelta(hours=24)
    )

    tasks.check_completeness("d")

    assert publisher.alarms == []


def test_a_check_fetches_its_own_device_and_shares_the_variants(monkeypatch):
    """A scan queues one check per device: none may list every device."""
    registry = FakeRegistry(60, None)
    influx = FakeInflux()
    influx.series = _every(1, START, START + timedelta(hours=1))
    monkeypatch.setattr(tasks, "_utcnow", lambda: influx.series[-1][0] + timedelta(minutes=1))
    monkeypatch.setattr(tasks, "get_registry_client", lambda: registry)
    monkeypatch.setattr(tasks, "get_influx_io", lambda: influx)
    monkeypatch.setattr(tasks, "get_alarm_publisher", lambda: FakePublisher())
    monkeypatch.setattr(tasks, "get_alarm_memory", lambda: FakeMemory())

    tasks.check_completeness("d")
    tasks.check_completeness("d")

    assert "devices" not in registry.calls
    assert registry.calls.count("telemetry_variants") == 1
    assert tasks.check_completeness("gone") == {"status": "device_not_found"}
