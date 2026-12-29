"""Runs the flat_value and range checks on decoded and derived telemetry, alarms to mesh.telemetry.alarms.v1.

Each channel's detector state is kept in Redis, and so are the alarms held for their
release, so a restart neither forgets a condition nor loses an alarm. The checks are in
pipeline/pattern_detection.py; this module only wires them to Kafka and Redis.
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
from kafka import KafkaConsumer, KafkaProducer

from common.dedup import is_duplicate
from pipeline.config_state import replay_consumer, replay_to_end
from pipeline.pattern_detection import PatternDetector, channel_key, new_state, observations_from_event
from tools.healthcheck import KafkaConsumerHealth

log = structlog.get_logger()

# Hash of "<mesh_id>:<device_id>:<channel>" -> the channel's detector state as JSON.
STATE_KEY = "patterns:rules:state"
# Sorted set of channels holding alarms, scored by when they are released (epoch ms).
RELEASE_KEY = "patterns:rules:release"
# Errors that mean Redis is unreachable, not that a message is bad.
STORE_UNAVAILABLE = (redis.ConnectionError, redis.TimeoutError)


class PatternDetectionConsumer:
    def __init__(self, kafka_bootstrap_server: str, store):
        self.input_topics = [
            os.environ["PROTO_DECODE__KAFKA_TOPIC"],
            os.environ.get("POSTPROCESSING__DERIVED_KAFKA_TOPIC", "mesh.telemetry.derived.v1"),
        ]
        self.config_topic = os.environ.get("REGISTRY__QUALITY_CONFIG_KAFKA_TOPIC", "mesh.quality_config.v1")
        self.alarms_topic = os.environ.get("PATTERN_DETECTION__ALARMS_TOPIC", "mesh.telemetry.alarms.v1")
        self.store = store

        self.data_consumer = KafkaConsumer(
            bootstrap_servers=kafka_bootstrap_server,
            group_id="pattern-detection-consumer-group",
            enable_auto_commit=False,
            # Alarms are for live data: a topic seen for the first time is not replayed.
            auto_offset_reset="latest",
        )
        self.data_consumer.subscribe(topics=self.input_topics)
        self.config_consumer = replay_consumer(kafka_bootstrap_server, self.config_topic)
        self.producer = KafkaProducer(
            bootstrap_servers=kafka_bootstrap_server, value_serializer=lambda v: json.dumps(v).encode()
        )
        self.config: dict = {}
        self.detector = PatternDetector(self.config)

        self.data_health = KafkaConsumerHealth(self.data_consumer, topic=self.input_topics[0])
        self.config_health = KafkaConsumerHealth(self.config_consumer, topic=self.config_topic)

    def replay_config(self) -> None:
        read = replay_to_end(self.config_consumer, self.apply_config_record)
        log.info("Quality config replayed", records=read, keys=len(self.config))

    def apply_config_record(self, record) -> None:
        event = json.loads(record.value)
        key = event.get("key")
        if not key:
            return
        if event.get("op") == "delete":
            self.config.pop(key, None)
        else:
            self.config[key] = event

    def _load(self, key: str) -> dict:
        saved = self.store.hget(STATE_KEY, key)
        return json.loads(saved) if saved else new_state()

    def _save(self, key: str, state: dict) -> None:
        # One transaction, or a crash in between could keep a held alarm with no release time.
        pipe = self.store.pipeline(transaction=True)
        pipe.hset(STATE_KEY, key, json.dumps(state))
        if state["release_at"] is None:
            pipe.zrem(RELEASE_KEY, key)
        else:
            pipe.zadd(RELEASE_KEY, {key: state["release_at"]})
        pipe.execute()

    def process(self, event: dict, now_ms: int, partition: str, offset: int) -> None:
        """Check one decoded or derived event, keeping each channel's state and held alarms.

        Each state records the last offset it took in from each partition, so a reading
        delivered again after a crash is not counted twice.
        """
        if is_duplicate(event):
            return
        for obs in observations_from_event(event):
            key = channel_key(obs)
            state = self._load(key)
            if state["offsets"].get(partition, -1) >= offset:
                continue
            state["offsets"][partition] = offset
            due_now = self.detector.observe(obs, state, now_ms)
            if due_now:
                # Through the held list too, so they are only forgotten once sent.
                state["pending"] += due_now
                state["release_at"] = now_ms
            self._save(key, state)

    def release_due(self, now_ms: int) -> int:
        """Send the held alarms whose release time has come, clearing each channel's once sent.

        A crash between sending and clearing sends them again, which is harmless: an alarm
        carries its reading's time, so storage rewrites it and registry sees the same alarm.
        """
        sent = 0
        for key in self.store.zrangebyscore(RELEASE_KEY, 0, now_ms):
            state = self._load(key)
            alarms = PatternDetector.release(state)
            self.send(alarms)
            self._save(key, state)
            sent += len(alarms)
        return sent

    def process_batch(self, messages, now_ms: int | None = None) -> None:
        """Check one poll batch, send the alarms due, then commit."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        # Alarms already due go out first, or a burst in this batch would mark them as a replay.
        self.release_due(now_ms)
        for records in messages.values():
            for record in records:
                try:
                    self.process(json.loads(record.value), now_ms, f"{record.topic}:{record.partition}", record.offset)
                except STORE_UNAVAILABLE:
                    # Redis being away is not the message's fault: leave the batch uncommitted and restart.
                    raise
                except Exception as e:
                    # Not retryable: the same message would fail the same way.
                    log.exception("Pattern detection failed, message skipped", exc_info=e)
        self.release_due(now_ms)
        self.data_consumer.commit()

    def send(self, alarms: list[dict]) -> None:
        for future in [self.producer.send(self.alarms_topic, value=alarm) for alarm in alarms]:
            future.get(timeout=10)

    async def consume_config(self):
        while True:
            # A short poll, since it blocks the event loop the readings are checked on.
            for records in self.config_consumer.poll(timeout_ms=100).values():
                for record in records:
                    try:
                        self.apply_config_record(record)
                    except Exception as e:
                        log.exception("Bad quality config event skipped", exc_info=e)
            await asyncio.sleep(0.5)

    async def consume_data(self):
        while True:
            messages = self.data_consumer.poll(max_records=200, timeout_ms=1000)
            if messages:
                self.process_batch(messages)
            else:
                # Held alarms are released on time even when no reading arrives.
                self.release_due(int(time.time() * 1000))
            await asyncio.sleep(0.05)

    async def health_handler(self, request):
        if self.data_health.is_healthy() and self.config_health.is_healthy():
            return web.json_response({"status": "ok"})
        return web.json_response({"status": "unhealthy"}, status=503)

    async def start_health_server(self):
        app = web.Application()
        app.router.add_get("/health", self.health_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.environ.get("PATTERN_DETECTION__HEALTHCHECK_PORT") or 19096)
        await web.TCPSite(runner, "0.0.0.0", port).start()


async def run(consumer: PatternDetectionConsumer):
    async with asyncio.TaskGroup() as tg:
        tg.create_task(consumer.consume_config())
        tg.create_task(consumer.consume_data())
        tg.create_task(consumer.start_health_server())
        tg.create_task(consumer.data_health.monitor())
        tg.create_task(consumer.config_health.monitor())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", default=False, dest="local", action="store_true", help="Local development mode")
    args = parser.parse_args()
    if args.local:
        from dotenv import load_dotenv

        load_dotenv("../.env")
        kafka_bootstrap_server = os.environ["KAFKA_BOOTSTRAP_LOCAL"]
    else:
        kafka_bootstrap_server = os.environ["KAFKA_BOOTSTRAP"]

    store = redis.Redis.from_url(
        os.environ.get("PIPELINE__REDIS_URL") or "redis://redis:6379/3",
        decode_responses=True,
        # A frozen Redis fails the call rather than hanging the consumer.
        socket_timeout=10,
        socket_connect_timeout=10,
    )
    consumer = PatternDetectionConsumer(kafka_bootstrap_server, store)
    consumer.replay_config()
    log.info("Starting pattern detection consumer")
    try:
        asyncio.run(run(consumer))
    except KeyboardInterrupt:
        sys.exit(0)
