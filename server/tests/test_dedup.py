"""Later copies of a packet are marked once, published anyway, and skipped by what stores readings."""
import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import redis
from kafka import TopicPartition

from common.dedup import DUPLICATE, PacketDedup, is_duplicate, packet_key
from mesh_things import streams as stream_names
from mesh_things.protocols.v2_7 import mesh_pb2, mqtt_pb2, telemetry_pb2
from pipeline.decode_consumer import DecodeConsumer
from pipeline.sink_dispatcher import SinkRouting, dispatch_batch
from writer.point_builders import get_points

MESH = "11111111-2222-3333-4444-555555555555"
OTHER_MESH = "99999999-2222-3333-4444-555555555555"
GATEWAYS = ("!aabbccdd", "!11223344", "!55667788")
RAW_TOPIC = "mesh.telemetry.raw.v1"


class FakeRedis:
    """SET NX EX (with GET, as in Redis 7) and GET, with a clock the test moves."""

    def __init__(self):
        self.values, self.expiry, self.now = {}, {}, 0.0

    def _alive(self, key):
        if key in self.expiry and self.expiry[key] <= self.now:
            self.values.pop(key, None)
            self.expiry.pop(key, None)
        return key in self.values

    def set(self, key, value, nx=False, ex=None, get=False):
        previous = self.values[key] if self._alive(key) else None
        if nx and previous is not None:
            return previous if get else None
        self.values[key] = value
        if ex:
            self.expiry[key] = self.now + ex
        return previous if get else True

    def get(self, key):
        return self.values.get(key) if self._alive(key) else None

    def delete(self, key):
        self.expiry.pop(key, None)
        return 1 if self.values.pop(key, None) is not None else 0


def _event(packet_id=1, node_id=7, mesh_id=MESH, **fields):
    return {"mesh_id": mesh_id, "node_id": node_id, "packet_id": packet_id, **fields}


class TestPacketDedup:
    def test_the_first_copy_is_not_marked_and_a_later_one_is(self):
        dedup = PacketDedup(FakeRedis(), ttl_seconds=60)
        first, second = _event(), _event(gateway_id=2)

        assert dedup.mark(first, f"{RAW_TOPIC}:0:10") is False
        assert dedup.mark(second, f"{RAW_TOPIC}:0:11") is True

        assert not is_duplicate(first)
        assert second[DUPLICATE] is True

    def test_the_same_record_read_again_after_a_crash_is_still_the_first_copy(self):
        dedup = PacketDedup(FakeRedis(), ttl_seconds=60)
        dedup.mark(_event(), f"{RAW_TOPIC}:0:10")

        replayed = _event()
        assert dedup.mark(replayed, f"{RAW_TOPIC}:0:10") is False
        assert not is_duplicate(replayed)

    def test_another_packet_node_or_mesh_is_a_different_reading(self):
        dedup = PacketDedup(FakeRedis(), ttl_seconds=60)
        dedup.mark(_event(), f"{RAW_TOPIC}:0:10")

        for offset, other in enumerate(
            (_event(packet_id=2), _event(node_id=8), _event(mesh_id=OTHER_MESH)), start=11
        ):
            assert dedup.mark(other, f"{RAW_TOPIC}:0:{offset}") is False

    def test_a_copy_after_the_window_counts_as_new(self):
        store = FakeRedis()
        dedup = PacketDedup(store, ttl_seconds=60)
        dedup.mark(_event(), f"{RAW_TOPIC}:0:10")

        store.now = 61
        assert dedup.mark(_event(), f"{RAW_TOPIC}:0:99") is False

    def test_a_packet_without_an_id_is_never_marked(self):
        dedup = PacketDedup(FakeRedis(), ttl_seconds=60)

        assert dedup.mark(_event(packet_id=0), f"{RAW_TOPIC}:0:10") is False
        assert dedup.mark(_event(packet_id=0), f"{RAW_TOPIC}:0:11") is False
        assert packet_key(_event(packet_id=None)) is None

    def test_a_packet_outside_any_mesh_is_scoped_to_its_channel(self):
        assert packet_key(_event(mesh_id=None, channel_id="LongFast")).endswith("channel:LongFast:7:1")
        assert packet_key(_event(mesh_id=None, channel_id="A")) != packet_key(_event(mesh_id=None, channel_id="B"))

    def test_after_an_expiry_the_next_copy_claims_the_key_and_the_one_after_is_marked(self):
        store = FakeRedis()
        dedup = PacketDedup(store, ttl_seconds=60)
        dedup.mark(_event(), f"{RAW_TOPIC}:0:10")

        store.now = 61
        assert dedup.mark(_event(), f"{RAW_TOPIC}:0:20") is False
        assert dedup.mark(_event(), f"{RAW_TOPIC}:0:21") is True

    def test_the_claim_is_one_atomic_call(self):
        store = MagicMock()
        store.set.return_value = f"{RAW_TOPIC}:0:10"

        assert PacketDedup(store, ttl_seconds=60).mark(_event(), f"{RAW_TOPIC}:0:11") is True
        store.get.assert_not_called()

    def test_the_window_comes_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("DECODE_CONSUMER__DEDUP_TTL_SECONDS", "120")
        store = MagicMock()

        PacketDedup(store).mark(_event(), f"{RAW_TOPIC}:0:10")

        assert store.set.call_args.kwargs == {"nx": True, "ex": 120, "get": True}


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="needs a Redis, see docs/testing.md")
def test_against_a_real_redis():
    store = redis.Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    store.delete(packet_key(_event(packet_id=424242)))
    dedup = PacketDedup(store, ttl_seconds=60)

    assert dedup.mark(_event(packet_id=424242), f"{RAW_TOPIC}:0:10") is False
    assert dedup.mark(_event(packet_id=424242), f"{RAW_TOPIC}:0:10") is False
    assert dedup.mark(_event(packet_id=424242), f"{RAW_TOPIC}:0:11") is True
    assert 0 < store.ttl(packet_key(_event(packet_id=424242))) <= 60

    # Once the key expires, the next copy claims it and the one after is marked.
    store.pexpire(packet_key(_event(packet_id=424242)), 1)
    time.sleep(0.05)
    assert dedup.mark(_event(packet_id=424242), f"{RAW_TOPIC}:0:20") is False
    assert dedup.mark(_event(packet_id=424242), f"{RAW_TOPIC}:0:21") is True
    store.delete(packet_key(_event(packet_id=424242)))


# The decoder, with real packets as several gateways hear them.

def _raw(packet_id, node_id, gateway_id, battery=87):
    tel = telemetry_pb2.Telemetry()
    tel.device_metrics.battery_level = battery
    mp = mesh_pb2.MeshPacket(id=packet_id, rx_time=1_790_000_000)
    setattr(mp, "from", node_id)
    mp.decoded.CopyFrom(mesh_pb2.Data(portnum=67, payload=tel.SerializeToString()))
    se = mqtt_pb2.ServiceEnvelope(channel_id="LongFast", gateway_id=gateway_id)
    se.packet.CopyFrom(mp)
    return se.SerializeToString()


def _decoder(store):
    consumer = object.__new__(DecodeConsumer)
    consumer.raw_consumer = MagicMock()
    consumer.gateway_state = {gw: {"psk_b64": "", "mesh_id": MESH} for gw in GATEWAYS}
    consumer.rejected_nodes = set()
    consumer.dedup = PacketDedup(store, ttl_seconds=3600)
    consumer.published = []
    consumer._publish = lambda events: consumer.published.append(events)
    return consumer


def _records(*raws, first_offset=10):
    tp = TopicPartition(RAW_TOPIC, 0)
    return {tp: [
        SimpleNamespace(topic=RAW_TOPIC, partition=0, offset=first_offset + i, value=raw, timestamp=1_790_000_000_000)
        for i, raw in enumerate(raws)
    ]}


class TestDecoder:
    def test_one_packet_heard_by_three_gateways_is_published_three_times_and_marked_twice(self):
        consumer = _decoder(FakeRedis())

        consumer.decode_batch(_records(*(_raw(5, 7, gw) for gw in GATEWAYS)))

        decoded = [events["decoded"] for events in consumer.published]
        assert [is_duplicate(e) for e in decoded] == [False, True, True]
        assert [e["gateway_id"] for e in decoded] == [0xAABBCCDD, 0x11223344, 0x55667788]
        # Topology and the traffic statistics still get every reception.
        assert all("traffic" in events and "sighting" in events for events in consumer.published)
        assert not any(DUPLICATE in events["traffic"] for events in consumer.published)
        consumer.raw_consumer.commit.assert_called_once()

    def test_different_packets_from_one_node_are_all_kept(self):
        consumer = _decoder(FakeRedis())

        consumer.decode_batch(_records(_raw(5, 7, GATEWAYS[0]), _raw(6, 7, GATEWAYS[0], battery=86)))

        assert not any(is_duplicate(events["decoded"]) for events in consumer.published)

    def test_a_replay_after_a_crash_marks_the_same_copies_as_before(self):
        store = FakeRedis()
        batch = _records(_raw(5, 7, GATEWAYS[0]), _raw(5, 7, GATEWAYS[1]))
        _decoder(store).decode_batch(batch)

        # Not committed before the crash, so the restarted decoder reads both records again.
        restarted = _decoder(store)
        restarted.decode_batch(batch)

        assert [is_duplicate(events["decoded"]) for events in restarted.published] == [False, True]

    def test_a_copy_arriving_after_a_restart_is_still_marked(self):
        store = FakeRedis()
        _decoder(store).decode_batch(_records(_raw(5, 7, GATEWAYS[0])))

        restarted = _decoder(store)
        restarted.decode_batch(_records(_raw(5, 7, GATEWAYS[2]), first_offset=50))

        assert is_duplicate(restarted.published[0]["decoded"])

    def test_a_copy_that_failed_to_publish_does_not_keep_its_claim(self):
        # Its gateway is withdrawn before the retry, so the copy is refused then; the next
        # gateway's copy must be published as the first, not marked and acted on by nobody.
        store = FakeRedis()
        consumer = _decoder(store)
        batch = _records(_raw(5, 7, GATEWAYS[0]), _raw(5, 7, GATEWAYS[1]))

        def fail(events):
            raise RuntimeError("kafka down")

        consumer._publish = fail
        consumer.decode_batch(batch)
        consumer.raw_consumer.seek.assert_called_once()

        consumer._publish = lambda events: consumer.published.append(events)
        del consumer.gateway_state[GATEWAYS[0]]
        consumer.decode_batch(batch)

        assert [e["decoded"]["gateway_id"] for e in consumer.published] == [0x11223344]
        assert not is_duplicate(consumer.published[0]["decoded"])

    def test_a_copy_republished_after_a_failure_is_still_the_first(self):
        store = FakeRedis()
        consumer = _decoder(store)
        batch = _records(_raw(5, 7, GATEWAYS[0]), _raw(5, 7, GATEWAYS[1]))

        def fail(events):
            raise RuntimeError("kafka down")

        consumer._publish = fail
        consumer.decode_batch(batch)
        consumer._publish = lambda events: consumer.published.append(events)
        consumer.decode_batch(batch)

        assert [is_duplicate(events["decoded"]) for events in consumer.published] == [False, True]

    def test_redis_being_away_leaves_the_batch_uncommitted_and_unpublished(self):
        store = MagicMock()
        store.set.side_effect = redis.ConnectionError("redis down")
        consumer = _decoder(store)

        with pytest.raises(redis.ConnectionError):
            consumer.decode_batch(_records(_raw(5, 7, GATEWAYS[0])))

        assert consumer.published == []
        consumer.raw_consumer.commit.assert_not_called()


# What stores or acts on readings skips the marked copies.

def _decoded(duplicate=False):
    event = {
        "mesh_id": MESH, "node_id": 7, "packet_id": 5, "rx_time": 1_790_000_000, "gateway_id": 1,
        "payload_kind": "telemetry:environment_metrics",
        "payload": {"environment_metrics": {"temperature": 50.0, "relative_humidity": 40.0}},
    }
    if duplicate:
        event[DUPLICATE] = True
    return event


def test_influxdb_stores_the_first_copy_only():
    assert get_points(_decoded())
    assert get_points(_decoded(duplicate=True)) == []


def test_the_archive_keeps_the_first_copy_only():
    from writer.s3_writer import S3Writer

    writer = object.__new__(S3Writer)
    writer.archived = {f"{MESH}:7"}

    assert writer.archives(_decoded())
    assert not writer.archives(_decoded(duplicate=True))


def test_sinks_get_the_first_copy_only(monkeypatch):
    monkeypatch.setenv("MQTT_CONNECTORS__NAMESPACE", "ns")
    sink = "aaaaaaaa-0000-0000-0000-000000000000"
    routing = SinkRouting()
    routing.apply({"kind": "sink", "key": f"sink:{sink}", "sink_id": sink, "streams": ["decoded"], "op": "upsert"})
    routing.apply({"kind": "mesh_sinks", "key": f"mesh:{MESH}", "mesh_id": MESH, "sinks": [f"sink:{sink}"], "op": "upsert"})
    tp = TopicPartition("mesh.telemetry.decoded.v1", 0)
    messages = {tp: [
        SimpleNamespace(offset=i, value=json.dumps(e).encode()) for i, e in enumerate((_decoded(), _decoded(duplicate=True)))
    ]}
    published = []

    async def publish(topic, payload):
        published.append(topic)

    consumer = MagicMock()
    assert asyncio.run(dispatch_batch(consumer, routing, {tp.topic: stream_names.DECODED}, publish, messages))

    assert len(published) == 1
    consumer.commit.assert_called_once()


def test_postprocessing_ignores_a_copy_without_touching_the_join_state():
    from pipeline.postprocessing_consumer import PostprocessingConsumer

    consumer = object.__new__(PostprocessingConsumer)
    consumer.store = MagicMock()
    consumer.configs = {f"{MESH}:7": "{}"}
    staged = {}

    assert consumer.process(_decoded(duplicate=True), staged) == []
    assert staged == {}
    consumer.store.hget.assert_not_called()


def test_pattern_detection_counts_a_reading_once_however_many_gateways_heard_it():
    from tests.test_pattern_detection import FakeStore, _consumer

    store = FakeStore()
    consumer = _consumer(store)
    for offset, duplicate in enumerate((False, True, True)):
        consumer.process(
            {**_decoded(duplicate), "node_id": 7, "mesh_id": "m"}, 1_800_000_000_000, "decoded:0", offset
        )

    state = json.loads(store.hash["m:7:environment_metrics.temperature"])
    assert state["rules"]["r1"]["streak"] == 1


# Readings stored before the marking, once per gateway, read once.

def test_the_quality_worker_reads_one_value_per_time_in_order():
    from datetime import datetime, timezone

    from quality_worker.influx_io import InfluxIO

    def table(*points):
        return SimpleNamespace(records=[
            SimpleNamespace(get_time=lambda t=t: datetime.fromtimestamp(t, timezone.utc), get_value=lambda v=v: v)
            for t, v in points
        ])

    io = object.__new__(InfluxIO)
    io.bucket = "telemetry"
    # One series per gateway, each sorted on its own.
    io._query_api = MagicMock()
    io._query_api.query.return_value = [table((100, 20.0), (300, 22.0)), table((100, 20.0), (200, 21.0))]

    series = io.read_channel(MESH, 7, "environment_metrics.temperature", "-1h")

    assert [(t.timestamp(), v) for t, v in series] == [(100, 20.0), (200, 21.0), (300, 22.0)]
    assert "|> group()" in io._query_api.query.call_args.args[0]
