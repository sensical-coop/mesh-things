"""The topic script runs on every deploy, over topics that already exist."""
from types import SimpleNamespace

import pytest

from kafka.errors import TopicAlreadyExistsError
from pipeline import create_topics

NAMES = {
    variable: default or variable.lower() for variable, (default, _) in create_topics.TOPICS.items()
}


class FakeAdmin:
    """Topics and the settings each one overrides, as the broker keeps them."""

    def __init__(self, topics):
        self.topics = topics
        self.altered = []

    def create_topics(self, new_topics):
        for topic in new_topics:
            if topic.name in self.topics:
                raise TopicAlreadyExistsError(topic.name)
            self.topics[topic.name] = dict(topic.topic_configs)

    def describe_configs(self, resources):
        return [SimpleNamespace(resources=[
            (0, None, 2, r.name, [
                *((key, value, False, create_topics.SET_ON_TOPIC, False, []) for key, value in self.topics[r.name].items()),
                ("max.message.bytes", "1048588", False, 5, False, []),
            ])
            for r in resources
        ])]

    def alter_configs(self, resources):
        for r in resources:
            self.topics[r.name] = dict(r.configs)
            self.altered.append(r.name)
        return SimpleNamespace(resources=[(0, None, 2, r.name) for r in resources])


def test_only_what_differs_is_changed():
    wanted = create_topics.wanted_topics(NAMES)
    admin = FakeAdmin({"mesh.links.v1": {"retention.ms": "1", "segment.ms": "60000"}, "mesh.keys.v1": {"cleanup.policy": "compact"}})

    create_topics.apply(admin, wanted)

    assert admin.altered == ["mesh.links.v1"]
    assert admin.topics == {**wanted, "mesh.links.v1": {"retention.ms": "86400000", "segment.ms": "60000"}}

    create_topics.apply(admin, wanted)
    assert admin.altered == ["mesh.links.v1"]


def test_a_topic_without_a_name_stops_the_deploy():
    with pytest.raises(SystemExit, match="PROTO_DECODE__KAFKA_TOPIC"):
        create_topics.wanted_topics({**NAMES, "PROTO_DECODE__KAFKA_TOPIC": ""})
