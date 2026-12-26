"""Which saved mesh stats state a restarting writer takes back."""
import json

from writer.mesh_stats_writer import usable_snapshot

TOPIC = "mesh.traffic.v1"


def _saved(topic=TOPIC, read_to=((0, 100),)):
    return json.dumps({"topic": topic, "read_to": [list(p) for p in read_to]})


def test_the_state_is_taken_back_when_kafka_has_not_committed_past_it():
    assert usable_snapshot(_saved(), TOPIC, lambda partition: 90)["read_to"] == [[0, 100]]
    assert usable_snapshot(_saved(), TOPIC, lambda partition: 100) is not None
    assert usable_snapshot(_saved(), TOPIC, lambda partition: None) is not None


def test_a_state_from_another_topic_or_behind_the_commits_is_dropped():
    assert usable_snapshot(None, TOPIC, lambda partition: None) is None
    assert usable_snapshot(_saved(topic="mesh.traffic.old"), TOPIC, lambda partition: None) is None
    # Saved before the topic was recorded with it.
    assert usable_snapshot(json.dumps({"read_to": [[0, 100]]}), TOPIC, lambda partition: None) is None
    # Another writer committed past it on one of the partitions.
    commits = {0: 100, 1: 51}
    assert usable_snapshot(_saved(read_to=((0, 100), (1, 50))), TOPIC, commits.get) is None
