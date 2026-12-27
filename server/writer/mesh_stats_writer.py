"""Aggregate mesh.traffic.v1 into per-mesh statistics in InfluxDB, and direct links for the registry.

Counters live in memory and are written every minute. After each write, everything
in memory is saved to Redis with the offsets it was read up to, and a restart takes
it back and reads on from there, so each packet is counted once even when its
receptions fall on both sides of an hour. Each hour's direct links are published to
mesh.links.v1 once that hour closes.

The offsets committed to Kafka stay behind every bucket still open. They are only
used when the saved state is gone, was read from another topic, or is behind them: the
writer then replays and rebuilds the open buckets, as close to exact as a replay allows.
"""
import argparse
import asyncio
import json
import os
import sys
import time

import redis
import structlog
from aiohttp import web
from influxdb_client import Point
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from kafka import ConsumerRebalanceListener, KafkaConsumer, KafkaProducer
from kafka.structs import OffsetAndMetadata, TopicPartition

from common.mesh_stats import MESH_STATS_BUCKET, MeshStatsAggregator
from tools.healthcheck import HealthState, KafkaConsumerHealth

log = structlog.get_logger()

FLUSH_SECONDS = int(os.environ.get("MESH_STATS_WRITER__FLUSH_SECONDS") or 60)
STATE_KEY = "mesh_stats:state"


class _ResumeWhereRead(ConsumerRebalanceListener):
    """Seeks each assigned partition to where the in-memory state was read up to, past the committed offset."""

    def __init__(self, writer: "MeshStatsWriter"):
        self.writer = writer

    def on_partitions_revoked(self, revoked):
        pass

    def on_partitions_assigned(self, assigned):
        read_to = self.writer.aggregator.read_to()
        for tp in assigned:
            if tp.partition in read_to:
                self.writer.kafka_consumer.seek(tp, read_to[tp.partition])


def usable_snapshot(saved: str | None, topic: str, committed) -> dict | None:
    """The saved state, unless it was read from another topic or Kafka has committed past it.

    `committed` returns the committed offset of a partition of `topic`, or None. A commit past
    the saved offsets means another writer, such as an older version after a rollback, went on
    without saving, so the state would bring back counters for hours it has since written.
    """
    if not saved:
        return None
    state = json.loads(saved)
    if state.get("topic") != topic:
        log.info("Mesh stats state saved for another topic, not used", saved_topic=state.get("topic"), topic=topic)
        return None
    for partition, offset in state["read_to"]:
        done = committed(partition)
        if done is not None and done > offset:
            log.warning("Mesh stats state older than the committed offsets, not used", partition=partition,
                        saved=offset, committed=done)
            return None
    return state


class MeshStatsWriter:
    def __init__(self, kafka_bootstrap_server: str, influx_url: str, store=None):
        self.topic = os.environ.get("PROTO_DECODE__TRAFFIC_KAFKA_TOPIC") or "mesh.traffic.v1"
        self.kafka_consumer = KafkaConsumer(
            bootstrap_servers=kafka_bootstrap_server,
            group_id="mesh-stats-writer-group",
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        self.store = store
        self.aggregator = MeshStatsAggregator()
        state = usable_snapshot(
            store.get(STATE_KEY) if store is not None else None,
            self.topic,
            lambda partition: self.kafka_consumer.committed(TopicPartition(self.topic, partition)),
        )
        if state:
            self.aggregator.restore(state)
            log.info("Mesh stats state restored", read_to=self.aggregator.read_to())
        self.kafka_consumer.subscribe(topics=[self.topic], listener=_ResumeWhereRead(self))
        self.links_topic = os.environ.get("MESH_STATS_WRITER__LINKS_KAFKA_TOPIC") or "mesh.links.v1"
        self.producer = KafkaProducer(
            bootstrap_servers=kafka_bootstrap_server,
            value_serializer=lambda v: json.dumps(v).encode("utf-8"),
        )
        self._pending_links: list[dict] = []
        self.influx_url = influx_url
        self.health_state = HealthState()
        self.consumer_health = KafkaConsumerHealth(consumer=self.kafka_consumer, topic=self.topic)
        self._last_flush = time.monotonic()
        self._last_record = 0.0

    async def run(self):
        while True:
            messages = self.kafka_consumer.poll(max_records=1000, timeout_ms=1000)
            self.read_batch(messages)
            await asyncio.sleep(0.1)
            if time.monotonic() - self._last_flush >= FLUSH_SECONDS:
                await self.flush()

    def read_batch(self, messages) -> None:
        for topic_partition, records in messages.items():
            for record in records:
                try:
                    event = json.loads(record.value)
                    self.aggregator.add(
                        event,
                        event.get("received_at") or record.timestamp,
                        partition=topic_partition.partition,
                        offset=record.offset,
                    )
                    self._last_record = time.time()
                except Exception as e:
                    log.exception("Bad traffic event skipped", exc_info=e)

    async def flush(self) -> None:
        """Write every bucket, then close the finished ones and commit what they covered."""
        self._last_flush = time.monotonic()
        rows = self.aggregator.rows()
        if rows:
            try:
                async with InfluxDBClientAsync(
                    url=self.influx_url, token=os.environ["INFLUX__TOKEN"], org=os.environ["INFLUX__ORG"]
                ) as client:
                    await client.write_api().write(
                        bucket=MESH_STATS_BUCKET, record=[Point.from_dict(row) for row in rows]
                    )
            except Exception as e:
                # Counters stay in memory and offsets uncommitted; the next flush retries.
                log.exception("Mesh stats write failed", exc_info=e)
                return
        # With nothing arriving, the clock stands in for event time so the last buckets close.
        idle = time.time() - self._last_record > self.aggregator.grace_ms / 1000
        self._pending_links += self.aggregator.close(watermark=int(time.time() * 1000) if idle else None)
        try:
            while self._pending_links:
                link = self._pending_links[0]
                self.producer.send(self.links_topic, key=link["mesh_id"].encode(), value=link).get(timeout=10)
                self._pending_links.pop(0)
        except Exception as e:
            # Offsets stay uncommitted until the links are out; the next flush retries.
            log.exception("Publishing direct links failed", exc_info=e, pending=len(self._pending_links))
            return
        if self.store is not None:
            try:
                self.store.set(STATE_KEY, json.dumps({"topic": self.topic, **self.aggregator.snapshot()}))
            except redis.RedisError as e:
                # Nothing is committed either; the next flush saves the state again.
                log.warning("Mesh stats state not saved", error=str(e))
                return
        offsets = self.aggregator.committable()
        if offsets:
            self.kafka_consumer.commit(
                {TopicPartition(self.topic, p): OffsetAndMetadata(offset, "", -1) for p, offset in offsets.items()}
            )
        log.info("Mesh stats flushed", rows=len(rows), committed=offsets)

    async def health_handler(self, request):
        self.health_state.kafka_connected = self.consumer_health.is_healthy()
        try:
            async with InfluxDBClientAsync(
                url=self.influx_url, token=os.environ["INFLUX__TOKEN"], org=os.environ["INFLUX__ORG"]
            ) as client:
                self.health_state.influx_connected = await client.ping()
        except Exception as e:
            log.warning("InfluxDB ping failed", error=str(e))
            self.health_state.influx_connected = False
        if self.health_state.is_healthy():
            return web.json_response({"status": "ok"})
        return web.json_response({"status": "unhealthy"}, status=503)

    async def start_health_server(self):
        port = int(os.environ.get("MESH_STATS_WRITER__HEALTHCHECK_PORT") or 19094)
        app = web.Application()
        app.router.add_get("/health", self.health_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        log.info(f"Health server on 0.0.0.0:{port}")


async def create_tasks(writer: MeshStatsWriter):
    async with asyncio.TaskGroup() as tg:
        tg.create_task(writer.start_health_server())
        tg.create_task(writer.consumer_health.monitor())
        tg.create_task(writer.run())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", default=False, action="store_true", help="Local development mode")
    args = parser.parse_args()

    if args.local:
        from dotenv import load_dotenv

        load_dotenv("../.env")
        kafka_bootstrap_server = os.environ["KAFKA_BOOTSTRAP_LOCAL"]
        influx_url = os.environ["INFLUX__URL_LOCAL"]
    else:
        kafka_bootstrap_server = os.environ["KAFKA_BOOTSTRAP"]
        influx_url = os.environ["INFLUX__URL"]

    store = redis.Redis.from_url(
        os.environ.get("PIPELINE__REDIS_URL") or "redis://redis:6379/3",
        decode_responses=True,
        # A frozen Redis fails the call rather than hanging the writer.
        socket_timeout=10,
        socket_connect_timeout=10,
    )
    writer = MeshStatsWriter(kafka_bootstrap_server=kafka_bootstrap_server, influx_url=influx_url, store=store)
    log.info("Starting mesh stats writer...")
    try:
        asyncio.run(create_tasks(writer))
    except KeyboardInterrupt:
        writer.kafka_consumer.close()
        sys.exit(0)
