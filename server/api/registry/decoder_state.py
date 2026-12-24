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
from django.core.exceptions import ValidationError as DjangoValidationError
from kafka import KafkaConsumer, TopicPartition

from mesh_things import node_ids

from .kafka_publisher import gateway_kafka_key, get_publisher, node_rejection_kafka_key
from .models import Device

log = structlog.get_logger()

READ_TIMEOUT_S = 60
# How long to wait for a topic's partitions: an empty answer is a failed metadata request
# as often as a missing topic, and every topic here exists once kafka-topics-init ran.
METADATA_TIMEOUT_S = 10
# The fields of a gateway record the decoder uses; the rest is bookkeeping.
GATEWAY_FIELDS = ("device_id", "mesh_id", "channel_id", "psk_b64", "protocol", "owner_id", "source_id")


def read_compacted(topic: str) -> dict[str, dict]:
    """The latest record of every live key on a compacted config topic, deletes applied.

    Raises:
        TimeoutError: The topic's partitions were not known within METADATA_TIMEOUT_S, or it
            could not be read to its end in READ_TIMEOUT_S.
    """
    consumer = KafkaConsumer(bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"], enable_auto_commit=False)
    try:
        partitions = _partitions(consumer, topic)
        consumer.assign(partitions)
        consumer.seek_to_beginning(*partitions)
        end = consumer.end_offsets(partitions)
        state: dict[str, dict] = {}
        deadline = time.monotonic() + READ_TIMEOUT_S
        while _behind(consumer, partitions, end, deadline, topic):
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


def _behind(consumer: KafkaConsumer, partitions, end: dict, deadline: float, topic: str) -> bool:
    """Whether any partition is short of its end offset.

    Each position lookup gets what is left of the read's time, so a Kafka gone mid-read
    ends in a TimeoutError instead of a lookup that waits for ever.
    """
    for tp in partitions:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        position = consumer.position(tp, timeout_ms=remaining_ms) if remaining_ms > 0 else None
        if position is None:
            raise TimeoutError(f"{topic} not read to its end in {READ_TIMEOUT_S}s")
        if position < end[tp]:
            return True
    return False


def _partitions(consumer: KafkaConsumer, topic: str) -> list[TopicPartition]:
    deadline = time.monotonic() + METADATA_TIMEOUT_S
    while True:
        partitions = consumer.partitions_for_topic(topic)
        if partitions:
            return [TopicPartition(topic, p) for p in sorted(partitions)]
        if time.monotonic() > deadline:
            raise TimeoutError(f"{topic}: no partitions known after {METADATA_TIMEOUT_S}s")
        time.sleep(1)


def _live_gateways():
    """Allowed gateways whose mesh ingests, by their key on the gateway keys topic."""
    return {
        gateway_kafka_key(device): device
        for device in Device.objects.filter(is_gateway=True, is_allowed=True).select_related("mesh")
        if not device.mesh.ingest_paused
    }


def _rejected_nodes():
    """Nodes registered rejected, by their key on the node rejections topic, as the API publishes them."""
    return {
        node_rejection_kafka_key(device): device
        for device in Device.objects.filter(is_gateway=False, is_allowed=False).select_related("mesh")
    }


def reconcile() -> dict[str, int]:
    """Publish whatever the decoder's state lacks or holds beyond the registry's; return the counts.

    Each topic is read before the registry, so anything registered while it was read is on
    the registry's side and is never taken for an extra. Each repair reads its device from
    the registry again just before it is published, which leaves only that moment open to a
    change, and the next pass puts right anything it misses.
    """
    publisher = get_publisher()

    published = read_compacted(publisher.keys_topic)
    gateways = _live_gateways()
    stale = [device for key, device in gateways.items() if _gateway_differs(published.get(key), device)]
    extra_gateways = [key for key in published if key not in gateways]
    upserted = retracted = 0
    for device in stale:
        device = _still_live_gateway(device)
        if device is not None:
            publisher.publish_gateway_upsert(device, device.mesh)
            upserted += 1
    for key in extra_gateways:
        if not _gateway_live_for(key):
            publisher.publish_key_delete(publisher.keys_topic, "gateway_key", key)
            retracted += 1

    published = read_compacted(publisher.node_rejections_topic)
    rejected = _rejected_nodes()
    missing = [device for key, device in rejected.items() if key not in published]
    extra_rejections = [key for key in published if key not in rejected]
    rejections_published = rejections_retracted = 0
    for device in missing:
        if Device.objects.filter(pk=device.pk, is_gateway=False, is_allowed=False).exists():
            publisher.publish_node_reject(device)
            rejections_published += 1
    for key in extra_rejections:
        if not _rejection_live_for(key):
            publisher.publish_key_delete(publisher.node_rejections_topic, "node_rejection", key)
            rejections_retracted += 1

    counts = {
        "gateways_published": upserted,
        "gateways_retracted": retracted,
        "rejections_published": rejections_published,
        "rejections_retracted": rejections_retracted,
    }
    if any(counts.values()):
        log.warning("decoder_state_repaired", **counts)
    return counts


def _still_live_gateway(device: Device) -> Device | None:
    """The device read again just before its upsert, if it is still an allowed gateway of an ingesting mesh."""
    current = Device.objects.select_related("mesh").filter(pk=device.pk, is_gateway=True, is_allowed=True).first()
    return current if current is not None and not current.mesh.ingest_paused else None


def _gateway_live_for(key: str) -> bool:
    """Whether the registry has, right now, an allowed gateway of an ingesting mesh under `key`."""
    device_id = node_ids.to_num(key)
    return device_id is not None and any(
        not device.mesh.ingest_paused
        for device in Device.objects.select_related("mesh").filter(device_id=device_id, is_gateway=True, is_allowed=True)
    )


def _rejection_live_for(key: str) -> bool:
    """Whether the registry has, right now, a rejected node under `key` (mesh_id:device_id)."""
    mesh_id, _, device_id = key.partition(":")
    try:
        return Device.objects.filter(
            mesh_id=mesh_id, device_id=int(device_id), is_gateway=False, is_allowed=False
        ).exists()
    except (ValueError, DjangoValidationError):
        return False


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
