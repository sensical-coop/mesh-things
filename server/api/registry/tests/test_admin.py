"""The Django admin at /admin"""
from django.contrib import admin
from django.urls import reverse

from django.utils import timezone

from registry.models import (
    BlueprintVersion,
    Device,
    DevicePostprocessing,
    DeviceTelemetryVariant,
    Measurement,
    MeasurementType,
    Mesh,
    Owner,
    PostprocessingBlueprint,
    PostprocessingInputBinding,
    PostprocessingStep,
    StepCalibration,
    TelemetryVariant,
    TelemetryVariantMeasurement,
)

from .helpers import RegistryTestCase


class ModelStrTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner(name="Alice", email="alice-admin@example.com")
        self.mesh = Mesh.objects.create(channel_id="SensorHub", psk_b64="AAAA", owner_id=self.owner["id"])

    def test_every_model_names_itself_instead_of_the_default_object_repr(self):
        variant = TelemetryVariant.objects.create(payload_kind="telemetry:environment_metrics", name="EnvironmentMetrics")
        measurement_type = MeasurementType.objects.create(payload_kind="telemetry:environment_metrics", field_name="temperature")
        device = Device.objects.create(device_id=431637602, mesh=self.mesh, is_gateway=False, label="office node")
        link = TelemetryVariantMeasurement.objects.create(telemetry_variant=variant, measurement_type=measurement_type)
        dtv = DeviceTelemetryVariant.objects.create(device=device, telemetry_variant=variant)
        blueprint = PostprocessingBlueprint.objects.create(name="dew point", owner_id=self.owner["id"])
        version = BlueprintVersion.objects.create(blueprint=blueprint, number=1)
        measurement = Measurement.objects.create(device_telemetry_variant=dtv, measurement_type=measurement_type)
        attached = DevicePostprocessing.objects.create(device=device, blueprint_version=version)
        instances = [
            self.mesh, device, measurement_type, variant, link, dtv, blueprint, measurement, version,
            PostprocessingStep.objects.create(version=version, key="dew", order=1, function_name="dew_point"),
            attached,
            PostprocessingInputBinding.objects.create(device_postprocessing=attached, slot="t", measurement=measurement),
            StepCalibration.objects.create(
                device_postprocessing=attached, step_key="dew", function_name="dew_point", valid_from=timezone.now()
            ),
        ]
        for instance in instances:
            with self.subTest(model=type(instance).__name__):
                self.assertNotIn("object (", str(instance))
                self.assertTrue(str(instance).strip())

        cases = [
            # A device shows its node number in wire form, falling back through the names it has.
            (device, "office node (!19ba4462)"),
            (Device.objects.create(device_id=431637603, mesh=self.mesh, is_gateway=True), "gateway !19ba4463"),
            (Device.objects.create(device_id=1, mesh=self.mesh, is_gateway=False, short_name="ON"), "ON (!00000001)"),
            (measurement_type, "environment_metrics.temperature"),
            # A mesh does not repeat the channel when there is no other label.
            (self.mesh, "SensorHub"),
            (Mesh.objects.create(channel_id="LongFast", psk_b64="AAAA", label="roof", owner_id=self.owner["id"]), "roof (LongFast)"),
        ]
        for instance, expected in cases:
            with self.subTest(expected):
                self.assertEqual(str(instance), expected)


class AdminRegistrationTests(RegistryTestCase):
    def test_curated_models_are_registered_with_keys_read_only_and_their_joins_selected(self):
        registered = set(admin.site._registry)
        for model in (
            Mesh, Device, MeasurementType, TelemetryVariant, TelemetryVariantMeasurement, DeviceTelemetryVariant,
            Measurement, PostprocessingBlueprint, BlueprintVersion, DevicePostprocessing,
        ):
            with self.subTest(model=model.__name__):
                self.assertIn(model, registered)
        # A key changed here would not reach the pipeline.
        for model, field in ((Mesh, "psk_b64"), (Device, "admin_keys_b64")):
            with self.subTest(read_only=field):
                self.assertIn(field, admin.site._registry[model].readonly_fields)
                self.assertNotIn(field, admin.site._registry[model].exclude or ())
        # A name that crosses a foreign key would otherwise cost a query per row.
        for model in (Measurement, DeviceTelemetryVariant, TelemetryVariantMeasurement):
            with self.subTest(select_related=model.__name__):
                self.assertTrue(admin.site._registry[model].list_select_related)


class AdminMountTests(RegistryTestCase):
    """The admin is the one route with a trailing slash."""

    def test_admin_pages_live_under_a_slashed_prefix_reached_without_the_slash_too(self):
        self.assertEqual(reverse("admin:index"), "/admin/")
        self.assertEqual(reverse("admin:registry_device_changelist"), "/admin/registry/device/")
        resp = self.client.get("/admin")
        self.assertEqual((resp.status_code, resp["Location"]), (302, "/admin/"))

    def test_a_staff_owner_can_open_every_registered_changelist(self):
        owner = self.create_owner(name="Admin", email="admin-mount@example.com")
        account = Owner.objects.get(pk=owner["id"])
        account.is_staff = True
        account.is_superuser = True
        account.set_password(self.DEFAULT_PASSWORD)
        account.save()
        self.assertTrue(self.client.login(email=account.email, password=self.DEFAULT_PASSWORD))

        for model in admin.site._registry:
            url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                # The default repr, which is what makes an unlabelled admin unusable.
                self.assertNotIn(" object (", resp.content.decode("utf8", "replace"))
