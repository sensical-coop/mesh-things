"""Bring the decoder's gateway keys and rejected nodes back in line with the registry.

A change of role or allowed state retracts a device's old decoder state and then
publishes the new one. If Kafka fails in between, the database rolls back but the
decoder can keep half of the change, such as a gateway's key gone while it is still
allowed. Both topics are compacted, so reading them to the end gives exactly the state
the decoder rebuilds on start. Each data lifecycle pass compares it with the registry and
publishes only the differences.
"""
import json
import os
import time

import structlog
from kafka import KafkaConsumer, TopicPartition

from .kafka_publisher import gateway_kafka_key, get_publisher, node_rejection_kafka_key
from .models import Device

log = structlog.get_logger()

READ_TIMEOUT_S = 60
# The fields of a gateway record the decoder uses; the rest is bookkeeping.
GATEWAY_FIELDS = ("device_id", "mesh_id", "channel_id", "psk_b64", "protocol", "owner_id", "source_id")


def read_compacted(topic: str) -> dict[str, dict]:
    """The latest record of every live key on a compacted config topic, deletes applied.

    Raises:
        TimeoutError: The topic could not be read to its end in READ_TIMEOUT_S.
    """
    consumer = KafkaConsumer(bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"], enable_auto_commit=False)
    try:
        partitions = [TopicPartition(topic, p) for p in sorted(consumer.partitions_for_topic(topic) or ())]
        if not partitions:
            return {}
        consumer.assign(partitions)
        consumer.seek_to_beginning(*partitions)
        end = consumer.end_offsets(partitions)
        state: dict[str, dict] = {}
        deadline = time.monotonic() + READ_TIMEOUT_S
        while any(consumer.position(tp) < end[tp] for tp in partitions):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{topic} not read to its end in {READ_TIMEOUT_S}s")
            for records in consumer.poll(timeout_ms=1000).values():
                for record in records:
                    key = record.key.decode() if record.key else None
                    event = json.loads(record.value) if record.value else None
                    if event is not None:
                        key = event.get("key") or key
                    if not key:
                        continue
                    if event is None or event.get("op") == "delete":
                        state.pop(key, None)
                    else:
                        state[key] = event
        return state
    finally:
        consumer.close()


def reconcile() -> dict[str, int]:
    """Publish whatever the decoder's state lacks or holds beyond the registry's; return the counts."""
    publisher = get_publisher()

    gateways = {
        gateway_kafka_key(device): device
        for device in Device.objects.filter(is_gateway=True, is_allowed=True).select_related("mesh")
        if not device.mesh.ingest_paused
    }
    published = read_compacted(publisher.keys_topic)
    stale = [key for key, device in gateways.items() if _gateway_differs(published.get(key), device)]
    for key in stale:
        publisher.publish_gateway_upsert(gateways[key], gateways[key].mesh)
    extra_gateways = [key for key in published if key not in gateways]
    for key in extra_gateways:
        publisher.publish_key_delete(publisher.keys_topic, "gateway_key", key)

    rejected = {node_rejection_kafka_key(device): device for device in Device.objects.filter(is_allowed=False)}
    published = read_compacted(publisher.node_rejections_topic)
    missing = [key for key in rejected if key not in published]
    for key in missing:
        publisher.publish_node_reject(rejected[key])
    extra_rejections = [key for key in published if key not in rejected]
    for key in extra_rejections:
        publisher.publish_key_delete(publisher.node_rejections_topic, "node_rejection", key)

    counts = {
        "gateways_published": len(stale),
        "gateways_retracted": len(extra_gateways),
        "rejections_published": len(missing),
        "rejections_retracted": len(extra_rejections),
    }
    if any(counts.values()):
        log.warning("decoder_state_repaired", **counts)
    return counts


def _gateway_differs(record: dict | None, device: Device) -> bool:
    if record is None:
        return True
    mesh = device.mesh
    expected = {
        "device_id": device.device_id,
        "mesh_id": str(device.mesh_id),
        "channel_id": mesh.channel_id,
        "psk_b64": mesh.psk_b64,
        "protocol": mesh.protocol,
        "owner_id": str(mesh.owner_id),
        "source_id": str(mesh.source_id) if mesh.source_id else None,
    }
    return any(record.get(field) != expected[field] for field in GATEWAY_FIELDS)


def reconcile_quietly() -> int:
    """reconcile() for the lifecycle pass: the number of repairs, or 0 when Kafka is unavailable."""
    try:
        return sum(reconcile().values())
    except Exception as e:
        log.warning("decoder_state_reconcile_failed", error=str(e))
        return 0
