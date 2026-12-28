import json
import os
import asyncio

from aiohttp import web
import structlog
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from influxdb_client import WriteOptions
from influxdb_client.client.write_api import WriteType
from influxdb_client.rest import ApiException
from kafka import KafkaConsumer
from tools.healthcheck import HealthState, KafkaConsumerHealth
from common.alarm_counts import ALARMS_BUCKET
from writer.point_builders import get_points

log = structlog.get_logger()

class InfluxWriter(object):
    def __init__(self, kafka_bootstrap_server, influx_url):
        self.kafka_bootstrap_server = kafka_bootstrap_server
        self.kafka_consumer = KafkaConsumer(
            bootstrap_servers=self.kafka_bootstrap_server,
            group_id='influx-writer-group',
            enable_auto_commit=False,
            auto_offset_reset="earliest"

        )
        self.influx_url = influx_url
        topics = [
            os.environ['PROTO_DECODE__KAFKA_TOPIC'],
            os.environ.get('POSTPROCESSING__DERIVED_KAFKA_TOPIC', 'mesh.telemetry.derived.v1'),
        ]
        # Optional: also persist alarms, into their own bucket, if the detection jobs are deployed
        alarms_topic = os.environ.get('PATTERN_DETECTION__ALARMS_TOPIC')
        if alarms_topic:
            topics.append(alarms_topic)
        log.debug(f"Subscribing to kafka topics {topics}")
        self.kafka_consumer.subscribe(topics=topics)
        self.health_state = HealthState()
        self.consumer_health = KafkaConsumerHealth(
            consumer=self.kafka_consumer,
            topic=os.environ['PROTO_DECODE__KAFKA_TOPIC']
        )

    async def write_kafka_influx(self):

        while True:
            # log.debug("Getting points")
            messages = self.kafka_consumer.poll(
                max_records=int(os.environ['INFLUXDB_WRITER__CONSUMER__N_MSGS']),
                timeout_ms=int(os.environ['INFLUXDB_WRITER__CONSUMER__TIMEOUT_MS']))

            # TODO We need to leave some time for other health checks
            # And to avoid CPU to go awol
            await asyncio.sleep(1)
            if not messages:
                continue

            await self.write_batch(messages)

    async def write_batch(self, messages) -> None:
        points, alarm_points = [], []

        for topic_partition, consumer_records in messages.items():
            try:
                log.info(f'Got the following messages for topic: {topic_partition.topic}:')
                for record in consumer_records:
                    try:
                        log.debug(f'{record.key} [{record.timestamp}]: {record.value}')
                        event = json.loads(record.value)
                        if event is not None:
                            # Alarm events are the ones carrying a detector, as in get_points.
                            (alarm_points if "detector" in event else points).extend(get_points(event))
                    except Exception as e:
                        log.exception("Bad message skipped", exc_info=e)
            except Exception as e:
                log.exception("Issue while opening records", exc_info=e)

        if points or alarm_points:
            try:
                async with InfluxDBClientAsync(url=self.influx_url, token=os.environ['INFLUX__TOKEN'], org=os.environ['INFLUX__ORG']) as influxdb_client:
                    influx_write_api = influxdb_client.write_api()
                    if points:
                        await self._write(influx_write_api, os.environ['INFLUX__BUCKET'], points)
                    if alarm_points:
                        await self._write(influx_write_api, ALARMS_BUCKET, alarm_points)
            except Exception as e:
                self._rewind(messages)
                log.exception("Write failed, rewound to retry next poll", exc_info=e)
                return

        # Commits a batch that produced no points
        self.kafka_consumer.commit()
        log.debug("Commit offset")

    async def _write(self, write_api, bucket: str, points: list) -> None:
        """Write the points, leaving out any that InfluxDB will never accept.

        Retrying one, such as a point older than the bucket keeps, would hold up
        every device's readings and alarms for good.
        """
        try:
            await write_api.write(bucket=bucket, record=points)
        except ApiException as e:
            if e.status == 400 and len(points) > 1:
                # Nothing was stored, so narrow it down to the points at fault.
                middle = len(points) // 2
                await self._write(write_api, bucket, points[:middle])
                await self._write(write_api, bucket, points[middle:])
            elif e.status in (400, 422):
                # A 422 stored every other point.
                log.warning("InfluxDB refused points, left out", bucket=bucket, error=str(e.body)[:500])
            else:
                raise

    def _rewind(self, messages) -> None:
        """Re-read this batch on the next poll.

        poll() has already advanced the fetch position, so skipping the commit
        is not enough on its own - without this the batch is never redelivered
        and the records are lost.
        """
        for topic_partition, consumer_records in messages.items():
            if consumer_records:
                self.kafka_consumer.seek(topic_partition, consumer_records[0].offset)

    async def health_handler(self, request):
        self.health_state.kafka_connected = self.consumer_health.is_healthy()
        try:
            async with InfluxDBClientAsync(url=self.influx_url, token=os.environ['INFLUX__TOKEN'], org=os.environ['INFLUX__ORG']) as influxdb_client:
                self.health_state.influx_connected = await influxdb_client.ping()
        except Exception as e:
            log.warning("InfluxDB ping failed", error=str(e))
            self.health_state.influx_connected = False
        log.info(f'Health check. Kafka connected: {self.health_state.kafka_connected}, Influx connected: {self.health_state.influx_connected}')

        if self.health_state.is_healthy():
            return web.json_response({"status": "ok"})
        return web.json_response({"status": "unhealthy"}, status=503)

    async def start_health_server(self):
        try:
            log.info(f"Starting health server on 0.0.0.0:{int(os.environ['INFLUXDB_WRITER__HEALTHCHECK_PORT'])}")
            app = web.Application()
            app.router.add_get("/health", self.health_handler)

            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "0.0.0.0", int(os.environ['INFLUXDB_WRITER__HEALTHCHECK_PORT']))
            await site.start()
        except Exception as e:
            log.exception('Problem with web server', exc_info=e)
