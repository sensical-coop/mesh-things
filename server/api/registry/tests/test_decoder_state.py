"""The decoder's gateway keys and rejected nodes are repaired from the registry when they drift."""
from unittest.mock import MagicMock, patch

from registry import decoder_state
from registry.kafka_publisher import gateway_kafka_key, node_rejection_kafka_key
from registry.models import Device

from .helpers import RegistryTestCase

KEYS_TOPIC = "mesh.keys.v1"
REJECTIONS_TOPIC = "mesh.node_rejections.v1"


class DecoderStateTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.fake_publisher.keys_topic = KEYS_TOPIC
        self.fake_publisher.node_rejections_topic = REJECTIONS_TOPIC
        self.owner = owner = self.create_owner()
        self.mesh = self.create_mesh(owner)
        self.gateway = Device.objects.get(pk=self.create_gateway(owner, self.mesh, device_id=0xAABBCCDD)["uuid"])
        self.fake_publisher.reset_mock()

    def _published_gateway(self, device, **changes):
        mesh = device.mesh
        record = {
            "kind": "gateway_key", "key": gateway_kafka_key(device), "op": "upsert",
            "device_id": device.device_id, "mesh_id": str(device.mesh_id), "channel_id": mesh.channel_id,
            "psk_b64": mesh.psk_b64, "protocol": mesh.protocol, "owner_id": str(mesh.owner_id),
            "source_id": str(mesh.source_id) if mesh.source_id else None,
        }
        return {gateway_kafka_key(device): {**record, **changes}}

    def _reconcile(self, keys: dict, rejections: dict) -> dict:
        topics = {KEYS_TOPIC: keys, REJECTIONS_TOPIC: rejections}
        with patch.object(decoder_state, "read_compacted", side_effect=lambda topic: topics[topic]):
            return decoder_state.reconcile()

    def test_nothing_is_published_when_the_decoder_is_in_step(self):
        counts = self._reconcile(self._published_gateway(self.gateway), {})

        self.assertEqual(sum(counts.values()), 0)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()
        self.fake_publisher.publish_key_delete.assert_not_called()

    def test_a_missing_gateway_key_is_published_again(self):
        counts = self._reconcile({}, {})

        self.assertEqual(counts["gateways_published"], 1)
        self.assertEqual(self.fake_publisher.publish_gateway_upsert.call_args.args[0].pk, self.gateway.pk)

    def test_an_outdated_gateway_key_is_published_again(self):
        counts = self._reconcile(self._published_gateway(self.gateway, psk_b64="b2xk"), {})

        self.assertEqual(counts["gateways_published"], 1)

    def test_a_key_the_registry_has_no_gateway_for_is_retracted(self):
        keys = {**self._published_gateway(self.gateway), "!11223344": {"key": "!11223344", "op": "upsert"}}

        counts = self._reconcile(keys, {})

        self.assertEqual(counts["gateways_retracted"], 1)
        self.fake_publisher.publish_key_delete.assert_called_once_with(KEYS_TOPIC, "gateway_key", "!11223344")

    def test_a_gateway_of_a_paused_mesh_is_retracted(self):
        with patch.object(type(self.gateway.mesh), "ingest_paused", new=property(lambda mesh: True)):
            counts = self._reconcile(self._published_gateway(self.gateway), {})

        self.assertEqual(counts["gateways_retracted"], 1)
        self.fake_publisher.publish_gateway_upsert.assert_not_called()

    def test_rejections_are_added_and_retracted_to_match(self):
        node = self.create_node(self.owner, self.mesh, device_id=7)
        Device.objects.filter(pk=node["uuid"]).update(is_allowed=False)
        rejected = Device.objects.get(pk=node["uuid"])
        stale = f"{self.mesh['id']}:99"

        counts = self._reconcile(self._published_gateway(self.gateway), {stale: {"key": stale, "op": "upsert"}})

        self.assertEqual((counts["rejections_published"], counts["rejections_retracted"]), (1, 1))
        self.fake_publisher.publish_node_reject.assert_called_once()
        self.assertEqual(node_rejection_kafka_key(self.fake_publisher.publish_node_reject.call_args.args[0]),
                         node_rejection_kafka_key(rejected))
        self.fake_publisher.publish_key_delete.assert_any_call(REJECTIONS_TOPIC, "node_rejection", stale)

    def test_a_rejected_gateway_gets_no_node_rejection(self):
        Device.objects.filter(pk=self.gateway.pk).update(is_allowed=False)

        counts = self._reconcile({}, {})

        self.assertEqual(counts["rejections_published"], 0)
        self.fake_publisher.publish_node_reject.assert_not_called()

    def test_a_gateway_registered_while_the_topic_is_read_is_not_retracted(self):
        def read(topic):
            if topic != KEYS_TOPIC:
                return {}
            # Registered, and published by the API, while the topic was being read.
            new = Device.objects.get(pk=self.create_gateway(self.owner, self.mesh, device_id=0x11223344)["uuid"])
            return {**self._published_gateway(self.gateway), **self._published_gateway(new)}

        with patch.object(decoder_state, "read_compacted", side_effect=read):
            counts = decoder_state.reconcile()

        self.assertEqual(counts["gateways_retracted"], 0)
        self.fake_publisher.publish_key_delete.assert_not_called()

    def test_a_gateway_disallowed_while_the_repairs_are_published_is_not_published(self):
        second = Device.objects.get(pk=self.create_gateway(self.owner, self.mesh, device_id=0x11223344)["uuid"])
        self.fake_publisher.reset_mock()
        # The first upsert waits on Kafka while the owner disallows the other gateway.
        self.fake_publisher.publish_gateway_upsert.side_effect = (
            lambda device, mesh: Device.objects.filter(pk__in=[self.gateway.pk, second.pk])
            .exclude(pk=device.pk)
            .update(is_allowed=False)
        )

        counts = self._reconcile({}, {})

        self.assertEqual(counts["gateways_published"], 1)
        self.fake_publisher.publish_gateway_upsert.assert_called_once()

    def test_a_position_lookup_that_times_out_ends_the_read(self):
        consumer = MagicMock()
        consumer.position.return_value = None
        tp = decoder_state.TopicPartition(KEYS_TOPIC, 0)

        with self.assertRaises(TimeoutError):
            decoder_state._behind(consumer, [tp], {tp: 10}, decoder_state.time.monotonic() + 5, KEYS_TOPIC)
        self.assertGreater(consumer.position.call_args.kwargs["timeout_ms"], 0)

    def test_a_topic_with_no_partitions_known_is_a_failed_read(self):
        consumer = MagicMock()
        consumer.partitions_for_topic.return_value = set()

        with patch.object(decoder_state, "METADATA_TIMEOUT_S", 0), patch.object(decoder_state.time, "sleep"):
            with self.assertRaises(TimeoutError):
                decoder_state._partitions(consumer, KEYS_TOPIC)

    def test_the_lifecycle_pass_survives_kafka_being_away(self):
        with patch.object(decoder_state, "read_compacted", side_effect=OSError("kafka down")):
            self.assertEqual(decoder_state.reconcile_quietly(), 0)
