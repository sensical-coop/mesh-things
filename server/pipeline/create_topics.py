"""Creates every Kafka topic and applies its settings, before the services that use them start."""
import os

import structlog
from kafka.admin import ConfigResource, ConfigResourceType, KafkaAdminClient, NewTopic
from kafka.errors import TopicAlreadyExistsError, for_code

log = structlog.get_logger()

COMPACT = {"cleanup.policy": "compact"}
ONE_DAY = {"retention.ms": "86400000"}

# Variable that names the topic -> its default name, and the settings that differ from the broker's.
TOPICS = {
    "MQTT_BRIDGE__KAFKA_TOPIC": (None, {}),
    "MQTT_BRIDGE__HEALTH__KAFKA_TOPIC": (None, {}),
    "PROTO_DECODE__KAFKA_TOPIC": (None, {}),
    "REGISTRY__DEVICES_KAFKA_TOPIC": ("mesh.devices.v1", {}),
    "REGISTRY__SENSOR_DISCOVERY_KAFKA_TOPIC": ("mesh.sensor_discovery.v1", {}),
    "POSTPROCESSING__DERIVED_KAFKA_TOPIC": ("mesh.telemetry.derived.v1", {}),
    "REGISTRY__KAFKA_TOPIC": ("mesh.keys.v1", COMPACT),
    "REGISTRY__NODE_REJECTIONS_KAFKA_TOPIC": ("mesh.node_rejections.v1", COMPACT),
    "REGISTRY__QUALITY_CONFIG_KAFKA_TOPIC": ("mesh.quality_config.v1", COMPACT),
    "REGISTRY__POSTPROCESSING_CONFIG_KAFKA_TOPIC": ("mesh.postprocessing_config.v1", COMPACT),
    "REGISTRY__SINK_CONFIG_KAFKA_TOPIC": ("mesh.sink_config.v1", COMPACT),
    # Alarms are persisted to InfluxDB, so this topic is only a transport buffer.
    "PATTERN_DETECTION__ALARMS_TOPIC": (None, {"retention.ms": "259200000", "retention.bytes": "536870912"}),
    # Every reception, without payload, only until mesh_stats_writer has counted it.
    "PROTO_DECODE__TRAFFIC_KAFKA_TOPIC": ("mesh.traffic.v1", ONE_DAY),
    # Hourly direct-link summaries, kept only until the registry has stored them.
    "MESH_STATS_WRITER__LINKS_KAFKA_TOPIC": ("mesh.links.v1", ONE_DAY),
    # Gateway discovery samples are retried by the bridge, so a day is plenty.
    "REGISTRY__GATEWAY_CANDIDATES_KAFKA_TOPIC": ("mesh.gateway_candidates.v1", ONE_DAY),
}

# Where a setting's value comes from, in Kafka's DescribeConfigs response: set on the topic itself.
SET_ON_TOPIC = 1


def wanted_topics(env) -> dict[str, dict[str, str]]:
    """Settings of each topic by name. Fails when a topic without a default has no name."""
    names = {variable: env.get(variable) or default for variable, (default, _) in TOPICS.items()}
    if missing := sorted(variable for variable, name in names.items() if not name):
        raise SystemExit(f"Not set: {', '.join(missing)}")
    return {names[variable]: settings for variable, (_, settings) in TOPICS.items()}


def _raise_for_error(code: int, message: str | None, topic: str) -> None:
    if code:
        raise for_code(code)(f"{topic}: {message}")


def topic_settings(admin: KafkaAdminClient, names) -> dict[str, dict[str, str]]:
    """The settings each topic overrides itself, without the broker's defaults."""
    settings = {}
    for response in admin.describe_configs([ConfigResource(ConfigResourceType.TOPIC, name) for name in names]):
        for code, message, _, name, entries in response.resources:
            _raise_for_error(code, message, name)
            settings[name] = {key: value for key, value, _, source, *_ in entries if source == SET_ON_TOPIC}
    return settings


def apply(admin: KafkaAdminClient, wanted: dict[str, dict[str, str]]) -> None:
    """Create the missing topics and change the settings that differ. Changes nothing otherwise."""
    existing = []
    for name, settings in wanted.items():
        try:
            admin.create_topics([NewTopic(name, num_partitions=1, replication_factor=1, topic_configs=settings)])
            log.info("topic_created", topic=name, settings=settings)
        except TopicAlreadyExistsError:
            existing.append(name)

    for name, current in topic_settings(admin, existing).items():
        # The request replaces every setting of the topic, so the ones set by hand go along.
        settings = {**current, **wanted[name]}
        if settings == current:
            continue
        response = admin.alter_configs([ConfigResource(ConfigResourceType.TOPIC, name, configs=settings)])
        for code, message, *_ in response.resources:
            _raise_for_error(code, message, name)
        log.info("topic_settings_changed", topic=name, before=current, after=settings)


def main() -> None:
    wanted = wanted_topics(os.environ)
    admin = KafkaAdminClient(bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"])
    try:
        apply(admin, wanted)
    finally:
        admin.close()
    log.info("topics_ready", topics=len(wanted))
