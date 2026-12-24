"""Background worker: upserts a Device row per mesh.devices.v1 sighting

  python manage.py consume_device_sightings
"""
import json
import os

import structlog
from django.core.management.base import BaseCommand
from django.utils import timezone
from kafka import KafkaConsumer

from mesh_things import protocols

from registry import plans
from registry.consumer_loop import consume_forever
from registry.kafka_publisher import get_publisher
from registry.models import Device, Mesh

log = structlog.get_logger()


class Command(BaseCommand):
    help = "Consume mesh.devices.v1 and upsert Device rows"

    def handle(self, *args, **options):
        bootstrap_servers = os.environ["KAFKA_BOOTSTRAP"]
        topic = os.environ.get("REGISTRY__DEVICES_KAFKA_TOPIC", "mesh.devices.v1")
        consumer = KafkaConsumer(
            bootstrap_servers=bootstrap_servers,
            group_id="registry-device-catalog-group",
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        consumer.subscribe([topic])
        log.info("Starting device-sightings consumer", topic=topic)
        consume_forever(consumer, self._handle_record, "upsert device sighting")

    @staticmethod
    def _handle_record(value: bytes) -> None:
        event = json.loads(value)
        if event.get("op") == "upsert":
            Command._upsert(event)

    @staticmethod
    def _register(mesh: Mesh, device_id: int) -> Device:
        """Register a newly heard node, rejected when its owner's plan has no room for another device."""
        allowed = plans.has_room(mesh.owner, "active_devices")
        # is_gateway defaults to False on the model (an auto-discovered sighting is always a node).
        device, created = Device.objects.get_or_create(mesh=mesh, device_id=device_id, defaults={"is_allowed": allowed})
        # Registered allowed by someone else in between: theirs stands.
        if allowed or not created:
            return device
        log.info("Device registered rejected, plan limit reached", mesh_id=str(mesh.id), device_id=device_id)
        try:
            get_publisher().publish_node_reject(device)
        except Exception as e:
            # Repaired by the lifecycle pass that reconciles the decoder's rejections with the registry.
            log.warning("plan_limit_reject_publish_failed", device_id=device_id, error=str(e))
        try:
            plans.note_device_limit(mesh.owner, mesh, device_id)
        except Exception as e:
            log.warning("plan_limit_email_failed", owner_id=str(mesh.owner_id), error=str(e))
        return device

    @staticmethod
    def _upsert(event: dict) -> None:
        try:
            mesh = Mesh.objects.get(pk=event["mesh_id"])
        except (Mesh.DoesNotExist, ValueError):
            return
        device = Device.objects.filter(mesh=mesh, device_id=int(event["device_id"])).first()
        if device is None:
            device = Command._register(mesh, int(event["device_id"]))
        device.last_seen = timezone.now()
        update_fields = ["last_seen"]
        if "latitude" in event and "longitude" in event and not device.location_overridden:
            device.latitude = event["latitude"]
            device.longitude = event["longitude"]
            update_fields += ["latitude", "longitude"]
        if not device.nodeinfo_overridden:
            for key in ("name", "short_name", "hardware_type", "role"):
                if key in event:
                    setattr(device, key, event[key])
                    update_fields.append(key)
        if "firmware_version" in event:
            device.firmware_version = event["firmware_version"]
            device.firmware_seen_at = device.last_seen
            update_fields += ["firmware_version", "firmware_seen_at"]
        for key in ("region", "modem_preset"):
            if key in event:
                setattr(device, key, event[key])
                update_fields.append(key)
        needs = event.get("needs_protocol")
        if needs and (device.observed_protocol is None or protocols.is_newer(needs, device.observed_protocol)):
            device.observed_protocol = needs
            device.observed_protocol_at = device.last_seen
            update_fields += ["observed_protocol", "observed_protocol_at"]
        elif needs and needs == device.observed_protocol:
            device.observed_protocol_at = device.last_seen
            update_fields.append("observed_protocol_at")
        device.save(update_fields=update_fields)
