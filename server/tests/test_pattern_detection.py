"""flat_value and range on each reading, the hold before an alarm is sent, and the consumer around them."""
import json
from unittest.mock import MagicMock

import pytest
import redis

from mesh_things.detectors import REPLAY_HOLD_SECONDS
from pipeline.pattern_detection import PatternDetector, channel_key, new_state, observations_from_event
from pipeline.pattern_detection_consumer import RELEASE_KEY, STATE_KEY, PatternDetectionConsumer

MESH, DEVICE = "m", 7
TEMPERATURE = "environment_metrics.temperature"
HOUR = 3600
NOW_MS = 1_800_000_000_000


def _obs(value, time, channel=TEMPERATURE):
    return {"mesh_id": MESH, "device_id": DEVICE, "channel": channel, "value": value, "time": time}


def _range_config(valid_min=0.0, valid_max=40.0, interval=None):
    config = {f"{MESH}:{DEVICE}:{TEMPERATURE}": {"enabled_detectors": ["range"], "valid_min": valid_min, "valid_max": valid_max}}
    if interval:
        config[f"{MESH}:{DEVICE}"] = {"reading_interval_seconds": interval}
    return config


def _flat_config():
    return {TEMPERATURE: {"default_enabled_detectors": ["flat_value"]}}


def _run(detector, values, start=1_790_000_000.0, step=600.0, now_step_ms=60_000):
    """Observe one reading per `step` seconds, a minute apart in processing time; returns the state."""
    state = new_state()
    for i, value in enumerate(values):
        assert detector.observe(_obs(value, start + i * step), state, NOW_MS + i * now_step_ms) == []
    return state


class TestRange:
    def test_three_readings_in_a_row_outside_the_range_hold_one_alarm(self):
        state = _run(PatternDetector(_range_config()), [20.0, 50.0, 51.0, 52.0, 53.0])

        [alarm] = state["pending"]
        assert (alarm["detector"], alarm["value"], alarm["source"]) == ("range", 52.0, "stream")
        assert "3 readings in a row outside the configured range [0.0, 40.0]" in alarm["message"]
        assert state["release_at"] is not None

    def test_a_slow_device_needs_two_readings(self):
        state = _run(PatternDetector(_range_config(interval=3600)), [50.0, 51.0])

        assert [alarm["detector"] for alarm in state["pending"]] == ["range"]

    def test_a_reading_back_in_range_resets_the_streak(self):
        state = _run(PatternDetector(_range_config()), [50.0, 51.0, 20.0, 52.0, 53.0])

        assert state["pending"] == []
        assert state["range_streak"] == 2

    def test_range_off_for_the_channel_raises_nothing(self):
        config = _range_config()
        config[f"{MESH}:{DEVICE}:{TEMPERATURE}"]["enabled_detectors"] = []

        assert _run(PatternDetector(config), [50.0] * 5)["pending"] == []


class TestFlatValue:
    def test_one_value_for_the_flat_span_holds_one_alarm(self):
        readings = [21.0] * 76  # every 10 minutes for 12.5 hours
        state = _run(PatternDetector(_flat_config()), readings, now_step_ms=60_000)

        [alarm] = state["pending"]
        assert alarm["detector"] == "flat_value"
        assert alarm["message"].startswith("Value flat at 21.0 for 12.0h")

    def test_a_short_flat_stretch_raises_nothing(self):
        assert _run(PatternDetector(_flat_config()), [21.0] * 10)["pending"] == []

    def test_an_older_reading_does_not_raise_the_alarm_of_the_stretch(self):
        # The stretch builds up with the detector off, so nothing was raised yet when it is turned on.
        state = _run(PatternDetector({}), [21.0] * 76)

        PatternDetector(_flat_config()).observe(_obs(5.0, 1_790_000_000.0), state, NOW_MS + 77 * 60_000)

        assert state["pending"] == []


class TestHoldAndRepeat:
    def test_release_sends_the_held_alarms_and_clears_the_hold(self):
        state = _run(PatternDetector(_range_config()), [50.0, 51.0, 52.0])

        [alarm] = PatternDetector.release(state)

        assert "replay" not in alarm
        assert (state["pending"], state["release_at"]) == ([], None)

    def test_the_hold_lasts_the_replay_hold(self):
        detector, state = PatternDetector(_range_config()), new_state()
        for i, value in enumerate([50.0, 51.0, 52.0]):
            detector.observe(_obs(value, 1_790_000_000.0 + i * 600.0), state, NOW_MS + i * 60_000)

        assert state["release_at"] == NOW_MS + 2 * 60_000 + int(REPLAY_HOLD_SECONDS * 1000)

    def test_a_burst_of_readings_sends_held_alarms_at_once_marked_replay(self):
        detector, state = PatternDetector(_range_config()), new_state()
        sent = []
        for i, value in enumerate([50.0] * 10):
            # Ten readings within a second of processing time: a replayed history.
            sent += detector.observe(_obs(value, 1_790_000_000.0 + i * 600.0), state, NOW_MS + i * 100)

        assert sent and all(alarm["replay"] for alarm in sent)
        assert state["pending"] == []

    def test_a_condition_still_holding_after_the_repeat_interval_alarms_again_as_a_repeat(self):
        detector, state = PatternDetector(_range_config()), new_state()
        for i in range(12):  # out of range every 10 minutes for two hours
            detector.observe(_obs(50.0, 1_790_000_000.0 + i * 600.0), state, NOW_MS + i * 60_000)

        alarms = PatternDetector.release(state)
        assert [alarm.get("repeat", False) for alarm in alarms] == [False, True]

    def test_an_alarm_carries_the_readings_own_time(self):
        state = _run(PatternDetector(_range_config()), [50.0, 51.0, 52.0], start=1_790_000_000.0)

        assert state["pending"][0]["triggered_at"].startswith("2026-09-21T")


class TestObservations:
    def test_backfilled_history_is_not_checked(self):
        event = {"mesh_id": MESH, "node_id": DEVICE, "rx_time": 1_790_000_000, "backfill": True,
                 "payload_kind": "telemetry:environment_metrics", "payload": {"environment_metrics": {"temperature": 50.0}}}

        assert observations_from_event(event) == []

    def test_every_numeric_channel_is_an_observation_keyed_by_mesh_device_and_channel(self):
        event = {"mesh_id": MESH, "node_id": DEVICE, "rx_time": 1_790_000_000,
                 "payload_kind": "telemetry:environment_metrics",
                 "payload": {"environment_metrics": {"temperature": 21.0, "relative_humidity": 40}}}

        observations = observations_from_event(event)

        assert {channel_key(obs) for obs in observations} == {
            f"{MESH}:{DEVICE}:environment_metrics.temperature",
            f"{MESH}:{DEVICE}:environment_metrics.relative_humidity",
        }


class FakeStore:
    """The hash and sorted set commands the consumer uses, in memory."""

    def __init__(self):
        self.hash, self.zset = {}, {}

    def hget(self, name, key):
        return self.hash.get(key)

    def hset(self, name, key, value):
        self.hash[key] = value

    def zadd(self, name, mapping):
        self.zset.update(mapping)

    def zrem(self, name, key):
        self.zset.pop(key, None)

    def zrangebyscore(self, name, low, high):
        return [key for key, score in self.zset.items() if low <= score <= high]

    def pipeline(self, transaction=True):
        return FakePipeline(self)


class FakePipeline:
    """Queues commands and applies them all on execute, like a MULTI/EXEC transaction."""

    def __init__(self, store):
        self.store, self.commands = store, []

    def __getattr__(self, name):
        return lambda *args: self.commands.append((name, args))

    def execute(self):
        for name, args in self.commands:
            getattr(self.store, name)(*args)


def _consumer(store=None) -> PatternDetectionConsumer:
    consumer = object.__new__(PatternDetectionConsumer)
    consumer.store = store or FakeStore()
    consumer.config = _range_config()
    consumer.detector = PatternDetector(consumer.config)
    consumer.alarms_topic = "mesh.telemetry.alarms.v1"
    consumer.producer = MagicMock()
    consumer.data_consumer = MagicMock()
    return consumer


def _records(values, first_offset=0):
    return {"tp": [
        MagicMock(topic="mesh.telemetry.decoded.v1", partition=0, offset=first_offset + i,
                  value=json.dumps({"mesh_id": MESH, "node_id": DEVICE, "rx_time": 1_790_000_000 + (first_offset + i) * 600,
                                    "payload_kind": "telemetry:environment_metrics",
                                    "payload": {"environment_metrics": {"temperature": v}}}).encode())
        for i, v in enumerate(values)
    ]}


class TestConsumer:
    def test_an_alarm_is_held_then_sent_once_its_release_time_comes(self):
        consumer = _consumer()

        consumer.process_batch(_records([50.0, 51.0, 52.0]), now_ms=NOW_MS)
        consumer.producer.send.assert_not_called()
        assert list(consumer.store.zset) == [f"{MESH}:{DEVICE}:{TEMPERATURE}"]

        consumer.release_due(NOW_MS + int(REPLAY_HOLD_SECONDS * 1000))

        consumer.producer.send.assert_called_once()
        assert consumer.store.zset == {}
        assert json.loads(consumer.store.hash[f"{MESH}:{DEVICE}:{TEMPERATURE}"])["pending"] == []

    def test_state_and_held_alarms_survive_a_restart(self):
        store = FakeStore()
        _consumer(store).process_batch(_records([50.0, 51.0, 52.0]), now_ms=NOW_MS)

        restarted = _consumer(store)
        restarted.release_due(NOW_MS + 10_000)

        restarted.producer.send.assert_called_once()

    def test_a_failed_send_keeps_the_alarm_held_and_the_batch_uncommitted(self):
        consumer = _consumer()
        consumer.process_batch(_records([50.0, 51.0, 52.0]), now_ms=NOW_MS)
        consumer.producer.send.return_value.get.side_effect = TimeoutError("kafka down")

        with pytest.raises(TimeoutError):
            consumer.process_batch(_records([20.0]), now_ms=NOW_MS + 10_000)

        assert list(consumer.store.zset) == [f"{MESH}:{DEVICE}:{TEMPERATURE}"]
        assert consumer.data_consumer.commit.call_count == 1  # the first batch only

    def test_readings_delivered_again_after_a_crash_are_not_counted_twice(self):
        store = FakeStore()
        _consumer(store).process_batch(_records([50.0, 51.0]), now_ms=NOW_MS)

        # Not committed before the crash, so the same two readings come again.
        restarted = _consumer(store)
        restarted.process_batch(_records([50.0, 51.0]), now_ms=NOW_MS + 60_000)

        state = json.loads(store.hash[f"{MESH}:{DEVICE}:{TEMPERATURE}"])
        assert (state["range_streak"], state["pending"]) == (2, [])

    def test_alarms_already_due_are_sent_before_a_burst_can_mark_them_a_replay(self):
        store = FakeStore()
        _consumer(store).process_batch(_records([50.0, 51.0, 52.0]), now_ms=NOW_MS)

        # Back after the hold ended, with a backlog of readings arriving all at once.
        restarted = _consumer(store)
        restarted.process_batch(_records([20.0] * 10, first_offset=3), now_ms=NOW_MS + 60_000)

        [alarm] = [c.kwargs["value"] for c in restarted.producer.send.call_args_list]
        assert alarm["detector"] == "range" and "replay" not in alarm

    def test_a_state_and_its_release_time_are_saved_together_or_not_at_all(self):
        store = FakeStore()
        consumer = _consumer(store)
        consumer.process_batch(_records([50.0, 51.0]), now_ms=NOW_MS)
        saved = dict(store.hash)

        # The connection drops before the transaction holding the third reading's alarm runs.
        store.pipeline = lambda transaction=True: MagicMock(execute=MagicMock(side_effect=redis.ConnectionError("down")))
        with pytest.raises(redis.ConnectionError):
            consumer.process_batch(_records([52.0], first_offset=2), now_ms=NOW_MS + 60_000)
        assert (store.hash, store.zset) == (saved, {})

        # Redelivered after the restart, the reading is checked again and its alarm is held for release.
        del store.pipeline
        _consumer(store).process_batch(_records([52.0], first_offset=2), now_ms=NOW_MS + 120_000)
        assert list(store.zset) == [f"{MESH}:{DEVICE}:{TEMPERATURE}"]

    def test_redis_being_away_leaves_the_batch_uncommitted_instead_of_skipping_it(self):
        consumer = _consumer()
        consumer.store.hget = MagicMock(side_effect=redis.ConnectionError("redis down"))

        with pytest.raises(redis.ConnectionError):
            consumer.process_batch(_records([50.0]), now_ms=NOW_MS)

        consumer.data_consumer.commit.assert_not_called()

    def test_the_state_is_kept_under_each_channels_key(self):
        consumer = _consumer()

        consumer.process_batch(_records([20.0]), now_ms=NOW_MS)

        assert set(consumer.store.hash) == {f"{MESH}:{DEVICE}:{TEMPERATURE}"}
        assert STATE_KEY and RELEASE_KEY
