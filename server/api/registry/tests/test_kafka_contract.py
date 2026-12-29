"""The Kafka events registry publishes, and the keys consumers look them up by."""
import json
from unittest.mock import MagicMock

from registry.kafka_publisher import (
    KeyEventPublisher,
    alarm_rules_kafka_key,
    device_intervals_kafka_key,
    gateway_kafka_key,
    node_rejection_kafka_key,
    postprocessing_kafka_key,
    sink_config_kafka_key,
)
from registry.models import (
    AlarmRule,
    Device,
    MeasurementType,
    Mesh,
    TelemetryVariant,
    TelemetryVariantMeasurement,
)

from .helpers import RegistryTestCase

KEYS_TOPIC = "mesh.keys.v1"
REJECTIONS_TOPIC = "mesh.node_rejections.v1"
QUALITY_CONFIG_TOPIC = "mesh.quality_config.v1"
POSTPROCESSING_CONFIG_TOPIC = "mesh.postprocessing_config.v1"
SINK_CONFIG_TOPIC = "mesh.sink_config.v1"


class KafkaContractTestCase(RegistryTestCase):
    """Real publisher, fake producer, so the bodies are what would go on the wire."""

    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = Mesh.objects.create(
            channel_id="LongFast", psk_b64="AQ==", owner_id=self.owner["id"]
        )
        self.device = Device.objects.create(device_id=431637602, mesh=self.mesh, is_gateway=True)

        publisher = KeyEventPublisher.__new__(KeyEventPublisher)
        publisher._keys_topic = KEYS_TOPIC
        publisher._node_rejections_topic = REJECTIONS_TOPIC
        publisher._quality_config_topic = QUALITY_CONFIG_TOPIC
        publisher._postprocessing_config_topic = POSTPROCESSING_CONFIG_TOPIC
        publisher._sink_config_topic = SINK_CONFIG_TOPIC
        publisher._producer = MagicMock()
        self.publisher = publisher

    def published(self):
        """(topic, key, event) of the single send made."""
        self.publisher._producer.send.assert_called_once()
        call = self.publisher._producer.send.call_args
        return call.args[0], call.kwargs["key"], call.kwargs["value"]


class GatewayKeyEventTests(KafkaContractTestCase):
    """Both decode paths key gateway state by the event key, then read psk_b64/mesh_id."""

    def test_upsert_carries_what_the_decoder_needs_to_decrypt(self):
        self.publisher.publish_gateway_upsert(self.device, self.mesh)

        topic, key, event = self.published()

        self.assertEqual(topic, KEYS_TOPIC)
        self.assertEqual(event["kind"], "gateway_key")
        self.assertEqual(event["op"], "upsert")
        # common/decode.py reads exactly these two out of the stored state.
        self.assertEqual(event["psk_b64"], "AQ==")
        self.assertEqual(event["mesh_id"], str(self.mesh.id))
        self.assertEqual(event["key"], key)

    def test_upsert_carries_the_protocol_the_decoder_decodes_with(self):
        self.publisher.publish_gateway_upsert(self.device, self.mesh)

        _, _, event = self.published()

        self.assertEqual(event["protocol"], self.mesh.protocol)

    def test_the_key_is_the_gateway_id_the_envelope_carries(self):
        """Looked up as gateway_state[ServiceEnvelope.gateway_id]: hex, not decimal."""
        self.publisher.publish_gateway_upsert(self.device, self.mesh)

        _, key, event = self.published()

        self.assertEqual(key, "!19ba4462")
        self.assertEqual(key, gateway_kafka_key(self.device))
        self.assertEqual(event["gateway_id"], key)

    def test_delete_is_a_same_key_tombstone(self):
        """A different key would leave the compacted topic serving the old PSK."""
        self.publisher.publish_gateway_upsert(self.device, self.mesh)
        _, upsert_key, _ = self.published()
        self.publisher._producer.send.reset_mock()

        self.publisher.publish_gateway_delete(self.device)
        _, delete_key, event = self.published()

        self.assertEqual(delete_key, upsert_key)
        self.assertEqual(event["op"], "delete")


class NodeRejectionEventTests(KafkaContractTestCase):
    def test_the_key_is_mesh_id_colon_device_id(self):
        """NODE_REJECTED_STATE is keyed by it; a node number alone is not unique."""
        node = Device.objects.create(device_id=7, mesh=self.mesh, is_gateway=False)

        self.publisher.publish_node_reject(node)
        topic, key, event = self.published()

        self.assertEqual(topic, REJECTIONS_TOPIC)
        self.assertEqual(key, f"{self.mesh.id}:7")
        self.assertEqual(key, node_rejection_kafka_key(node))
        self.assertEqual(event["kind"], "node_rejection")
        self.assertEqual(event["op"], "upsert")

    def test_unreject_tombstones_the_same_key(self):
        node = Device.objects.create(device_id=7, mesh=self.mesh, is_gateway=False)

        self.publisher.publish_node_unreject(node)
        _, key, event = self.published()

        self.assertEqual(key, node_rejection_kafka_key(node))
        self.assertEqual(event["op"], "delete")


class QualityConfigEventTests(KafkaContractTestCase):
    """One topic, two key shapes, told apart by `kind`."""

    def test_variant_config_is_keyed_by_channel(self):
        """Looked up by the channel computed from a reading, so "<measurement>.<field>"."""
        variant = TelemetryVariant.objects.create(
            payload_kind="telemetry:environment_metrics", default_reading_interval_seconds=900
        )
        measurement_type = MeasurementType.objects.create(
            payload_kind="telemetry:environment_metrics", field_name="temperature"
        )
        link = TelemetryVariantMeasurement.objects.create(
            telemetry_variant=variant, measurement_type=measurement_type
        )

        self.publisher.publish_variant_measurement_config(link)
        topic, key, event = self.published()

        self.assertEqual(topic, QUALITY_CONFIG_TOPIC)
        self.assertEqual(key, "environment_metrics.temperature")
        self.assertEqual(event["kind"], "variant_config")
        # The value pattern detection reads off this entry
        self.assertEqual(event["default_reading_interval_seconds"], 900)

    def test_a_computed_channels_config_keys_the_same_way(self):
        """The namespace is dropped, so every kind yields the same key shape."""
        variant = TelemetryVariant.objects.create(payload_kind="computed:quality")
        measurement_type = MeasurementType.objects.create(
            payload_kind="computed:quality", field_name="completeness_ratio"
        )
        link = TelemetryVariantMeasurement.objects.create(
            telemetry_variant=variant, measurement_type=measurement_type
        )

        self.publisher.publish_variant_measurement_config(link)
        _, key, _ = self.published()

        self.assertEqual(key, "quality.completeness_ratio")

    def test_device_intervals_are_keyed_by_mesh_and_device(self):
        """Pattern detection looks device intervals up by f"{mesh_id}:{device_id}"."""
        self.device.reading_interval_seconds = 300
        self.device.publish_interval_seconds = 900
        self.device.save()

        self.publisher.publish_device_intervals(self.device)
        topic, key, event = self.published()

        self.assertEqual(topic, QUALITY_CONFIG_TOPIC)
        self.assertEqual(key, f"{self.mesh.id}:{self.device.device_id}")
        self.assertEqual(key, device_intervals_kafka_key(self.device))
        self.assertEqual(event["kind"], "device_intervals")
        self.assertEqual(event["reading_interval_seconds"], 300)
        self.assertEqual(event["publish_interval_seconds"], 900)

    def test_the_three_key_shapes_never_collide(self):
        """They share one compacted topic."""
        channel_key = "environment_metrics.temperature"
        device_key = device_intervals_kafka_key(self.device)
        measurement_key = alarm_rules_kafka_key(self.mesh.id, self.device.device_id, channel_key)

        self.assertNotIn(":", channel_key)
        self.assertNotIn(".", device_key)
        self.assertEqual(measurement_key.count(":"), 2)
        self.assertIn(".", measurement_key)
        self.assertEqual(len({channel_key, device_key, measurement_key}), 3)

    def test_clearing_both_intervals_tombstones_the_entry(self):
        self.device.reading_interval_seconds = None
        self.device.publish_interval_seconds = None
        self.device.save()

        self.publisher.publish_device_intervals(self.device)
        _, _, event = self.published()

        self.assertEqual(event["op"], "delete")


class AlarmRulesEventTests(KafkaContractTestCase):
    """The rules pattern detection runs on one device's channel, replaced as a whole."""

    CHANNEL = "environment_metrics.wind_speed"

    def test_rules_are_keyed_by_mesh_device_and_channel_without_their_names(self):
        rule = AlarmRule(device=self.device, detector="range", severity="critical", valid_max=40.0, name="Storm at home")

        self.publisher.publish_alarm_rules(self.mesh.id, self.device.device_id, self.CHANNEL, [rule])
        topic, key, event = self.published()

        self.assertEqual(topic, QUALITY_CONFIG_TOPIC)
        self.assertEqual(key, f"{self.mesh.id}:{self.device.device_id}:{self.CHANNEL}")
        self.assertEqual(key, alarm_rules_kafka_key(self.mesh.id, self.device.device_id, self.CHANNEL))
        self.assertEqual((event["kind"], event["op"]), ("alarm_rules", "upsert"))
        self.assertEqual(
            event["rules"],
            [{"id": str(rule.id), "detector": "range", "severity": "critical",
              "valid_min": None, "valid_max": 40.0, "duration_seconds": None}],
        )
        self.assertNotIn("Storm", json.dumps(event))

    def test_no_rules_tombstones_the_entry(self):
        self.publisher.publish_alarm_rules(self.mesh.id, self.device.device_id, self.CHANNEL, [])

        _, _, event = self.published()
        self.assertEqual((event["op"], event["rules"]), ("delete", []))


class PostprocessingPlansEventTests(KafkaContractTestCase):
    """The stream job holds one entry per device and replaces it whole."""

    PLAN = {"id": "pp", "blueprint_id": "bp", "blueprint_version": 1, "tolerance_seconds": 30.0, "steps": []}

    def test_plans_are_keyed_by_mesh_and_device(self):
        self.publisher.publish_postprocessing_plans(self.device, [self.PLAN])

        topic, key, event = self.published()
        self.assertEqual(topic, POSTPROCESSING_CONFIG_TOPIC)
        self.assertEqual(key, f"{self.mesh.id}:{self.device.device_id}")
        self.assertEqual(key, postprocessing_kafka_key(self.device))
        self.assertEqual(event["kind"], "postprocessing_plans")
        self.assertEqual(event["op"], "upsert")
        self.assertEqual(event["plans"], [self.PLAN])
        self.assertEqual(event["device_id"], self.device.device_id)

    def test_no_plans_tombstones_the_entry(self):
        self.publisher.publish_postprocessing_plans(self.device, [])

        _, _, event = self.published()
        self.assertEqual(event["op"], "delete")
        self.assertEqual(event["plans"], [])

    def test_the_event_round_trips_through_json(self):
        self.publisher.publish_postprocessing_plans(self.device, [self.PLAN])

        _, _, event = self.published()
        self.assertEqual(json.loads(json.dumps(event))["plans"][0]["id"], "pp")


class DeviceSinksEventTests(KafkaContractTestCase):
    """The s3 writer, and later the sink dispatcher, key the entry the way postprocessing does."""

    def test_sinks_are_keyed_by_mesh_and_device(self):
        self.publisher.publish_device_sinks(self.mesh.id, self.device.device_id, ["archive"])

        topic, key, event = self.published()
        self.assertEqual(topic, SINK_CONFIG_TOPIC)
        self.assertEqual(key, f"{self.mesh.id}:{self.device.device_id}")
        self.assertEqual(key, sink_config_kafka_key(self.mesh.id, self.device.device_id))
        self.assertEqual(key, postprocessing_kafka_key(self.device))
        self.assertEqual((event["kind"], event["op"], event["sinks"]), ("device_sinks", "upsert", ["archive"]))
        self.assertIsInstance(event["mesh_id"], str)

    def test_no_sinks_tombstones_the_entry(self):
        self.publisher.publish_device_sinks(self.mesh.id, self.device.device_id, [])

        _, _, event = self.published()
        self.assertEqual((event["op"], event["sinks"]), ("delete", []))


class WireVocabularyTests(KafkaContractTestCase):
    """The API's uuid/node_id rename deliberately did not reach the wire format."""

    def test_events_speak_device_id_not_the_apis_node_id(self):
        for publish in (
            lambda: self.publisher.publish_gateway_upsert(self.device, self.mesh),
            lambda: self.publisher.publish_gateway_delete(self.device),
            lambda: self.publisher.publish_device_intervals(self.device),
            lambda: self.publisher.publish_postprocessing_plans(self.device, []),
            lambda: self.publisher.publish_device_sinks(self.mesh.id, self.device.device_id, []),
        ):
            with self.subTest(publish=publish):
                self.publisher._producer.send.reset_mock()
                publish()
                _, _, event = self.published()
                self.assertIn("device_id", event)
                self.assertNotIn("node_id", event)
                self.assertNotIn("uuid", event)

    def test_every_event_is_json_serialisable(self):
        """A UUID that slips in raises only at publish time, inside the request."""
        self.publisher.publish_gateway_upsert(self.device, self.mesh)
        _, _, event = self.published()

        json.dumps(event)  # would raise on a non-serialisable value
        self.assertIsInstance(event["mesh_id"], str)
