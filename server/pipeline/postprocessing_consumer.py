"""Device postprocessing: derive new channels from decoded telemetry.

Reads mesh.telemetry.decoded.v1, runs every enabled plan the registry publishes for the
device on mesh.postprocessing_config.v1, and writes what they derive to
mesh.telemetry.derived.v1 in the decoded envelope shape, so storage, the archive and the
detectors treat derived channels like any other.

Each device's join state is kept in Redis, so a step whose inputs arrive in separate
packets still completes across a restart. All postprocessing logic is in
common/postprocessing; this module only wires it to Kafka.
"""
import argparse
import asyncio
import copy
import json
import os
import sys

import redis
import structlog
from aiohttp import web
from kafka import KafkaConsumer, KafkaProducer

from common import postprocessing
from common.dedup import is_duplicate
from common.postprocessing import stream
from pipeline.config_state import replay_consumer, replay_to_end
from tools.healthcheck import KafkaConsumerHealth

log = structlog.get_logger()

# Hash of "<mesh_id>:<node_id>" -> the device's join state as JSON.
JOIN_STATE_KEY = "postprocessing:join"
# Errors that mean Redis is unreachable, not that a message is bad.
STORE_UNAVAILABLE = (redis.ConnectionError, redis.TimeoutError)


class PostprocessingConsumer:
    def __init__(self, kafka_bootstrap_server: str, store):
        self.decoded_topic = os.environ["PROTO_DECODE__KAFKA_TOPIC"]
        self.config_topic = os.environ.get("REGISTRY__POSTPROCESSING_CONFIG_KAFKA_TOPIC", "mesh.postprocessing_config.v1")
        self.derived_topic = os.environ.get("POSTPROCESSING__DERIVED_KAFKA_TOPIC", "mesh.telemetry.derived.v1")
        self.store = store

        self.data_consumer = KafkaConsumer(
            bootstrap_servers=kafka_bootstrap_server,
            group_id="postprocessing-consumer-group",
            enable_auto_commit=False,
            # Live data only: history is reprocessed by a backfill, not by replaying the topic.
            auto_offset_reset="latest",
        )
        self.data_consumer.subscribe(topics=[self.decoded_topic])
        self.config_consumer = replay_consumer(kafka_bootstrap_server, self.config_topic)
        self.producer = KafkaProducer(
            bootstrap_servers=kafka_bootstrap_server, value_serializer=lambda v: json.dumps(v).encode()
        )

        # Device key -> the raw config event, and its parsed plans, reused while the raw event is unchanged.
        self.configs: dict[str, str] = {}
        self._parsed: dict[str, tuple[str, list]] = {}
        self._reported: set[str] = set()

        self.data_health = KafkaConsumerHealth(self.data_consumer, topic=self.decoded_topic)
        self.config_health = KafkaConsumerHealth(self.config_consumer, topic=self.config_topic)

    def replay_config(self) -> None:
        """Rebuild every device's plans, then drop the join state of devices left without any.

        The replay passes deletes that later events undo, so state is only dropped once the
        replay is over, for the devices whose last event really removed their plans.
        """
        deleted: set[str] = set()
        read = replay_to_end(self.config_consumer, lambda record: self.apply_config_record(record, deleted))
        gone = deleted - set(self.configs)
        if gone:
            self.store.hdel(JOIN_STATE_KEY, *gone)
        log.info("Postprocessing config replayed", records=read, devices=len(self.configs))

    def apply_config_record(self, record, deleted: set | None = None) -> None:
        """Apply one config event. A live delete drops the device's join state at once;
        during a replay it is only noted in `deleted`."""
        raw = record.value.decode() if isinstance(record.value, bytes) else record.value
        event = json.loads(raw)
        key = event.get("key")
        if not key:
            return
        if event.get("op") == "delete":
            self.configs.pop(key, None)
            if deleted is None:
                # A device without plans keeps no half-finished joins.
                self.store.hdel(JOIN_STATE_KEY, key)
            else:
                deleted.add(key)
        else:
            self.configs[key] = raw

    def _plans(self, key: str, raw: str) -> list:
        cached = self._parsed.get(key)
        if cached and cached[0] == raw:
            return cached[1]
        plans = stream.plans_from_config(json.loads(raw))
        self._parsed[key] = (raw, plans)
        return plans

    def process(self, event: dict, staged: dict[str, dict]) -> list[dict]:
        """The derived events one decoded event completes.

        The device's join state is read from `staged` once the batch has changed it, and the new
        state is left there for `process_batch` to save after the derived events are published.
        """
        if is_duplicate(event):
            return []
        key = stream.device_key(event.get("mesh_id"), event.get("node_id"))
        raw = self.configs.get(key)
        if not raw:
            return []
        plans = self._plans(key, raw)
        observations = stream.observations_from_event(event)
        if not observations:
            return []
        if key in staged:
            # A copy, so a message that fails halfway leaves the staged state untouched.
            state = copy.deepcopy(staged[key])
        else:
            saved = self.store.hget(JOIN_STATE_KEY, key)
            state = json.loads(saved) if saved else {}
        result = postprocessing.apply(plans, state, observations)
        staged[key] = state

        for failure, (count, first) in result.failures.items():
            # Once per step per process, so a miscalibrated sensor cannot flood the log.
            if failure not in self._reported:
                self._reported.add(failure)
                log.warning("Postprocessing step skipped rows", step=failure, rows=count, first=str(first))
        return stream.derived_events(event.get("mesh_id"), event.get("node_id"), result.derived, plans)

    def process_batch(self, messages) -> None:
        """Process one poll batch, publish what it derives, then commit.

        Join state is saved and offsets are committed only after every derived event is
        acknowledged, so a crash or a failed publish repeats the batch against the state from
        before it rather than losing a row. A repeated derived point overwrites itself in storage.
        """
        sent = []
        staged: dict[str, dict] = {}
        for records in messages.values():
            for record in records:
                try:
                    derived = self.process(json.loads(record.value), staged)
                except STORE_UNAVAILABLE:
                    # Redis being away is not the message's fault: leave the batch uncommitted and restart.
                    raise
                except Exception as e:
                    # Not retryable: the same message would fail the same way.
                    log.exception("Postprocessing failed, message skipped", exc_info=e)
                    continue
                sent += [self.producer.send(self.derived_topic, value=event) for event in derived]
        for future in sent:
            future.get(timeout=10)
        if staged:
            self.store.hset(JOIN_STATE_KEY, mapping={key: json.dumps(state) for key, state in staged.items()})
        self.data_consumer.commit()

    async def consume_config(self):
        while True:
            # A short poll, since it blocks the event loop the readings are processed on.
            for records in self.config_consumer.poll(timeout_ms=100).values():
                for record in records:
                    try:
                        self.apply_config_record(record)
                    except STORE_UNAVAILABLE:
                        # A delete whose state could not be dropped: restart, and the replay drops it.
                        raise
                    except Exception as e:
                        log.exception("Bad postprocessing config event skipped", exc_info=e)
            await asyncio.sleep(0.5)

    async def consume_data(self):
        while True:
            messages = self.data_consumer.poll(max_records=200, timeout_ms=1000)
            if messages:
                self.process_batch(messages)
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
        await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("POSTPROCESSING__HEALTHCHECK_PORT") or 19095)).start()


async def run(consumer: PostprocessingConsumer):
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
    consumer = PostprocessingConsumer(kafka_bootstrap_server, store)
    consumer.replay_config()
    log.info("Starting postprocessing consumer")
    try:
        asyncio.run(run(consumer))
    except KeyboardInterrupt:
        sys.exit(0)
