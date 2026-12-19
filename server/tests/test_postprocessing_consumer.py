"""The postprocessing consumer: plans from config, joins kept across packets and restarts, commits after publishing."""
import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest
import redis

from common.postprocessing import ResolvedPlan, ResolvedStep
from common.postprocessing.stream import device_key
from pipeline.postprocessing_consumer import JOIN_STATE_KEY, PostprocessingConsumer

MESH_ID = "11111111-2222-3333-4444-555555555555"
NODE_ID = 431637602
RX_TIME = 1790000000


class FakeStore:
    """The three hash commands the consumer uses, kept in memory like Redis would across restarts."""

    def __init__(self):
        self.hashes = {}

    def hget(self, name, key):
        return self.hashes.get(name, {}).get(key)

    def hset(self, name, key=None, value=None, mapping=None):
        values = self.hashes.setdefault(name, {})
        values.update(mapping or {key: value})

    def hdel(self, name, *keys):
        for key in keys:
            self.hashes.get(name, {}).pop(key, None)


def _dew_point_plan() -> ResolvedPlan:
    return ResolvedPlan(
        id="pp-dew",
        blueprint_id="bp-dew",
        blueprint_version=1,
        tolerance_seconds=30.0,
        steps=(
            ResolvedStep(
                key="dew",
                function_name="dew_point",
                inputs={
                    "temperature": "environment_metrics.temperature",
                    "relative_humidity": "environment_metrics.relative_humidity",
                },
                outputs={"dew_point": "derived.dew_point"},
            ),
        ),
    )


def _config_record(op="upsert"):
    event = {
        "kind": "postprocessing_plans",
        "key": device_key(MESH_ID, NODE_ID),
        "plans": [_dew_point_plan().to_dict()],
        "op": op,
    }
    return MagicMock(value=json.dumps(event).encode())


def _decoded(payload, node_id=NODE_ID):
    return {
        "mesh_id": MESH_ID,
        "node_id": node_id,
        "packet_id": 1,
        "rx_time": RX_TIME,
        "payload_kind": "telemetry:environment_metrics",
        "payload": {"environment_metrics": payload},
    }


def _consumer(store=None) -> PostprocessingConsumer:
    consumer = object.__new__(PostprocessingConsumer)
    consumer.store = store or FakeStore()
    consumer.configs, consumer._parsed, consumer._reported = {}, {}, set()
    consumer.derived_topic = "mesh.telemetry.derived.v1"
    consumer.producer = MagicMock()
    consumer.data_consumer = MagicMock()
    consumer.config_consumer = MagicMock()
    consumer.apply_config_record(_config_record())
    return consumer


def _records(*payloads):
    return {"tp": [MagicMock(value=json.dumps(_decoded(p)).encode()) for p in payloads]}


def _published(consumer):
    return [c.kwargs["value"] for c in consumer.producer.send.call_args_list]


def test_a_device_without_plans_derives_nothing_and_keeps_no_state():
    consumer = _consumer()

    assert consumer.process(_decoded({"temperature": 20.0}, node_id=1), {}) == []
    assert consumer.store.hashes.get(JOIN_STATE_KEY, {}) == {}


def test_inputs_from_separate_packets_join_into_one_derived_event():
    consumer = _consumer()
    staged = {}

    assert consumer.process(_decoded({"temperature": 20.0}), staged) == []
    [derived] = consumer.process(_decoded({"relative_humidity": 50.0}), staged)

    assert derived["payload"]["derived"]["dew_point"] == pytest.approx(9.26, abs=0.05)
    assert derived["postprocessing_id"] == "pp-dew"


def test_a_join_survives_a_restart_through_the_store():
    store = FakeStore()
    _consumer(store).process_batch(_records({"temperature": 20.0}))

    restarted = _consumer(store)
    restarted.process_batch(_records({"relative_humidity": 50.0}))

    [derived] = _published(restarted)
    assert derived["payload"]["derived"]["dew_point"] == pytest.approx(9.26, abs=0.05)


def test_a_failed_publish_keeps_the_join_for_the_replay():
    """The humidity completes the row, but the row is not published: the replay must complete it again."""
    store = FakeStore()
    _consumer(store).process_batch(_records({"temperature": 20.0}))
    failing = _consumer(store)
    failing.producer.send.return_value.get.side_effect = TimeoutError("kafka down")

    with pytest.raises(TimeoutError):
        failing.process_batch(_records({"relative_humidity": 50.0}))

    restarted = _consumer(store)
    restarted.process_batch(_records({"relative_humidity": 50.0}))
    [derived] = _published(restarted)
    assert derived["payload"]["derived"]["dew_point"] == pytest.approx(9.26, abs=0.05)


def test_deleting_a_devices_plans_drops_its_join_state():
    consumer = _consumer()
    consumer.process_batch(_records({"temperature": 20.0}))

    consumer.apply_config_record(_config_record(op="delete"))

    assert consumer.store.hashes[JOIN_STATE_KEY] == {}
    assert consumer.process(_decoded({"relative_humidity": 50.0}), {}) == []


def test_a_delete_that_cannot_drop_the_state_restarts_the_consumer():
    """Skipping it would leave the old join state for the same plans to pick up if they come back."""
    consumer = _consumer()
    consumer.store.hdel = MagicMock(side_effect=redis.ConnectionError("redis down"))
    # A second poll ends the loop, in case the delete is skipped.
    consumer.config_consumer.poll.side_effect = [{"tp": [_config_record(op="delete")]}, RuntimeError("polled again")]

    with pytest.raises(redis.ConnectionError):
        asyncio.run(consumer.consume_config())


def test_a_batch_commits_only_after_every_derived_event_is_acknowledged():
    consumer = _consumer()
    consumer.process_batch(_records({"temperature": 20.0}, {"relative_humidity": 50.0}))

    consumer.producer.send.assert_called_once()
    consumer.producer.send.return_value.get.assert_called_once()
    consumer.data_consumer.commit.assert_called_once()


def test_a_failed_publish_leaves_the_batch_uncommitted():
    consumer = _consumer()
    consumer.producer.send.return_value.get.side_effect = TimeoutError("kafka down")
    with pytest.raises(TimeoutError):
        consumer.process_batch(_records({"temperature": 20.0}, {"relative_humidity": 50.0}))

    consumer.data_consumer.commit.assert_not_called()


def test_redis_being_away_leaves_the_batch_uncommitted_instead_of_skipping_it():
    consumer = _consumer()
    consumer.store.hget = MagicMock(side_effect=redis.ConnectionError("redis down"))
    records = [MagicMock(value=json.dumps(_decoded({"temperature": 20.0})).encode())]

    with pytest.raises(redis.ConnectionError):
        consumer.process_batch({"tp": records})

    consumer.data_consumer.commit.assert_not_called()


def test_a_message_that_cannot_be_processed_is_skipped():
    consumer = _consumer()
    records = [MagicMock(value=b"not json")]

    consumer.process_batch({"tp": records})

    consumer.producer.send.assert_not_called()
    consumer.data_consumer.commit.assert_called_once()


def _replay(consumer, records):
    with patch("pipeline.postprocessing_consumer.replay_to_end", side_effect=lambda _, apply: [apply(r) for r in records]):
        consumer.replay_config()


def test_a_replay_passing_an_undone_delete_keeps_the_join_state():
    """A compacted topic still holds older events until compaction runs."""
    store = FakeStore()
    _consumer(store).process_batch(_records({"temperature": 20.0}))
    restarted = _consumer(store)
    restarted.configs = {}

    _replay(restarted, [_config_record(op="delete"), _config_record()])

    [derived] = restarted.process(_decoded({"relative_humidity": 50.0}), {})
    assert derived["payload"]["derived"]["dew_point"] == pytest.approx(9.26, abs=0.05)


def test_a_replay_ending_in_a_delete_drops_the_join_state():
    store = FakeStore()
    _consumer(store).process_batch(_records({"temperature": 20.0}))
    restarted = _consumer(store)
    restarted.configs = {}

    _replay(restarted, [_config_record(), _config_record(op="delete")])

    assert store.hashes[JOIN_STATE_KEY] == {}
