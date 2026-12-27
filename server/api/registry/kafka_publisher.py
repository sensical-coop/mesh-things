import json
import os
from collections import defaultdict
from datetime import datetime, timezone

import structlog
from kafka import KafkaProducer

from mesh_things import node_ids

# Definition of the "<measurement>.<field>"
from mesh_things.channels import channel_name
from mesh_things.detectors import SEVERITIES, STREAM_DETECTORS

from .models import AlarmRule, Device, Mesh

log = structlog.get_logger()


def gateway_kafka_key(device: Device) -> str:
    """Return the gateway's key, which must match ServiceEnvelope.gateway_id."""
    return node_ids.to_hex(device.device_id)


def node_rejection_kafka_key(device: Device) -> str:
    """Compound mesh_id:device_id key, the form the decoder looks rejected nodes up by."""
    return f"{device.mesh_id}:{device.device_id}"


def device_intervals_kafka_key(device: Device) -> str:
    return f"{device.mesh_id}:{device.device_id}"


def alarm_rules_kafka_key(mesh_id, device_id: int, channel: str) -> str:
    return f"{mesh_id}:{device_id}:{channel}"


def postprocessing_kafka_key(device: Device) -> str:
    return f"{device.mesh_id}:{device.device_id}"


def sink_config_kafka_key(mesh_id, device_id: int) -> str:
    return f"{mesh_id}:{device_id}"


def mesh_sink_config_kafka_key(mesh_id) -> str:
    return f"mesh:{mesh_id}"


class KeyEventPublisher:
    """Publishes to mesh.keys.v1, mesh.node_rejections.v1, mesh.quality_config.v1,
    mesh.postprocessing_config.v1 and mesh.sink_config.v1."""

    def __init__(
        self,
        bootstrap_servers: str,
        keys_topic: str,
        node_rejections_topic: str,
        quality_config_topic: str,
        postprocessing_config_topic: str,
        sink_config_topic: str,
    ):
        self._keys_topic = keys_topic
        self._node_rejections_topic = node_rejections_topic
        self._quality_config_topic = quality_config_topic
        self._postprocessing_config_topic = postprocessing_config_topic
        self._sink_config_topic = sink_config_topic
        self._producer = KafkaProducer(
            bootstrap_servers=bootstrap_servers,
            value_serializer=lambda v: json.dumps(v).encode("utf-8"),
            key_serializer=lambda k: k.encode("utf-8"),
        )

    @property
    def keys_topic(self) -> str:
        return self._keys_topic

    @property
    def node_rejections_topic(self) -> str:
        return self._node_rejections_topic

    def publish_key_delete(self, topic: str, kind: str, key: str) -> None:
        """Delete a key the registry holds no device for any more, as the decoder reads a delete: by key alone."""
        event = {"kind": kind, "key": key, "op": "delete", "updated_at": datetime.now(timezone.utc).isoformat()}
        future = self._producer.send(topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published key delete", topic=topic, key=key)

    def publish_gateway_upsert(self, device: Device, mesh: Mesh) -> None:
        """psk_b64/channel_id/source_id/protocol come from the mesh"""
        key = gateway_kafka_key(device)
        event = {
            "kind": "gateway_key",
            "key": key,
            "gateway_id": key,
            "device_id": device.device_id,
            "mesh_id": str(device.mesh_id),
            "channel_id": mesh.channel_id,
            "psk_b64": mesh.psk_b64,
            "protocol": mesh.protocol,
            "owner_id": str(mesh.owner_id),
            # Null for the instance's own broker. The MQTT bridge only accepts the gateway through this source.
            "source_id": str(mesh.source_id) if mesh.source_id else None,
            "op": "upsert",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._keys_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published gateway upsert", key=key)

    def publish_gateway_delete(self, device: Device) -> None:
        key = gateway_kafka_key(device)
        event = {
            "kind": "gateway_key",
            "key": key,
            "gateway_id": key,
            "device_id": device.device_id,
            "mesh_id": str(device.mesh_id),
            "op": "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._keys_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published gateway delete", key=key)

    def publish_node_reject(self, device: Device) -> None:
        """Adds device_id to the mesh's reject-list broadcast state to
        stops attempting to decrypt this device's future packets."""
        key = node_rejection_kafka_key(device)
        event = {
            "kind": "node_rejection",
            "key": key,
            "mesh_id": str(device.mesh_id),
            "device_id": device.device_id,
            "op": "upsert",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._node_rejections_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published node rejection", key=key)

    def publish_node_unreject(self, device: Device) -> None:
        """Removes device_id from the reject-list"""
        key = node_rejection_kafka_key(device)
        event = {
            "kind": "node_rejection",
            "key": key,
            "mesh_id": str(device.mesh_id),
            "device_id": device.device_id,
            "op": "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._node_rejections_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published node unreject", key=key)

    def publish_variant_measurement_config(self, link) -> None:
        """Publish the expected reading interval of a variant's channel."""
        key = channel_name(link.measurement_type.payload_kind, link.measurement_type.field_name)
        event = {
            "kind": "variant_config",
            "key": key,
            "payload_kind": link.measurement_type.payload_kind,
            "field_name": link.measurement_type.field_name,
            "default_reading_interval_seconds": link.telemetry_variant.default_reading_interval_seconds,
            "op": "upsert",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._quality_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published variant measurement config", key=key)

    def publish_alarm_rules(self, mesh_id, device_id: int, channel: str, rules: list[AlarmRule]) -> None:
        """Publish the rules the stream checks on a channel, replacing the previous ones."""
        key = alarm_rules_kafka_key(mesh_id, device_id, channel)
        event = {
            "kind": "alarm_rules",
            "key": key,
            "mesh_id": str(mesh_id),
            "device_id": device_id,
            "channel": channel,
            "rules": [
                {
                    "id": str(rule.id),
                    "detector": rule.detector,
                    "severity": rule.severity,
                    "valid_min": rule.valid_min,
                    "valid_max": rule.valid_max,
                    "duration_seconds": rule.duration_seconds,
                }
                for rule in rules
            ],
            "op": "upsert" if rules else "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._quality_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published alarm rules", key=key, rules=len(rules))

    def publish_device_intervals(self, device: Device) -> None:
        """Publish device's own reading/publish intervals."""
        key = device_intervals_kafka_key(device)
        cleared = device.reading_interval_seconds is None and device.publish_interval_seconds is None
        event = {
            "kind": "device_intervals",
            "key": key,
            "mesh_id": str(device.mesh_id),
            "device_id": device.device_id,
            "reading_interval_seconds": device.reading_interval_seconds,
            "publish_interval_seconds": device.publish_interval_seconds,
            "op": "delete" if cleared else "upsert",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._quality_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published device intervals", key=key)

    def publish_postprocessing_plans(self, device: Device, plans: list[dict]) -> None:
        """Replace every plan the stream job runs for this device. An empty list
        stops postprocessing on it."""
        key = postprocessing_kafka_key(device)
        event = {
            "kind": "postprocessing_plans",
            "key": key,
            "mesh_id": str(device.mesh_id),
            "device_id": device.device_id,
            "plans": plans,
            "op": "upsert" if plans else "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._postprocessing_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published postprocessing plans", key=key, plans=len(plans))

    def publish_device_sinks(self, mesh_id, device_id: int, sinks: list[str]) -> None:
        """Replace the sinks a device's readings are sent to. An empty list sends them nowhere."""
        key = sink_config_kafka_key(mesh_id, device_id)
        event = {
            "kind": "device_sinks",
            "key": key,
            "mesh_id": str(mesh_id),
            "device_id": device_id,
            "sinks": sinks,
            "op": "upsert" if sinks else "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._sink_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published device sinks", key=key, sinks=sinks)

    def publish_mesh_sinks(self, mesh_id, sinks: list[str]) -> None:
        """Replace the sinks every node of a mesh is sent to, on top of each device's own."""
        key = mesh_sink_config_kafka_key(mesh_id)
        event = {
            "kind": "mesh_sinks",
            "key": key,
            "mesh_id": str(mesh_id),
            "sinks": sinks,
            "op": "upsert" if sinks else "delete",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._sink_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published mesh sinks", key=key, sinks=sinks)

    def publish_sink(self, sink_id, streams: list[str] | None) -> None:
        """Replace which streams an MQTT sink carries. None removes the sink."""
        key = f"sink:{sink_id}"
        event = {
            "kind": "sink",
            "key": key,
            "sink_id": str(sink_id),
            "streams": streams or [],
            "op": "delete" if streams is None else "upsert",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        future = self._producer.send(self._sink_config_topic, key=key, value=event)
        future.get(timeout=10)
        log.info("Published sink", key=key, streams=streams)

    def close(self) -> None:
        self._producer.flush()
        self._producer.close()


_publisher: KeyEventPublisher | None = None


def get_publisher() -> KeyEventPublisher:
    """For gunicorn workers."""
    global _publisher
    if _publisher is None:
        _publisher = KeyEventPublisher(
            bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"],
            keys_topic=os.environ.get("REGISTRY__KAFKA_TOPIC", "mesh.keys.v1"),
            node_rejections_topic=os.environ.get(
                "REGISTRY__NODE_REJECTIONS_KAFKA_TOPIC", "mesh.node_rejections.v1"
            ),
            quality_config_topic=os.environ.get("REGISTRY__QUALITY_CONFIG_KAFKA_TOPIC", "mesh.quality_config.v1"),
            postprocessing_config_topic=os.environ.get(
                "REGISTRY__POSTPROCESSING_CONFIG_KAFKA_TOPIC", "mesh.postprocessing_config.v1"
            ),
            sink_config_topic=os.environ.get("REGISTRY__SINK_CONFIG_KAFKA_TOPIC", "mesh.sink_config.v1"),
        )
    return _publisher


def active_stream_rules(**device_filter) -> dict[tuple, list[AlarmRule]]:
    """The rules the stream checks, by (mesh_id, device_id, channel), critical ones first.

    Only those of allowed registrations: a rejected one can share its mesh and node number,
    and so its Kafka key, with the allowed one.
    """
    rules = AlarmRule.objects.filter(
        device__is_allowed=True,
        is_enabled=True,
        detector__in=STREAM_DETECTORS,
        **{f"device__{field}": value for field, value in device_filter.items()},
    ).select_related("device", "measurement__measurement_type")
    by_channel = defaultdict(list)
    for rule in sorted(rules, key=lambda rule: SEVERITIES.index(rule.severity)):
        by_channel[rule.device.mesh_id, rule.device.device_id, rule.channel].append(rule)
    return dict(by_channel)


def lock_node(mesh_id, device_id: int) -> list[Device]:
    """Lock every registration of a node until the transaction ends.

    They share their Kafka keys, so whoever changes or publishes their rules holds this lock
    from the read to the publication, or an older state could reach the stream last.
    """
    nodes = Device.objects.filter(mesh_id=mesh_id, device_id=device_id)
    return list(nodes.select_for_update(no_key=True).order_by("pk"))


def publish_channel_rules(publisher: KeyEventPublisher, mesh_id, device_id: int, channels: list[str]) -> None:
    """Publish the current rules of some channels of a node. A channel without any is published as a delete."""
    if not channels:
        return
    active = active_stream_rules(mesh_id=mesh_id, device_id=device_id)
    for channel in channels:
        publisher.publish_alarm_rules(mesh_id, device_id, channel, active.get((mesh_id, device_id, channel), []))


def publish_gateway_state(publisher: KeyEventPublisher, device: Device, mesh: Mesh) -> None:
    """Register an allowed gateway with the decoder, or deregister it while its mesh's ingest is paused."""
    if mesh.ingest_paused:
        publisher.publish_gateway_delete(device)
    else:
        publisher.publish_gateway_upsert(device, mesh)
