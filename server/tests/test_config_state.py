"""The gateway config shared by the decode consumer and the bridge, and replaying compacted topics."""
import json
from unittest.mock import MagicMock, patch

import pytest
from kafka import TopicPartition

from pipeline.config_state import apply_config_event, replay_consumer, replay_to_end


def _value(**event) -> bytes:
    return json.dumps(event).encode()


def test_a_gateway_upsert_keeps_its_key_mesh_and_source():
    gateways = {}

    apply_config_event(
        gateways, set(), False, _value(key="!aabbccdd", op="upsert", psk_b64="AQ==", mesh_id="m", source_id="s")
    )

    assert gateways == {
        "!aabbccdd": {"psk_b64": "AQ==", "mesh_id": "m", "source_id": "s", "protocol": "2.7"}
    }


def test_a_gateway_upsert_keeps_its_mesh_protocol():
    gateways = {}

    apply_config_event(gateways, set(), False, _value(key="!aabbccdd", op="upsert", mesh_id="m", protocol="2.8"))

    assert gateways["!aabbccdd"]["protocol"] == "2.8"


def test_an_upsert_from_before_protocols_decodes_with_the_canonical_one():
    gateways = {}

    apply_config_event(gateways, set(), False, _value(key="!aabbccdd", op="upsert", psk_b64="AQ==", mesh_id="m"))

    assert gateways["!aabbccdd"]["protocol"] == "2.7"


def test_an_upsert_from_before_sources_reads_as_the_own_topic():
    gateways = {}

    apply_config_event(gateways, set(), False, _value(key="!aabbccdd", op="upsert", psk_b64="AQ==", mesh_id="m"))

    assert gateways["!aabbccdd"]["source_id"] is None


def test_deletes_are_tombstones_on_both_topics():
    gateways, rejected = {"!aabbccdd": {}}, {"m:1"}

    apply_config_event(gateways, rejected, False, _value(key="!aabbccdd", op="delete"))
    apply_config_event(gateways, rejected, True, _value(key="m:1", op="delete"))

    assert gateways == {} and rejected == set()


def test_a_rejection_is_added_to_the_set():
    rejected = set()

    apply_config_event({}, rejected, True, _value(key="m:1", op="upsert"))

    assert rejected == {"m:1"}


class _FakeConsumer:
    """Two partitions, each holding records up to the offset in `end`."""

    def __init__(self, end: dict):
        self._end = end
        self._position = {tp: 0 for tp in end}

    def assignment(self):
        return set(self._end)

    def end_offsets(self, partitions):
        return dict(self._end)

    def position(self, tp):
        return self._position[tp]

    def poll(self, timeout_ms):
        batch = {}
        for tp, end in self._end.items():
            if self._position[tp] < end:
                batch[tp] = [MagicMock(value=_value(key=f"!{tp}{self._position[tp]}", op="upsert"))]
                self._position[tp] += 1
        return batch


def test_replay_reads_every_partition_to_its_end_before_returning():
    seen = []

    read = replay_to_end(_FakeConsumer({"a": 3, "b": 1}), seen.append)

    assert read == 4 and len(seen) == 4


def test_a_bad_record_does_not_stop_the_replay():
    def explode(record):
        raise ValueError("bad")

    assert replay_to_end(_FakeConsumer({"a": 2}), explode) == 2


def test_replay_consumer_assigns_every_partition_of_every_topic_from_the_start():
    with patch("pipeline.config_state.KafkaConsumer") as kafka:
        consumer = kafka.return_value
        consumer.partitions_for_topic.side_effect = lambda topic: {"keys": {0}, "rejections": {0, 1}}[topic]

        replay_consumer("kafka:9092", "keys", "rejections")

    kafka.assert_called_once_with(bootstrap_servers="kafka:9092", group_id=None, enable_auto_commit=False)
    partitions = [TopicPartition("keys", 0), TopicPartition("rejections", 0), TopicPartition("rejections", 1)]
    consumer.assign.assert_called_once_with(partitions)
    consumer.seek_to_beginning.assert_called_once_with(*partitions)


def test_replay_consumer_refuses_a_topic_without_partitions():
    with patch("pipeline.config_state.KafkaConsumer") as kafka:
        kafka.return_value.partitions_for_topic.side_effect = lambda topic: {"keys": {0}}.get(topic)

        with pytest.raises(RuntimeError, match="rejections"):
            replay_consumer("kafka:9092", "keys", "rejections")
