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

from common import decode
from common.dedup import PacketDedup
from pipeline.config_state import apply_config_event, replay_consumer, replay_to_end
from tools.healthcheck import KafkaConsumerHealth

log = structlog.get_logger()


class _ProducerHealth:
    """Metadata-only producer health check."""

    def __init__(self, producer, topic):
        self._producer = producer
        self._topic = topic
        self.last_ok = 0

    async def monitor(self):
        while True:
            try:
                self._producer.partitions_for(self._topic)
                self.last_ok = time.time()
            except Exception as e:
                log.exception("Kafka producer monitor", exc_info=e)
            await asyncio.sleep(10)

    def is_healthy(self):
        return (time.time() - self.last_ok) < 30


# Errors that mean Redis is unreachable, not that a packet is bad.
STORE_UNAVAILABLE = (redis.ConnectionError, redis.TimeoutError)


class DecodeConsumer(object):
    """Decrypts and decodes raw packets into the decoded, sightings, sensor discovery and traffic topics."""

    def __init__(self, kafka_bootstrap_server, store):
        self.kafka_bootstrap_server = kafka_bootstrap_server
        self.dedup = PacketDedup(store)

        self.raw_topic = os.environ['MQTT_BRIDGE__KAFKA_TOPIC']
        self.raw_consumer = KafkaConsumer(
            bootstrap_servers=kafka_bootstrap_server,
            group_id='decode-consumer-group',
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        self.raw_consumer.subscribe(topics=[self.raw_topic])

        self.keys_topic = os.environ.get('REGISTRY__KAFKA_TOPIC', 'mesh.keys.v1')
        self.node_rejections_topic = os.environ.get(
            'REGISTRY__NODE_REJECTIONS_KAFKA_TOPIC', 'mesh.node_rejections.v1'
        )
        # No group: every start replays both compacted topics, or the state would begin
        # empty and every packet would be dropped as coming from an unregistered gateway.
        self.config_consumer = replay_consumer(kafka_bootstrap_server, self.keys_topic, self.node_rejections_topic)

        self.decoded_topic = os.environ['PROTO_DECODE__KAFKA_TOPIC']
        self.devices_topic = os.environ.get('REGISTRY__DEVICES_KAFKA_TOPIC', 'mesh.devices.v1')
        self.sensor_discovery_topic = os.environ.get(
            'REGISTRY__SENSOR_DISCOVERY_KAFKA_TOPIC', 'mesh.sensor_discovery.v1'
        )
        self.traffic_topic = os.environ.get('PROTO_DECODE__TRAFFIC_KAFKA_TOPIC', 'mesh.traffic.v1')
        self.producer = KafkaProducer(
            bootstrap_servers=kafka_bootstrap_server,
            value_serializer=lambda v: json.dumps(v).encode('utf-8'),
        )

        # gateway_id -> {"psk_b64", "mesh_id", "source_id"}; presence in the set means rejected.
        self.gateway_state = {}
        self.rejected_nodes = set()

        self.raw_consumer_health = KafkaConsumerHealth(self.raw_consumer, topic=self.raw_topic)
        self.config_consumer_health = KafkaConsumerHealth(self.config_consumer, topic=self.keys_topic)
        self.producer_health = _ProducerHealth(self.producer, topic=self.decoded_topic)

    def replay_config(self) -> None:
        """Rebuild the gateway keys and node rejections before any packet is decoded."""
        read = replay_to_end(self.config_consumer, self._apply_config_record)
        log.info("Gateway config replayed", records=read, gateways=len(self.gateway_state))

    async def consume_config(self):
        """Keep the gateway keys and node rejections current as the registry publishes changes."""
        while True:
            # A short poll, since it blocks the event loop the packets are decoded on.
            for records in self.config_consumer.poll(timeout_ms=100).values():
                for record in records:
                    try:
                        self._apply_config_record(record)
                    except Exception as e:
                        log.exception("Bad config message skipped", exc_info=e)
            await asyncio.sleep(0.5)

    def _apply_config_record(self, record) -> None:
        is_rejection = record.topic == self.node_rejections_topic
        apply_config_event(self.gateway_state, self.rejected_nodes, is_rejection, record.value)

    async def consume_decode(self):
        while True:
            messages = self.raw_consumer.poll(
                max_records=int(os.environ.get('DECODE_CONSUMER__CONSUMER__N_MSGS', 100)),
                timeout_ms=int(os.environ.get('DECODE_CONSUMER__CONSUMER__TIMEOUT_MS', 1000)),
            )
            await asyncio.sleep(0.1)
            if not messages:
                continue

            self.decode_batch(messages)

    def decode_batch(self, messages) -> None:
        """Decode and publish one poll batch, then advance the offset.

        A publish failure rewinds that partition to the record that failed and
        stops reading it.
        """
        retry_from = {}

        for topic_partition, records in messages.items():
            for record in records:
                try:
                    events = decode.decode_packet(
                        record.value,
                        self.gateway_state,
                        self.rejected_nodes,
                        on_drop=lambda reason: log.debug("Dropping packet", reason=reason),
                        received_at=record.timestamp,
                    )
                except Exception as e:
                    # Not retryable - a malformed record won't decode differently next time.
                    log.exception("Failed to decode packet", exc_info=e)
                    continue
                if events is None:
                    continue
                source = f"{record.topic}:{record.partition}:{record.offset}"
                if "decoded" in events:
                    try:
                        self.dedup.mark(events["decoded"], source)
                    except STORE_UNAVAILABLE:
                        # Redis being away is not the packet's fault: leave the batch uncommitted and restart.
                        raise
                try:
                    self._publish(events)
                except Exception as e:
                    log.exception("Failed to publish decoded events, rewound to retry", exc_info=e)
                    if "decoded" in events:
                        self.dedup.release(events["decoded"], source)
                    retry_from[topic_partition] = record.offset
                    break

        for topic_partition, offset in retry_from.items():
            self.raw_consumer.seek(topic_partition, offset)
        # Safe to commit even after a rewind: the rewound partitions commit the
        # offset they will resume from, the clean ones commit their full progress.
        self.raw_consumer.commit()

    def _publish(self, events):
        topics = {
            "decoded": self.decoded_topic,
            "sighting": self.devices_topic,
            "discovery": self.sensor_discovery_topic,
            "traffic": self.traffic_topic,
        }
        for kind, topic in topics.items():
            if kind in events:
                self.producer.send(topic, value=events[kind]).get(timeout=10)

    async def health_handler(self, request):
        healthy = (
            self.raw_consumer_health.is_healthy()
            and self.config_consumer_health.is_healthy()
            and self.producer_health.is_healthy()
        )
        if healthy:
            return web.json_response({"status": "ok"})
        return web.json_response({"status": "unhealthy"}, status=503)

    async def start_health_server(self):
        port = int(os.environ['DECODE_CONSUMER__HEALTHCHECK_PORT'])
        log.info(f"Starting health server on 0.0.0.0:{port}")
        app = web.Application()
        app.router.add_get("/health", self.health_handler)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()


async def create_tasks(consumer):
    log.info('Creating decode consumer tasks...')
    async with asyncio.TaskGroup() as tg:
        tg.create_task(consumer.consume_config())
        tg.create_task(consumer.consume_decode())
        tg.create_task(consumer.start_health_server())
        tg.create_task(consumer.raw_consumer_health.monitor())
        tg.create_task(consumer.config_consumer_health.monitor())
        tg.create_task(consumer.producer_health.monitor())

        log.info("Looping forever...")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--local", default=False, dest='local', action='store_true', help="Local development mode"
    )
    args = parser.parse_args()

    if args.local:
        # Only needed for local development.
        from dotenv import load_dotenv

        load_dotenv("../.env")
        kafka_bootstrap_server = os.environ['KAFKA_BOOTSTRAP_LOCAL']
        log.warn('Local development mode')
    else:
        kafka_bootstrap_server = os.environ['KAFKA_BOOTSTRAP']

    store = redis.Redis.from_url(
        os.environ.get("PIPELINE__REDIS_URL") or "redis://redis:6379/3",
        decode_responses=True,
        # A frozen Redis fails the call rather than hanging the consumer.
        socket_timeout=10,
        socket_connect_timeout=10,
    )
    consumer = DecodeConsumer(kafka_bootstrap_server=kafka_bootstrap_server, store=store)
    consumer.replay_config()

    log.info("Starting decode consumer...")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        loop.run_until_complete(create_tasks(consumer))
    except KeyboardInterrupt:
        log.info("Program interrupted by user")
        sys.exit(0)
