"""Gateway config from mesh.keys.v1 and mesh.node_rejections.v1, replayed from the compacted topics."""
import json

import structlog
from kafka import KafkaConsumer, TopicPartition

from common.decode import gateway_entry

log = structlog.get_logger()


def apply_config_event(gateway_state: dict, rejected_nodes: set, is_rejection: bool, value: bytes) -> None:
    """Apply one record from either config topic. A delete is a same-key tombstone."""
    event = json.loads(value)
    key = event.get("key")
    if not key:
        return
    if is_rejection:
        if event.get("op") == "delete":
            rejected_nodes.discard(key)
        else:
            rejected_nodes.add(key)
    elif event.get("op") == "delete":
        gateway_state.pop(key, None)
    else:
        gateway_state[key] = gateway_entry(event)


def replay_consumer(bootstrap_servers: str, *topics: str) -> KafkaConsumer:
    """A consumer positioned at the start of every partition of one or more compacted topics.

    It has no group, so each process reads the whole topics rather than a share of them,
    and rebuilds its state from the start after every restart.
    """
    consumer = KafkaConsumer(bootstrap_servers=bootstrap_servers, group_id=None, enable_auto_commit=False)
    partitions = []
    for topic in topics:
        found = consumer.partitions_for_topic(topic)
        # Replaying nothing would leave a gate built on this state open, so fail and be restarted.
        if not found:
            raise RuntimeError(f"Topic {topic} has no partitions")
        partitions += [TopicPartition(topic, p) for p in sorted(found)]
    consumer.assign(partitions)
    consumer.seek_to_beginning(*partitions)
    return consumer


def replay_to_end(consumer: KafkaConsumer, on_record) -> int:
    """Poll until every assigned partition reaches the end it had when this was called.

    Returns the number of records read.
    """
    partitions = consumer.assignment()
    end = consumer.end_offsets(list(partitions))
    read = 0
    while True:
        for records in consumer.poll(timeout_ms=1000).values():
            for record in records:
                read += 1
                try:
                    on_record(record)
                except Exception as e:
                    log.exception("Bad config message skipped", exc_info=e)
        # kafka-python's position() blocks until a poll has resolved the seek to the beginning.
        if all(consumer.position(tp) >= end[tp] for tp in partitions):
            return read
