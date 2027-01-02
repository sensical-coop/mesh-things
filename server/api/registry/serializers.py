import math
import unicodedata
from datetime import datetime, timedelta
from fnmatch import fnmatch
from urllib.parse import urlsplit

from django.conf import settings

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from mesh_things import detectors, protocols
from mesh_things import streams as sink_streams
from mesh_things.channels import channel_name, origin_of
from mesh_things.codec import is_well_known_psk
from mesh_things.env import env_str

from common import sinks as sink_names
from common import sources as source_names
from common.algorithms import validate_calibration, validate_step

from .broker_hosts import is_own_broker
from .broker_hosts import refusal as broker_refusal
from .emailing import ALARM_EMAIL_COOLDOWN_MAX_SECONDS
from . import postprocessing
from .terms import DEFAULT_LOCALE, LOCALES, VERSIONS, is_current, terms_enforced
from .models import (
    AlarmRule,
    ApiKey,
    BlueprintVersion,
    RfLinkSource,
    Device,
    DevicePostprocessing,
    DeviceTelemetryVariant,
    Measurement,
    MeasurementType,
    Mesh,
    OperatorRequest,
    PLAN_MONTHS_MAX,
    Plan,
    PlanLimitHit,
    PlanLimitKind,
    PlanRequest,
    Owner,
    OwnerRole,
    PostprocessingBackfill,
    PostprocessingBlueprint,
    PostprocessingStep,
    StepCalibration,
    DataDeletion,
    Sink,
    Source,
    TermsKind,
    TelemetryVariant,
    TelemetryVariantMeasurement,
    with_device_counts,
)


class OwnerPublicSerializer(serializers.ModelSerializer):
    """Public directory"""

    class Meta:
        model = Owner
        fields = ["id", "name", "created_at"]
        read_only_fields = fields


class EmailStatusSerializer(serializers.Serializer):
    ok = serializers.BooleanField(help_text="False while the most recent email failed to send.")
    last_sent_at = serializers.DateTimeField(allow_null=True)
    last_sent_template = serializers.CharField(allow_null=True, help_text="Template of the email, such as `quality_alarm`.")
    last_failed_at = serializers.DateTimeField(allow_null=True)
    last_failed_template = serializers.CharField(allow_null=True)
    last_error = serializers.CharField(allow_null=True)
    sent_24h = serializers.IntegerField()
    failed_24h = serializers.IntegerField()


class MetricsResponseSerializer(serializers.Serializer):
    devices = serializers.IntegerField()
    owners = serializers.IntegerField()
    meshes = serializers.IntegerField()
    active_gateways = serializers.IntegerField()


class _TermsAcceptanceInputMixin(serializers.Serializer):
    """Accepting the current terms of `terms_kind`."""

    terms_kind: str

    # Not required in the schema, since an instance without terms takes none; enforced below.
    terms_version = serializers.CharField(
        write_only=True,
        required=False,
        help_text=(
            "Version of the terms accepted, as served by the terms endpoint. "
            "Required unless the instance does not enforce terms."
        ),
    )
    terms_locale = serializers.ChoiceField(
        choices=LOCALES,
        write_only=True,
        required=False,
        default=DEFAULT_LOCALE,
        help_text="Locale the terms were shown in.",
    )

    def to_internal_value(self, data):
        missing = terms_enforced() and hasattr(data, "get") and data.get("terms_version") is None
        required = {"terms_version": [self.fields["terms_version"].error_messages["required"]]}
        try:
            attrs = super().to_internal_value(data)
        except serializers.ValidationError as e:
            if missing and isinstance(e.detail, dict):
                e.detail.setdefault("terms_version", required["terms_version"])
            raise
        if missing:
            raise serializers.ValidationError(required)
        return attrs

    def validate_terms_version(self, value):
        if not terms_enforced():
            return value
        if value != VERSIONS[self.terms_kind]:
            raise serializers.ValidationError("These terms are out of date. Load the current terms and accept them again.")
        return value


class OwnerReadSerializer(serializers.ModelSerializer):
    """The full record, for the owner themselves and for superusers.

    `last_login` tracks session sign-ins (signup and password login) only: a
    bearer-key request never updates it.
    """

    class Meta:
        model = Owner
        fields = [
            "id",
            "name",
            "email",
            "is_superuser",
            "is_staff",
            "role",
            "is_active",
            "email_verified_at",
            "email_verification_sent_at",
            "last_login",
            "created_at",
            "alarm_email_cooldown_seconds",
            "status_alerts_enabled",
            "source_rate_alerts_enabled",
            "terms_accepted_version",
            "terms_accepted_at",
        ]
        read_only_fields = fields

    terms_accepted_version = serializers.SerializerMethodField()
    terms_accepted_at = serializers.SerializerMethodField()

    def get_terms_accepted_version(self, instance) -> str | None:
        """Version of the account terms last accepted. Null if never accepted. They never lapse."""
        acceptance = instance.current_account_acceptance
        return acceptance.terms_version if acceptance else None

    def get_terms_accepted_at(self, instance) -> datetime | None:
        """When the account terms were last accepted. Null if never accepted."""
        acceptance = instance.current_account_acceptance
        return acceptance.accepted_at if acceptance else None


class _ReturnPathInputMixin(serializers.Serializer):
    next = serializers.CharField(
        required=False,
        write_only=True,
        help_text=(
            "Frontend page the verification link sends the owner to once verified, for "
            "example `/start` to resume the onboarding. Only the paths this instance allows "
            "are accepted."
        ),
    )

    def validate_next(self, value):
        if value not in settings.FRONTEND_RETURN_PATHS:
            raise serializers.ValidationError("This page is not an allowed return path.")
        return value


class ResendVerificationSerializer(_ReturnPathInputMixin):
    pass


class OwnerCreateSerializer(_ReturnPathInputMixin, _TermsAcceptanceInputMixin, serializers.ModelSerializer):
    terms_kind = TermsKind.ACCOUNT

    email = serializers.EmailField(validators=[])
    password = serializers.CharField(write_only=True)

    class Meta:
        model = Owner
        fields = ["name", "email", "password", "terms_version", "terms_locale", "next"]

    def validate(self, attrs):
        try:
            validate_password(attrs["password"], user=Owner(email=attrs.get("email"), name=attrs.get("name")))
        except DjangoValidationError as e:
            raise serializers.ValidationError({"password": list(e.messages)})
        return attrs


class OwnerUpdateSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(validators=[], required=False)

    class Meta:
        model = Owner
        fields = ["name", "email", "alarm_email_cooldown_seconds", "status_alerts_enabled", "source_rate_alerts_enabled"]
        extra_kwargs = {
            "name": {"required": False},
            "status_alerts_enabled": {
                "help_text": (
                    "Email me when a source I created stays disconnected or stops receiving messages, "
                    "a sink I created with meshes or devices attached has nobody connected, or a device "
                    "on a mesh I own runs a newer protocol than the mesh declares. Off by default. "
                    "Superusers are always emailed about silent sources."
                )
            },
            "source_rate_alerts_enabled": {
                "help_text": (
                    "Email me when a source I created stays busier than this instance allows, in "
                    "messages per second averaged over an hour. Off by default. Superusers are "
                    "always emailed."
                )
            },
        }

    def validate_alarm_email_cooldown_seconds(self, value):
        if value is not None and value > ALARM_EMAIL_COOLDOWN_MAX_SECONDS:
            raise serializers.ValidationError(
                f"Must be at most {ALARM_EMAIL_COOLDOWN_MAX_SECONDS} seconds (30 days), "
                "or null to use the server default."
            )
        return value


class OwnerRoleSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=OwnerRole.choices)


class OperatorRequestCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = OperatorRequest
        fields = ["reason"]
        extra_kwargs = {"reason": {"help_text": "Reason the operator role is needed. Shown to superusers."}}


class OperatorRequestSerializer(serializers.ModelSerializer):
    """An operator request as its requester sees it."""

    class Meta:
        model = OperatorRequest
        fields = ["id", "reason", "status", "decision_note", "decided_at", "created_at"]
        read_only_fields = fields


class OperatorRequestAdminSerializer(OperatorRequestSerializer):
    """An operator request as a superuser sees it."""

    owner_id = serializers.UUIDField(read_only=True)
    owner_name = serializers.CharField(source="owner.name", read_only=True)
    owner_email = serializers.EmailField(source="owner.email", read_only=True)
    decided_by_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta(OperatorRequestSerializer.Meta):
        fields = OperatorRequestSerializer.Meta.fields + ["owner_id", "owner_name", "owner_email", "decided_by_id"]
        read_only_fields = fields


class OperatorRequestDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approve", "reject"])
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)


_LIMIT_HELP = "Null is unlimited."
# The largest value PostgreSQL's integer columns hold.
_LIMIT_MAX = 2_147_483_647


class PlanSerializer(serializers.ModelSerializer):
    max_meshes = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, help_text=_LIMIT_HELP)
    max_active_devices = serializers.IntegerField(
        allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False,
        help_text="Allowed devices heard or registered within the active period. Null is unlimited.",
    )
    max_sources = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, help_text=_LIMIT_HELP)
    max_sinks = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, help_text=_LIMIT_HELP)
    retention_days = serializers.IntegerField(
        allow_null=True, min_value=1, max_value=36500, required=False,
        help_text=(
            "Readings older than this many days are deleted, daily, from the meshes of accounts on the "
            "plan, in the time-series store and the archive. Null keeps them for as long as the terms do."
        ),
    )
    monthly_price = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=0, allow_null=True, required=False,
        help_text="Euros per month, without VAT. Null is agreed with each account.",
    )
    yearly_price = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=0, allow_null=True, required=False,
        help_text="Euros for a year paid at once, without VAT. Null is agreed with each account.",
    )
    operator_monthly_price = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=0, allow_null=True, required=False,
        help_text=(
            "Euros per month, without VAT, that the operator role adds to the plan. Null where it is not "
            "offered at a set price."
        ),
    )

    class Meta:
        model = Plan
        fields = [
            "code", "name", "description", "max_meshes", "max_active_devices", "max_sources", "max_sinks",
            "retention_days", "monthly_price", "yearly_price", "operator_monthly_price",
            "is_public", "sort_order",
        ]
        read_only_fields = ["code"]


class PlanLimitsSerializer(serializers.Serializer):
    meshes = serializers.IntegerField(allow_null=True)
    active_devices = serializers.IntegerField(allow_null=True)
    sources = serializers.IntegerField(allow_null=True)
    sinks = serializers.IntegerField(allow_null=True)


class PlanUsageSerializer(serializers.Serializer):
    meshes = serializers.IntegerField()
    active_devices = serializers.IntegerField()
    sources = serializers.IntegerField()
    sinks = serializers.IntegerField()


class PlanLimitHitSerializer(serializers.ModelSerializer):
    """A limit of the plan the account was held to."""

    kind = serializers.ChoiceField(choices=PlanLimitKind.choices, help_text="The limit reached.")
    count = serializers.IntegerField(help_text="How many times something was refused, or a device rejected, for it.")
    offer_sent_at = serializers.DateTimeField(
        allow_null=True, help_text="When the owner was emailed an offer of a higher plan for it. Sent once."
    )

    class Meta:
        model = PlanLimitHit
        fields = ["kind", "first_at", "last_at", "count", "offer_sent_at"]


class PlanLimitHitListSerializer(PlanLimitHitSerializer):
    """A limit an account was held to, with the account and its plan at the time."""

    plan = serializers.SlugRelatedField(slug_field="code", read_only=True)
    owner_id = serializers.UUIDField()
    owner_name = serializers.CharField(source="owner.name")
    owner_email = serializers.EmailField(source="owner.email")

    class Meta(PlanLimitHitSerializer.Meta):
        fields = ["owner_id", "owner_name", "owner_email", "plan", *PlanLimitHitSerializer.Meta.fields]


class EndedPlanSerializer(serializers.Serializer):
    """A plan the owner started, which has since ended."""

    code = serializers.CharField(source="plan.code")
    name = serializers.CharField(source="plan.name")
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField()


class PlanReadingsDeletionSerializer(serializers.Serializer):
    """A pending deletion of the readings the account's plan no longer keeps."""

    delete_after = serializers.DateTimeField(help_text="When they are deleted, unless a plan that keeps them starts first.")
    data_until = serializers.DateTimeField(help_text="Readings older than this are deleted.")


class OwnerPlanSerializer(serializers.Serializer):
    """An account's plan, its effective limits and what it uses."""

    plan = PlanSerializer()
    limits = PlanLimitsSerializer(help_text="The plan's limits with any granted for this account alone. Null is unlimited.")
    usage = PlanUsageSerializer()
    limits_enabled = serializers.BooleanField(
        help_text="Whether this instance holds accounts to their plan. When false, nothing is limited."
    )
    unlimited = serializers.BooleanField(help_text="True for superusers, who are never limited.")
    granted = serializers.BooleanField(help_text="Whether a superuser granted the plan. Without a grant it is Free.")
    granted_at = serializers.DateTimeField(allow_null=True, help_text="When the plan was granted or started.")
    ends_at = serializers.DateTimeField(
        allow_null=True, help_text="When the account returns to Free. Null while the plan has no end."
    )
    ended_plan = EndedPlanSerializer(
        allow_null=True, help_text="On Free, the last plan the owner started, now ended. Null otherwise."
    )
    readings_deletion = PlanReadingsDeletionSerializer(
        allow_null=True, help_text="Set while a move to a plan that keeps less has readings waiting to be deleted."
    )
    note = serializers.CharField(allow_blank=True, help_text="The superuser's note on the grant.")
    limit_hits = PlanLimitHitSerializer(
        many=True, help_text="The limits of the current plan the account was held to, most recent first."
    )


class PlanGrantSerializer(serializers.Serializer):
    plan = serializers.SlugRelatedField(slug_field="code", queryset=Plan.objects.all())
    max_meshes = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, default=None)
    max_active_devices = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, default=None)
    max_sources = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, default=None)
    max_sinks = serializers.IntegerField(allow_null=True, min_value=0, max_value=_LIMIT_MAX, required=False, default=None)
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)
    months = serializers.IntegerField(
        min_value=1, max_value=PLAN_MONTHS_MAX, required=False, allow_null=True, default=None,
        help_text="Months the plan lasts from now, after which the account returns to Free. Null has no end.",
    )


class PlanRequestDecisionSerializer(OperatorRequestDecisionSerializer):
    months = serializers.IntegerField(
        min_value=1, max_value=PLAN_MONTHS_MAX, required=False, allow_null=True, default=None,
        help_text="Months to approve, in place of those asked for. Null keeps them.",
    )


class PlanRequestCreateSerializer(serializers.ModelSerializer):
    plan = serializers.SlugRelatedField(
        slug_field="code", queryset=Plan.objects.filter(is_public=True), help_text="Code of the plan asked for."
    )

    class Meta:
        model = PlanRequest
        fields = ["plan", "reason", "months"]
        extra_kwargs = {
            "reason": {"help_text": "What the higher plan is for. Shown to superusers."},
            "months": {"help_text": f"How long the plan is wanted for, from 1 to {PLAN_MONTHS_MAX} months."},
        }


class PlanRequestSerializer(serializers.ModelSerializer):
    """A plan request as its requester sees it."""

    plan = serializers.SlugRelatedField(slug_field="code", read_only=True)
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    awaiting_start = serializers.BooleanField(
        read_only=True, help_text="Approved and not started yet: its owner starts it, and its months count from then."
    )
    ended_at = serializers.DateTimeField(
        read_only=True, allow_null=True,
        help_text="When the plan it started stopped: its months ran out, it was revoked, or another plan replaced it.",
    )

    class Meta:
        model = PlanRequest
        fields = [
            "id", "plan", "plan_name", "reason", "months", "status", "decision_note", "decided_at",
            "awaiting_start", "started_at", "ended_at", "created_at",
        ]
        read_only_fields = fields


class PlanRequestAdminSerializer(PlanRequestSerializer):
    """A plan request as a superuser sees it."""

    owner_id = serializers.UUIDField(read_only=True)
    owner_name = serializers.CharField(source="owner.name", read_only=True)
    owner_email = serializers.EmailField(source="owner.email", read_only=True)
    decided_by_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta(PlanRequestSerializer.Meta):
        fields = PlanRequestSerializer.Meta.fields + ["owner_id", "owner_name", "owner_email", "decided_by_id"]
        read_only_fields = fields


API_KEY_LIFETIMES = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "never": None}


class ApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = ApiKey
        fields = ["id", "name", "created_at", "expires_at"]
        read_only_fields = fields
        extra_kwargs = {"expires_at": {"help_text": "Null for a key that never expires."}}


class ApiKeyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    expires_in = serializers.ChoiceField(choices=list(API_KEY_LIFETIMES))


class ApiKeyCreatedSerializer(ApiKeySerializer):
    api_key = serializers.CharField(read_only=True)

    class Meta(ApiKeySerializer.Meta):
        fields = ApiKeySerializer.Meta.fields + ["api_key"]
        read_only_fields = fields


class OwnerLoginSerializer(serializers.Serializer):
    """POST /owners/login input"""

    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class OwnerRequestPasswordResetSerializer(serializers.Serializer):
    """POST /owners/request-password-reset input"""

    email = serializers.EmailField()


class OwnerResetPasswordSerializer(serializers.Serializer):
    """POST /owners/reset-password input"""

    token = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)


class OwnerChangePasswordSerializer(serializers.Serializer):
    """POST /owners/me/change-password input"""

    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)


class DetectorSerializer(serializers.Serializer):

    name = serializers.CharField()
    scope = serializers.CharField()
    requires = serializers.ListField(child=serializers.CharField())
    description = serializers.CharField()


_PSK_HELP = "Base64-encoded channel PSK"
_SOURCE_HELP = "Source the mesh's traffic is bridged from. Null for this instance's own broker."
_PROTOCOL_HELP = (
    "Meshtastic protocol version the mesh's devices run. Its packets are decoded with that "
    "version, and readings are stored in the same units and channel names whatever the version. "
    "A version past its sunset cannot be chosen."
)
_PROTOCOL_STATUS_HELP = "Where the mesh's protocol version stands: current, supported, deprecated or sunset."
_PROTOCOL_SUNSET_HELP = "Date the mesh's protocol version stops being offered, or null when none is set."


def _validate_protocol(serializer, value: str) -> str:
    """Refuse a version past its sunset, unless the mesh is already on it."""
    instance = getattr(serializer, "instance", None)
    if protocols.status(value) == protocols.SUNSET and getattr(instance, "protocol", None) != value:
        raise serializers.ValidationError(f"Protocol {value} is past its sunset and can no longer be chosen.")
    return value
_DISCOVER_HELP = (
    "Register gateways whose packets decode with this mesh's channel and PSK automatically. "
    "Only an operator may switch it on for a mesh with a default or blank PSK."
)


def _check_discovery_psk(serializer, attrs) -> None:
    """Refuse discovery on a well-known PSK unless the caller is an operator, since every gateway on the channel matches it."""
    if "discover_gateways" not in attrs and "psk_b64" not in attrs:
        return
    instance = serializer.instance
    discover = attrs.get("discover_gateways", getattr(instance, "discover_gateways", False))
    psk_b64 = attrs.get("psk_b64", getattr(instance, "psk_b64", ""))
    owner = serializer.context.get("owner")
    if discover and is_well_known_psk(psk_b64) and not (owner and owner.is_operator):
        raise PermissionDenied(
            "Only an operator may use gateway discovery on a mesh with a default or blank PSK."
        )


def _validate_visible_source(serializer, source):
    """Only a source the caller may see can be attached. Keeping the current one is always allowed."""
    if source is None:
        return source
    current = getattr(serializer.instance, "source_id", None)
    owner = serializer.context.get("owner")
    if source.id == current:
        return source
    if owner is None or not owner.visible_sources.filter(pk=source.pk).exists():
        raise serializers.ValidationError(f'Invalid pk "{source.pk}" - object does not exist.')
    if source.paused_at is not None:
        raise serializers.ValidationError("This source is paused until its terms are renewed.")
    return source


class _MeshTermsMixin(serializers.Serializer):
    """Mesh terms, needed only for a mesh on the default broker; a source's terms cover the rest."""

    terms_version = serializers.CharField(
        write_only=True,
        required=False,
        help_text=(
            "Version of the mesh terms accepted, from /meshes/terms. Required when the mesh uses "
            "the default broker (no source) and has no current acceptance; ignored otherwise."
        ),
    )
    terms_locale = serializers.ChoiceField(
        choices=LOCALES, write_only=True, required=False, default=DEFAULT_LOCALE, help_text="Locale the terms were shown in."
    )
    terms_accepted_version = serializers.SerializerMethodField()
    terms_expires_at = serializers.SerializerMethodField()
    paused_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Set while its mesh terms have lapsed; the mesh stores no new data."
    )

    # The locale to record an acceptance in, once validated; None when none is recorded.
    accept_terms_locale: str | None = None

    def get_terms_accepted_version(self, instance) -> str | None:
        """Mesh terms version accepted. Null on a source, whose terms apply instead."""
        if instance.source_id is not None:
            return None
        acceptance = instance.current_terms_acceptance
        return acceptance.terms_version if acceptance else None

    def get_terms_expires_at(self, instance) -> datetime | None:
        """Time at which the mesh terms acceptance lapses. Null for no time limit, or on a source."""
        if instance.source_id is not None:
            return None
        acceptance = instance.current_terms_acceptance
        return acceptance.expires_at if acceptance else None

    def _take_mesh_terms(self, attrs, needed: bool):
        version = attrs.pop("terms_version", None)
        locale = attrs.pop("terms_locale", DEFAULT_LOCALE)
        if not needed or not terms_enforced():
            return attrs
        if not version:
            raise serializers.ValidationError(
                {"terms_version": ["A mesh on the default broker needs its terms accepted."]}
            )
        if version != VERSIONS[TermsKind.MESH]:
            raise serializers.ValidationError(
                {"terms_version": ["These terms are out of date. Load the current terms and accept them again."]}
            )
        self.accept_terms_locale = locale
        return attrs


_DEVICE_COUNT_HELP = (
    "Devices registered on the mesh. Rejected registrations count only for the mesh's owner and superusers."
)
_ARCHIVED_DEVICE_COUNT_HELP = "Devices on the mesh with archiving enabled. Shown only to the mesh's owner and superusers."
_LIVE_DEVICE_COUNT_HELP = (
    "Allowed devices heard within five of their publish intervals, or within 25 minutes when a device has "
    "no interval. Rejected registrations never count, although `device_count` includes them for the mesh's "
    "owner and superusers."
)


class MeshPublicSerializer(serializers.ModelSerializer):
    """A mesh as shown to anyone but its owner and superusers, without key material or account state."""

    owner_id = serializers.UUIDField(read_only=True)
    protocol_status = serializers.ChoiceField(choices=protocols.STATUSES, read_only=True, help_text=_PROTOCOL_STATUS_HELP)
    protocol_sunset = serializers.DateField(read_only=True, allow_null=True, help_text=_PROTOCOL_SUNSET_HELP)
    device_count = serializers.IntegerField(read_only=True, help_text=_DEVICE_COUNT_HELP)
    live_device_count = serializers.IntegerField(read_only=True, help_text=_LIVE_DEVICE_COUNT_HELP)

    class Meta:
        model = Mesh
        fields = [
            "id",
            "channel_id",
            "label",
            "owner_id",
            "is_public",
            "protocol",
            "protocol_status",
            "protocol_sunset",
            "device_count",
            "live_device_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class MeshSerializer(_MeshTermsMixin, serializers.ModelSerializer):

    owner_id = serializers.UUIDField(read_only=True)
    # blank psk_b64 is mesh without encryption"
    psk_b64 = serializers.CharField(allow_blank=True, help_text=_PSK_HELP)
    source_id = serializers.PrimaryKeyRelatedField(
        source="source", queryset=Source.objects.all(), allow_null=True, required=False, help_text=_SOURCE_HELP
    )
    protocol_status = serializers.ChoiceField(choices=protocols.STATUSES, read_only=True, help_text=_PROTOCOL_STATUS_HELP)
    protocol_sunset = serializers.DateField(read_only=True, allow_null=True, help_text=_PROTOCOL_SUNSET_HELP)
    device_count = serializers.IntegerField(read_only=True, help_text=_DEVICE_COUNT_HELP)
    live_device_count = serializers.IntegerField(read_only=True, help_text=_LIVE_DEVICE_COUNT_HELP)
    archived_device_count = serializers.IntegerField(read_only=True, help_text=_ARCHIVED_DEVICE_COUNT_HELP)

    class Meta:
        model = Mesh
        fields = [
            "id",
            "channel_id",
            "psk_b64",
            "label",
            "owner_id",
            "is_public",
            "source_id",
            "terms_version",
            "terms_locale",
            "terms_accepted_version",
            "terms_expires_at",
            "paused_at",
            "discover_gateways",
            "protocol",
            "protocol_status",
            "protocol_sunset",
            "device_count",
            "live_device_count",
            "archived_device_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "paused_at"]
        extra_kwargs = {
            "is_public": {"required": False},
            "discover_gateways": {"required": False, "help_text": _DISCOVER_HELP},
            "protocol": {"required": False, "help_text": _PROTOCOL_HELP},
        }

    # Viewers other than the owner and superusers get MeshPublicSerializer instead.
    owner_only_fields = tuple(field for field in Meta.fields if field not in MeshPublicSerializer.Meta.fields)

    def validate_source_id(self, value):
        return _validate_visible_source(self, value)

    def validate_protocol(self, value):
        return _validate_protocol(self, value)

    def validate(self, attrs):
        _check_discovery_psk(self, attrs)
        return self._take_mesh_terms(super().validate(attrs), needed=attrs.get("source") is None)

    def to_representation(self, instance):
        viewer_id = self.context.get("viewer_id")
        viewer_is_superuser = bool(self.context.get("viewer_is_superuser"))
        if not hasattr(instance, "device_count"):
            # Only list views annotate their queryset; a single mesh is counted here.
            counted = with_device_counts(Mesh.objects.filter(pk=instance.pk), viewer_id, viewer_is_superuser).get()
            instance.device_count = counted.device_count
            instance.live_device_count = counted.live_device_count
            instance.archived_device_count = counted.archived_device_count
        # The key is stored in plain text, so hiding it from superusers would protect nothing.
        if (viewer_id is None or viewer_id != instance.owner_id) and not viewer_is_superuser:
            return MeshPublicSerializer(instance).data
        return super().to_representation(instance)


class MeshCreateSerializer(MeshSerializer):
    """Creating a mesh: its own schema component, so the response's owner-only fields can be optional."""


class MeshUpdateSerializer(_MeshTermsMixin, serializers.ModelSerializer):
    """PUT /meshes/{id}: channel_id, psk_b64, label, is_public, source_id, discover_gateways and protocol are editable.

    channel_id/psk_b64 are a pair configured together on the physical
    devices, so both can change here the same way - the pipeline decrypts by
    gateway_id/psk_b64 alone, not by channel_id, so this is a metadata update.
    """

    psk_b64 = serializers.CharField(write_only=True, required=False, allow_blank=True, help_text=_PSK_HELP)
    source_id = serializers.PrimaryKeyRelatedField(
        source="source", queryset=Source.objects.all(), allow_null=True, required=False, help_text=_SOURCE_HELP
    )

    class Meta:
        model = Mesh
        fields = [
            "channel_id",
            "psk_b64",
            "label",
            "is_public",
            "source_id",
            "discover_gateways",
            "protocol",
            "terms_version",
            "terms_locale",
        ]
        extra_kwargs = {
            "label": {"required": False},
            "channel_id": {"required": False},
            "is_public": {"required": False},
            "discover_gateways": {"required": False, "help_text": _DISCOVER_HELP},
            "protocol": {"required": False, "help_text": _PROTOCOL_HELP},
        }

    def validate_protocol(self, value):
        return _validate_protocol(self, value)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        _check_discovery_psk(self, attrs)
        mesh = self.instance
        moving_to_default = "source" in attrs and attrs["source"] is None and mesh.source_id is not None
        needed = moving_to_default and not is_current(mesh.current_terms_acceptance, TermsKind.MESH)
        return self._take_mesh_terms(attrs, needed=needed)

    def validate_source_id(self, value):
        return _validate_visible_source(self, value)


def _own_broker_hosts() -> list[str]:
    """Every name this instance's broker goes by: its API, the bridge's and the sinks' address."""
    return [
        urlsplit(env_str("REGISTRY__EMQX_API_URL")).hostname or "",
        env_str("MQTT_BRIDGE__BROKER"),
        sinks_broker().rpartition(":")[0],
    ]


class SourceSerializer(serializers.ModelSerializer):
    """A source. The remote password is accepted but never returned."""

    password = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Remote broker password. Never returned. An empty string or null removes it.",
    )
    qos = serializers.ChoiceField(choices=[(0, "0"), (1, "1")], default=1)
    created_by_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = Source
        fields = [
            "id",
            "label",
            "server",
            "ssl",
            "username",
            "password",
            "topic",
            "qos",
            "created_by_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_by_id", "created_at", "updated_at"]
        extra_kwargs = {
            "server": {"help_text": "Remote broker as host:port."},
            "topic": {"help_text": "Remote topic filter, for example msh/EU_868/2/e/MyChannel/#."},
        }

    def validate_password(self, value):
        return value or None

    def validate_username(self, value):
        return value or None

    def validate(self, attrs):
        attrs = super().validate(attrs)
        username = attrs["username"] if "username" in attrs else getattr(self.instance, "username", None)
        password = attrs["password"] if "password" in attrs else getattr(self.instance, "password", None)
        # A broker may take a username alone, but never a password alone.
        if password and not username:
            raise serializers.ValidationError({"username": ["A password needs a username."]})
        return attrs

    def validate_server(self, value):
        value = value.strip()
        host, sep, port = value.rpartition(":")
        if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise serializers.ValidationError("Must be host:port.")
        # Bridging our own broker into itself would loop through the republished topics.
        if is_own_broker(host, _own_broker_hosts()):
            raise serializers.ValidationError("A source cannot point at this instance's own broker.")
        reason = broker_refusal(host)
        if reason:
            raise serializers.ValidationError(reason)
        if any(fnmatch(candidate, pattern.lower()) for pattern in settings.SOURCES_BLOCKED_BROKERS
               for candidate in (host.lower(), value.lower())):
            raise serializers.ValidationError("This broker is not allowed as a source.")
        return value

    def validate_topic(self, value):
        value = value.strip()
        if not value or value.startswith("$"):
            raise serializers.ValidationError("Must be a plain topic filter; $share and $SYS topics are not accepted.")
        if value in settings.SOURCES_BLOCKED_TOPICS:
            raise serializers.ValidationError("This topic filter is not allowed as a source.")
        if source_names.reaches_reserved_topics(value):
            raise serializers.ValidationError(
                "This topic filter could match the topics sources are republished and sinks are sent on."
            )
        return value



class SourceCreateSerializer(_TermsAcceptanceInputMixin, SourceSerializer):
    terms_kind = TermsKind.SOURCE

    class Meta(SourceSerializer.Meta):
        fields = SourceSerializer.Meta.fields + ["terms_version", "terms_locale"]

    def create(self, validated_data):
        validated_data.pop("terms_version", None)
        validated_data.pop("terms_locale", None)
        return super().create(validated_data)


class SourceUpdateSerializer(SourceSerializer):
    """Any subset of the create fields."""

    qos = serializers.ChoiceField(choices=[(0, "0"), (1, "1")], required=False)

    class Meta(SourceSerializer.Meta):
        extra_kwargs = {
            "server": {"help_text": "Remote broker as host:port.", "required": False},
            "topic": {"help_text": "Remote topic filter, for example msh/EU_868/2/e/MyChannel/#.", "required": False},
        }


class SourceTermsAcceptanceSerializer(_TermsAcceptanceInputMixin):
    terms_kind = TermsKind.SOURCE


class AccountTermsAcceptanceSerializer(_TermsAcceptanceInputMixin):
    terms_kind = TermsKind.ACCOUNT


class MeshTermsAcceptanceSerializer(_TermsAcceptanceInputMixin):
    terms_kind = TermsKind.MESH


class SourceReadSerializer(SourceSerializer):
    status = serializers.CharField(
        read_only=True, help_text="The bridge's connection status, `paused`, or unknown when it cannot be checked."
    )
    paused_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Time at which the source was paused because its terms lapsed."
    )
    terms_accepted_version = serializers.SerializerMethodField()
    terms_expires_at = serializers.SerializerMethodField()

    class Meta(SourceSerializer.Meta):
        fields = SourceSerializer.Meta.fields + ["status", "paused_at", "terms_accepted_version", "terms_expires_at"]

    def get_terms_accepted_version(self, instance) -> str | None:
        acceptance = instance.current_terms_acceptance
        return acceptance.terms_version if acceptance else None

    def get_terms_expires_at(self, instance) -> datetime | None:
        """Time at which the terms acceptance lapses. Null when data is kept without a time limit."""
        acceptance = instance.current_terms_acceptance
        return acceptance.expires_at if acceptance else None


def sinks_broker() -> str:
    """The broker a sink's consumer connects to, as host:port."""
    default = f"{env_str('MQTT_BRIDGE__BROKER')}:{env_str('MQTT_BRIDGE__PORT', '8883')}"
    return env_str("REGISTRY__SINKS_BROKER", default)


class SinkWriteSerializer(serializers.Serializer):
    """Create or update a sink. Every field is optional on update; lists replace what is there."""

    label = serializers.CharField(max_length=255, required=False, allow_null=True, allow_blank=True)
    streams = serializers.ListField(
        child=serializers.ChoiceField(choices=sink_streams.STREAMS),
        allow_empty=False,
        required=False,
        help_text="Readings to send: `decoded`, `derived`, `alarms`. Defaults to `decoded`.",
    )
    mesh_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Meshes whose every node is sent, including nodes that appear later.",
    )
    device_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Registrations (`uuid`) of single devices to send.",
    )

    def validate_streams(self, value):
        return [stream for stream in sink_streams.STREAMS if stream in value]

    def _editable(self, obj, mesh: Mesh) -> None:
        owner = self.context["owner"]
        if not owner.can_edit_mesh(mesh):
            raise serializers.ValidationError(f"{obj} not found.")
        if not mesh.owner.is_operator:
            raise serializers.ValidationError(f"{obj} is on a mesh not owned by an operator.")

    def validate_mesh_ids(self, value):
        meshes = {mesh.id: mesh for mesh in Mesh.objects.filter(pk__in=value).select_related("owner")}
        for mesh_id in value:
            if mesh_id not in meshes:
                raise serializers.ValidationError(f"Mesh {mesh_id} not found.")
            self._editable(f"Mesh {mesh_id}", meshes[mesh_id])
        return list(meshes.values())

    def validate_device_ids(self, value):
        devices = {d.id: d for d in Device.objects.filter(pk__in=value).select_related("mesh__owner")}
        for device_id in value:
            if device_id not in devices:
                raise serializers.ValidationError(f"Device {device_id} not found.")
            self._editable(f"Device {device_id}", devices[device_id].mesh)
        return list(devices.values())


class SinkCreateSerializer(_TermsAcceptanceInputMixin, SinkWriteSerializer):
    terms_kind = TermsKind.SINK


class SinkTermsAcceptanceSerializer(_TermsAcceptanceInputMixin):
    terms_kind = TermsKind.SINK


class SinkReadSerializer(serializers.ModelSerializer):
    # Declared because the model's JSONField would reach the schema untyped.
    streams = serializers.ListField(
        child=serializers.ChoiceField(choices=sink_streams.STREAMS),
        read_only=True,
        help_text="Readings to send: `decoded`, `derived`, `alarms`.",
    )
    created_by_id = serializers.UUIDField(read_only=True, allow_null=True)
    paused_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Time at which the sink was paused because its terms lapsed."
    )
    terms_accepted_version = serializers.SerializerMethodField()
    terms_expires_at = serializers.SerializerMethodField()
    mesh_ids = serializers.SerializerMethodField()
    device_ids = serializers.SerializerMethodField()
    broker = serializers.SerializerMethodField(help_text="Broker the consumer connects to over TLS, as host:port.")
    username = serializers.SerializerMethodField()
    topic_filter = serializers.SerializerMethodField(help_text="Everything the consumer may subscribe to.")
    connections = serializers.IntegerField(
        read_only=True, allow_null=True, help_text="Consumers connected now. Null when the broker cannot be asked."
    )

    class Meta:
        model = Sink
        fields = [
            "id",
            "label",
            "streams",
            "mesh_ids",
            "device_ids",
            "broker",
            "username",
            "topic_filter",
            "connections",
            "paused_at",
            "terms_accepted_version",
            "terms_expires_at",
            "created_by_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_terms_accepted_version(self, instance) -> str | None:
        acceptance = instance.current_terms_acceptance
        return acceptance.terms_version if acceptance else None

    def get_terms_expires_at(self, instance) -> datetime | None:
        """Time at which the terms acceptance lapses. Null for no time limit."""
        acceptance = instance.current_terms_acceptance
        return acceptance.expires_at if acceptance else None

    def get_mesh_ids(self, instance) -> list[str]:
        return [str(mesh_id) for mesh_id in instance.mesh_links.order_by("created_at").values_list("mesh_id", flat=True)]

    def get_device_ids(self, instance) -> list[str]:
        return [
            str(device_id) for device_id in instance.device_links.order_by("created_at").values_list("device_id", flat=True)
        ]

    def get_broker(self, instance) -> str:
        return sinks_broker()

    def get_username(self, instance) -> str:
        return sink_names.username(instance.id)

    def get_topic_filter(self, instance) -> str:
        return sink_names.topic_filter(instance.id)


class SinkCredentialsSerializer(SinkReadSerializer):
    password = serializers.CharField(read_only=True, help_text="Shown only in this response.")

    class Meta(SinkReadSerializer.Meta):
        fields = SinkReadSerializer.Meta.fields + ["password"]
        read_only_fields = fields


class TermsStatementSerializer(serializers.Serializer):
    id = serializers.CharField()
    text = serializers.CharField()


class TermsSerializer(serializers.Serializer):
    version = serializers.CharField()
    locale = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField()
    statements = TermsStatementSerializer(many=True)
    footnote = serializers.CharField(help_text="Includes how long data is kept, from the server's retention settings.")


class DataDeletionSerializer(serializers.ModelSerializer):
    requested_by_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = DataDeletion
        fields = [
            "id",
            "mesh_id",
            "source_id",
            "reason",
            "requested_by_id",
            "requested_at",
            "delete_after",
            "data_until",
            "status",
            "attempts",
            "last_error",
            "completed_at",
        ]
        read_only_fields = fields


def _max_three_admin_keys(value):
    if value is not None and len(value) > 3:
        raise serializers.ValidationError(
            "Meshtastic firmware supports at most 3 admin keys (Config.SecurityConfig.admin_key)"
        )
    return value


_ADMIN_KEYS_HELP = "Base64-encoded admin keys (up to 3). Warning: PUT replaces the whole list."
_ARCHIVE_HELP = (
    "Store this device's readings in the Parquet archive from now on. Only on a mesh owned by an "
    "operator, and only on instances that run the archive. Turning it off keeps what was stored."
)


def _validate_location_pair(serializer, attrs):
    """latitude/longitude are always set/cleared together"""
    has_lat = "latitude" in serializer.initial_data
    has_lon = "longitude" in serializer.initial_data
    if has_lat != has_lon:
        raise serializers.ValidationError("latitude and longitude must be provided together")
    return attrs


class DeviceCreateSerializer(serializers.Serializer):
    """POST /devices input"""

    node_id = serializers.IntegerField(source="device_id")
    mesh_id = serializers.UUIDField()
    # Required
    is_gateway = serializers.BooleanField()
    label = serializers.CharField(required=False, allow_null=True, allow_blank=True, default=None)
    admin_keys_b64 = serializers.ListField(
        child=serializers.CharField(),
        write_only=True,
        required=False,
        default=list,
        validators=[_max_three_admin_keys],
        help_text=_ADMIN_KEYS_HELP,
    )
    latitude = serializers.FloatField(required=False, allow_null=True, default=None)
    longitude = serializers.FloatField(required=False, allow_null=True, default=None)
    name = serializers.CharField(required=False, allow_null=True, allow_blank=True, default=None)
    short_name = serializers.CharField(required=False, allow_null=True, allow_blank=True, default=None)
    hardware_type = serializers.CharField(required=False, allow_null=True, allow_blank=True, default=None)
    role = serializers.CharField(required=False, allow_null=True, allow_blank=True, default=None)

    def validate(self, attrs):
        return _validate_location_pair(self, attrs)


class DeviceReadSerializer(serializers.ModelSerializer):
    """admin_keys_b64 and the archive fields are shown only to the mesh owner and superusers.

    `uuid` is the registration; `node_id` is the Meshtastic node number.
    The storage column is `device_id`.
    """

    uuid = serializers.UUIDField(source="id", read_only=True)
    node_id = serializers.IntegerField(source="device_id", read_only=True)
    mesh_id = serializers.UUIDField(read_only=True)
    admin_keys_b64 = serializers.ListField(child=serializers.CharField(), read_only=True)
    telemetry_variant_ids = serializers.SerializerMethodField(
        help_text="Telemetry variants this device has been seen reporting."
    )
    protocol = serializers.CharField(
        read_only=True, help_text="Meshtastic protocol version the device's packets are decoded with: its mesh's."
    )
    firmware_protocol = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Protocol version the reported firmware speaks, `unsupported` when it is newer than every supported "
            "version, or null while the device has sent no map report."
        ),
    )
    protocol_mismatch = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Readings from the device are lost or misread under its mesh's protocol version: it sends fields "
            "that version does not know, or its firmware speaks a version that reads some values differently."
        ),
    )

    class Meta:
        model = Device
        fields = [
            "uuid",
            "node_id",
            "mesh_id",
            "label",
            "is_gateway",
            "is_allowed",
            "admin_keys_b64",
            "latitude",
            "longitude",
            "location_overridden",
            "name",
            "short_name",
            "hardware_type",
            "role",
            "nodeinfo_overridden",
            "reading_interval_seconds",
            "publish_interval_seconds",
            "archive_enabled",
            "archive_enabled_at",
            "archive_enabled_by",
            "last_seen",
            "discovered_at",
            "protocol",
            "observed_protocol",
            "observed_protocol_at",
            "firmware_version",
            "firmware_protocol",
            "firmware_seen_at",
            "region",
            "modem_preset",
            "protocol_mismatch",
            "telemetry_variant_ids",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "observed_protocol": {
                "help_text": (
                    "Oldest protocol version that decodes everything the device has sent, `unsupported` when "
                    "no supported version does, or null while its mesh's version has always been enough."
                )
            },
            "observed_protocol_at": {"help_text": "When the evidence for observed_protocol last arrived."},
            "firmware_version": {
                "help_text": (
                    "Firmware version from the device's last map report. Only a device with its own MQTT uplink "
                    "sends one, and only with map reporting enabled."
                )
            },
            "firmware_seen_at": {"help_text": "When the last map report arrived."},
            "region": {"help_text": "LoRa region from the device's last map report, for example `EU_868`."},
            "modem_preset": {"help_text": "Modem preset from the device's last map report, for example `LONG_FAST`."},
        }

    @extend_schema_field(serializers.ListField(child=serializers.UUIDField()))
    def get_telemetry_variant_ids(self, instance) -> list[str]:
        # Sorted in Python so a list view's prefetch of the links is reused.
        links = sorted(instance.telemetry_variants.all(), key=lambda link: link.first_seen)
        return [str(link.telemetry_variant_id) for link in links]

    owner_only_fields = ("admin_keys_b64", "archive_enabled", "archive_enabled_at", "archive_enabled_by")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        viewer_id = self.context.get("viewer_id")
        if (viewer_id is None or viewer_id != instance.mesh.owner_id) and not self.context.get("viewer_is_superuser"):
            for field in self.owner_only_fields:
                data.pop(field, None)
        return data


class OwnerDevicesSerializer(serializers.Serializer):
    """Documents the body of the owner device listing."""

    devices = DeviceReadSerializer(many=True, read_only=True)


class DetailSerializer(serializers.Serializer):
    """The single-message body used by the routes that return no resource."""

    detail = serializers.CharField()


class AlgorithmParamSerializer(serializers.Serializer):
    """One keyword argument of an algorithm."""

    name = serializers.CharField()
    calibration = serializers.BooleanField(
        help_text="Set per device rather than on the blueprint step, because it describes one physical sensor."
    )
    required = serializers.BooleanField()
    default = serializers.JSONField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    doc = serializers.CharField(allow_blank=True)


class AlgorithmSerializer(serializers.Serializer):
    """One entry of the postprocessing function registry."""

    name = serializers.CharField()
    inputs = serializers.ListField(child=serializers.CharField())
    outputs = serializers.ListField(child=serializers.CharField())
    params = AlgorithmParamSerializer(many=True)
    mode = serializers.CharField()
    doc = serializers.CharField(allow_null=True)
    output_units = serializers.DictField(child=serializers.CharField(allow_null=True))


class DeviceUpdateSerializer(serializers.ModelSerializer):
    """node_id/mesh are fixed at creation. Role and whether it is a gateway are editable."""

    admin_keys_b64 = serializers.ListField(
        child=serializers.CharField(),
        write_only=True,
        required=False,
        validators=[_max_three_admin_keys],
        help_text=_ADMIN_KEYS_HELP,
    )

    class Meta:
        model = Device
        fields = [
            "label",
            "admin_keys_b64",
            "is_allowed",
            "is_gateway",
            "latitude",
            "longitude",
            "name",
            "short_name",
            "hardware_type",
            "role",
            "reading_interval_seconds",
            "publish_interval_seconds",
            "archive_enabled",
        ]
        extra_kwargs = {
            "label": {"required": False},
            "is_allowed": {"required": False},
            "is_gateway": {"required": False, "help_text": "Whether the device publishes the mesh's traffic to MQTT."},
            "reading_interval_seconds": {"required": False},
            "publish_interval_seconds": {"required": False},
            "archive_enabled": {"required": False, "help_text": _ARCHIVE_HELP},
        }

    def validate_archive_enabled(self, value):
        if value and not self.instance.archive_enabled:
            if not self.context.get("archive_available"):
                raise serializers.ValidationError("This instance has no archive.")
            if not self.instance.mesh.owner.is_operator:
                raise serializers.ValidationError("Only devices on a mesh owned by an operator can be archived.")
        return value

    def validate(self, attrs):
        return _validate_location_pair(self, attrs)


class MeasurementTypeReadSerializer(serializers.ModelSerializer):
    """Freely readable by any verified owner."""

    origin = serializers.SerializerMethodField()  # "measured" | "device" | "computed"
    channel = serializers.SerializerMethodField()

    class Meta:
        model = MeasurementType
        fields = [
            "id", "payload_kind", "field_name", "channel", "origin", "display_name",
            "description", "native_unit", "quantity_kind", "vocabulary_uri",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_origin(self, obj) -> str:
        return origin_of(obj.payload_kind)

    def get_channel(self, obj) -> str:
        return channel_name(obj.payload_kind, obj.field_name)


class MeasurementTypeCreateSerializer(serializers.ModelSerializer):
    """POST /measurements - superuser-only"""

    class Meta:
        model = MeasurementType
        fields = [
            "payload_kind", "field_name", "display_name", "description",
            "native_unit", "quantity_kind", "vocabulary_uri",
        ]
        validators = [] # Avoid DRF's auto UniqueTogetherValidator


class MeasurementTypeUpdateSerializer(serializers.ModelSerializer):
    """PUT /measurements/{id} - payload_kind/field_name are immutable"""

    class Meta:
        model = MeasurementType
        fields = ["display_name", "description", "native_unit", "quantity_kind", "vocabulary_uri"]
        extra_kwargs = {field: {"required": False} for field in fields}


class TelemetryVariantReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = TelemetryVariant
        fields = [
            "id", "payload_kind", "name", "description",
            "default_reading_interval_seconds", "created_at", "updated_at",
        ]
        read_only_fields = fields


class TelemetryVariantUpdateSerializer(serializers.ModelSerializer):
    """PUT /telemetry-variants/{id} - payload_kind is immutable"""

    class Meta:
        model = TelemetryVariant
        fields = ["name", "description", "default_reading_interval_seconds"]
        extra_kwargs = {field: {"required": False} for field in fields}


class TelemetryVariantMeasurementReadSerializer(serializers.ModelSerializer):
    """GET /telemetry-variants/{id}/measurements. Readable by
    any verified owner, same as MeasurementTypeReadSerializer."""

    measurement_type = MeasurementTypeReadSerializer(read_only=True)

    class Meta:
        model = TelemetryVariantMeasurement
        fields = ["id", "measurement_type", "created_at", "updated_at"]
        read_only_fields = fields


class DeviceTelemetryVariantSerializer(serializers.ModelSerializer):
    """GET /devices/{uuid}/telemetry-variants - which telemetry types this device
    has actually been seen reporting. Read-only (auto-discovered)"""

    telemetry_variant = TelemetryVariantReadSerializer(read_only=True)

    class Meta:
        model = DeviceTelemetryVariant
        fields = ["id", "telemetry_variant", "first_seen", "last_seen"]
        read_only_fields = fields


class DeviceMeasurementSerializer(serializers.ModelSerializer):
    """GET /devices/{uuid}/measurements - a flat list of the channels for this device"""

    # payload_kind/channel/origin live on the nested catalog entry, not here too.
    measurement_type = MeasurementTypeReadSerializer(read_only=True)
    telemetry_variant_id = serializers.UUIDField(source="device_telemetry_variant.telemetry_variant_id", read_only=True)
    produced_by = serializers.UUIDField(
        source="produced_by_id",
        read_only=True,
        allow_null=True,
        help_text="The device postprocessing computing this channel, null for a channel the device reports.",
    )

    class Meta:
        model = Measurement
        fields = [
            "id",
            "telemetry_variant_id",
            "measurement_type",
            "produced_by",
            "first_seen",
            "last_seen",
        ]
        read_only_fields = fields


# The settings each detector takes; the others stay null.
RULE_SETTINGS = {
    detectors.RANGE: ("valid_min", "valid_max"),
    detectors.FLAT_VALUE: ("duration_seconds",),
    detectors.ABSENCE: ("duration_seconds",),
    detectors.COMPLETENESS: (),
}
MIN_RULE_DURATION_SECONDS = 60
MAX_RULE_DURATION_SECONDS = 30 * 24 * 3600
# The stream checks every rule of a channel on each of its readings.
MAX_RULES_PER_CHANNEL = 10


class AlarmRuleSerializer(serializers.ModelSerializer):
    """GET /devices/{uuid}/alarm-rules and GET /meshes/{id}/alarm-rules"""

    device_uuid = serializers.UUIDField(source="device_id", read_only=True)
    channel = serializers.CharField(
        read_only=True, allow_null=True, help_text="The channel it watches, null for the whole device."
    )
    measurement_type = MeasurementTypeReadSerializer(
        source="measurement.measurement_type", read_only=True, allow_null=True
    )

    class Meta:
        model = AlarmRule
        fields = [
            "id",
            "device_uuid",
            "channel",
            "measurement_type",
            "detector",
            "name",
            "severity",
            "is_enabled",
            "valid_min",
            "valid_max",
            "duration_seconds",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


def _finite(value: float) -> None:
    if not math.isfinite(value):
        raise serializers.ValidationError("A finite number is required.")


def _single_line(value: str) -> None:
    if any(unicodedata.category(character) in ("Cc", "Zl", "Zp") for character in value):
        raise serializers.ValidationError("Line breaks and control characters are not allowed.")


class AlarmRuleUpdateSerializer(serializers.ModelSerializer):
    """PUT /devices/{uuid}/alarm-rules/{id}"""

    name = serializers.CharField(required=False, allow_blank=True, max_length=80, validators=[_single_line])
    valid_min = serializers.FloatField(
        required=False, allow_null=True, validators=[_finite], help_text="`range` alarms below this value."
    )
    valid_max = serializers.FloatField(
        required=False, allow_null=True, validators=[_finite], help_text="`range` alarms above this value."
    )
    duration_seconds = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=MIN_RULE_DURATION_SECONDS,
        max_value=MAX_RULE_DURATION_SECONDS,
        help_text="How long the same value (`flat_value`) or the silence (`absence`) lasts before it alarms.",
    )

    class Meta:
        model = AlarmRule
        fields = ["name", "severity", "is_enabled", "valid_min", "valid_max", "duration_seconds"]

    def validate(self, attrs):
        # Limits copied from older settings may be in the wrong order; pausing or renaming still works.
        if self.instance is None or attrs.keys() & {"valid_min", "valid_max", "duration_seconds"}:
            self._validate_settings(attrs)
        return attrs

    def _validate_settings(self, attrs):
        detector = attrs["detector"] if self.instance is None else self.instance.detector

        def value(setting):
            return attrs.get(setting, getattr(self.instance, setting, None))

        used = RULE_SETTINGS[detector]
        errors = {
            setting: f"`{detector}` does not use this setting."
            for setting in ("valid_min", "valid_max", "duration_seconds")
            if setting not in used and value(setting) is not None
        }
        if "duration_seconds" in used and value("duration_seconds") is None:
            errors["duration_seconds"] = f"`{detector}` needs a duration."
        if errors:
            raise serializers.ValidationError(errors)
        if detector == detectors.RANGE:
            low, high = value("valid_min"), value("valid_max")
            if low is None and high is None:
                raise serializers.ValidationError("Set valid_min, valid_max or both.")
            if low is not None and high is not None and low >= high:
                raise serializers.ValidationError({"valid_max": "Must be above valid_min."})


class AlarmRuleCreateSerializer(AlarmRuleUpdateSerializer):
    """POST /devices/{uuid}/alarm-rules. `device` in the context is the device it is created on."""

    channel = serializers.CharField(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="Channel of the device, such as `environment_metrics.temperature`. Leave out for `absence`.",
    )

    class Meta(AlarmRuleUpdateSerializer.Meta):
        fields = ["channel", "detector", *AlarmRuleUpdateSerializer.Meta.fields]

    def validate(self, attrs):
        device, detector = self.context["device"], attrs["detector"]
        channel = attrs.pop("channel", None)
        measurement = None
        if detector == detectors.ABSENCE:
            if channel is not None:
                raise serializers.ValidationError({"channel": "`absence` watches the whole device, not a channel."})
        else:
            measurements = Measurement.objects.filter(device_telemetry_variant__device=device)
            measurement = next(
                (m for m in measurements.select_related("measurement_type") if str(m.measurement_type) == channel), None
            )
            if measurement is None:
                raise serializers.ValidationError({"channel": "The device has not reported this channel."})
        attrs = super().validate(attrs)
        rules = AlarmRule.objects.filter(device=device, measurement=measurement)
        if rules.count() >= MAX_RULES_PER_CHANNEL:
            raise serializers.ValidationError(f"At most {MAX_RULES_PER_CHANNEL} alarms here. Delete one first.")
        if detector == detectors.COMPLETENESS and rules.filter(detector=detector).exists():
            raise serializers.ValidationError("This channel already has a `completeness` alarm.")
        return {**attrs, "device": device, "measurement": measurement}


class BlueprintInputSerializer(serializers.Serializer):
    """An input slot a blueprint version reads, bound to a channel by each device."""

    slot = serializers.CharField(max_length=64)
    default_channel = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Channel bound automatically when the device has it, such as `environment_metrics.temperature`.",
    )


class PostprocessingStepSerializer(serializers.ModelSerializer):
    """Validates each step against common/algorithms"""

    class Meta:
        model = PostprocessingStep
        fields = ["key", "order", "function_name", "inputs", "params", "outputs"]

    def validate(self, attrs):
        errors = validate_step(
            attrs.get("function_name"), attrs.get("inputs"), attrs.get("params"), attrs.get("outputs") or {}
        )
        if errors:
            raise serializers.ValidationError({"function_name": errors})
        return attrs


class BlueprintVersionSerializer(serializers.ModelSerializer):
    """Immutable once created. Steps are nested in read and write."""

    blueprint_id = serializers.UUIDField(read_only=True)
    inputs = BlueprintInputSerializer(many=True)
    steps = PostprocessingStepSerializer(many=True)
    device_count = serializers.IntegerField(source="attachments.count", read_only=True)

    class Meta:
        model = BlueprintVersion
        fields = ["blueprint_id", "number", "inputs", "steps", "notes", "device_count", "created_at"]
        read_only_fields = ["number", "created_at"]

    def validate(self, attrs):
        steps = attrs.get("steps") or []
        if not steps:
            raise serializers.ValidationError({"steps": "A blueprint version needs at least one step"})
        orders = [step["order"] for step in steps]
        if len(set(orders)) != len(orders):
            raise serializers.ValidationError({"steps": "Step `order` values must be unique within a version"})
        errors = postprocessing.validate_version(attrs.get("inputs") or [], steps)
        if errors:
            raise serializers.ValidationError({"steps": errors})
        return attrs

    def create(self, validated_data):
        steps = validated_data.pop("steps")
        inputs = [
            {k: v for k, v in dict(entry).items() if v is not None} for entry in validated_data.pop("inputs")
        ]
        version = BlueprintVersion.objects.create(inputs=inputs, **validated_data)
        PostprocessingStep.objects.bulk_create([PostprocessingStep(version=version, **step) for step in steps])
        return version


class PostprocessingBlueprintSerializer(serializers.ModelSerializer):
    owner_id = serializers.UUIDField(
        read_only=True, allow_null=True, help_text="Null once its owner was deleted while devices still used it."
    )
    latest_version = serializers.SerializerMethodField()

    class Meta:
        model = PostprocessingBlueprint
        fields = ["id", "name", "description", "is_public", "owner_id", "latest_version", "created_at", "updated_at"]
        read_only_fields = fields

    @extend_schema_field(BlueprintVersionSerializer)
    def get_latest_version(self, obj):
        version = obj.versions.order_by("-number").first()
        return BlueprintVersionSerializer(version).data if version else None


class PostprocessingBlueprintCreateSerializer(BlueprintVersionSerializer):
    """A new blueprint together with its first version."""

    name = serializers.CharField(max_length=255)
    description = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    is_public = serializers.BooleanField(required=False, default=False)

    class Meta(BlueprintVersionSerializer.Meta):
        fields = ["name", "description", "is_public", "inputs", "steps", "notes"]

    def create(self, validated_data):
        blueprint = PostprocessingBlueprint.objects.create(
            owner=validated_data.pop("owner"),
            name=validated_data.pop("name"),
            description=validated_data.pop("description", None),
            is_public=validated_data.pop("is_public", False),
        )
        super().create({**validated_data, "blueprint": blueprint, "number": 1})
        return blueprint


class PostprocessingBlueprintUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PostprocessingBlueprint
        fields = ["name", "description", "is_public"]
        extra_kwargs = {"name": {"required": False}}


class DerivedOutputSerializer(serializers.Serializer):
    field_name = serializers.CharField()
    channel = serializers.CharField()
    measurement_id = serializers.UUIDField()
    unit = serializers.CharField(allow_null=True)


class DevicePostprocessingSerializer(serializers.ModelSerializer):
    device_uuid = serializers.UUIDField(source="device_id", read_only=True)
    blueprint_id = serializers.UUIDField(source="blueprint_version.blueprint_id", read_only=True)
    blueprint_name = serializers.CharField(source="blueprint_version.blueprint.name", read_only=True)
    blueprint_version = serializers.IntegerField(source="blueprint_version.number", read_only=True)
    input_bindings = serializers.SerializerMethodField()
    effective_tolerance_seconds = serializers.SerializerMethodField()
    outputs = serializers.SerializerMethodField()
    problems = serializers.SerializerMethodField()

    class Meta:
        model = DevicePostprocessing
        fields = [
            "id",
            "device_uuid",
            "blueprint_id",
            "blueprint_name",
            "blueprint_version",
            "input_bindings",
            "output_prefix",
            "tolerance_seconds",
            "effective_tolerance_seconds",
            "is_enabled",
            "outputs",
            "problems",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_input_bindings(self, obj) -> dict[str, str]:
        return {b.slot: str(b.measurement_id) for b in obj.input_bindings.all()}

    def get_effective_tolerance_seconds(self, obj) -> float:
        return postprocessing.tolerance_for(obj)

    @extend_schema_field(DerivedOutputSerializer(many=True))
    def get_outputs(self, obj):
        return [
            {
                "field_name": m.measurement_type.field_name,
                "channel": postprocessing.measurement_channel(m),
                "measurement_id": str(m.id),
                "unit": m.measurement_type.native_unit,
            }
            for m in sorted(obj.outputs.all(), key=lambda m: m.measurement_type.field_name)
        ]

    def get_problems(self, obj) -> list[str]:
        return postprocessing.problems(obj)


class DevicePostprocessingWriteSerializer(serializers.Serializer):
    blueprint_id = serializers.UUIDField(required=False, help_text="Required when attaching.")
    blueprint_version = serializers.IntegerField(
        required=False, min_value=1, help_text="Defaults to the latest version when attaching."
    )
    input_bindings = serializers.DictField(
        child=serializers.UUIDField(allow_null=True),
        required=False,
        help_text="{slot: measurement id of this device}. Null unbinds a slot.",
    )
    output_prefix = serializers.CharField(required=False, allow_blank=True, max_length=64)
    tolerance_seconds = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    is_enabled = serializers.BooleanField(required=False)

    def validate_output_prefix(self, value):
        if not postprocessing.PREFIX_PATTERN.match(value):
            raise serializers.ValidationError("Use lowercase letters, digits and underscores")
        return value


class StepCalibrationSerializer(serializers.ModelSerializer):
    valid_from = serializers.DateTimeField(required=False, help_text="Defaults to now.")

    class Meta:
        model = StepCalibration
        fields = ["id", "step_key", "function_name", "params", "valid_from", "created_at"]
        read_only_fields = ["id", "function_name", "created_at"]

    def validate(self, attrs):
        steps = {step.key: step for step in self.context["device_postprocessing"].blueprint_version.steps.all()}
        step = steps.get(attrs["step_key"])
        if step is None:
            raise serializers.ValidationError({"step_key": f"No step {attrs['step_key']!r}, expected one of {sorted(steps)}"})
        errors = validate_calibration(step.function_name, attrs.get("params"))
        if errors:
            raise serializers.ValidationError({"params": errors})
        attrs["function_name"] = step.function_name
        return attrs


class PostprocessingBackfillSerializer(serializers.ModelSerializer):
    postprocessing_id = serializers.UUIDField(source="device_postprocessing_id", read_only=True)
    stop = serializers.DateTimeField(required=False, help_text="Defaults to now.")

    class Meta:
        model = PostprocessingBackfill
        fields = [
            "id",
            "postprocessing_id",
            "start",
            "stop",
            "include_dependants",
            "status",
            "points_published",
            "error",
            "created_at",
            "started_at",
            "finished_at",
        ]
        read_only_fields = ["id", "status", "points_published", "error", "created_at", "started_at", "finished_at"]

    def validate(self, attrs):
        stop = attrs.get("stop") or timezone.now()
        if attrs["start"] >= stop:
            raise serializers.ValidationError({"start": "Must be before stop"})
        if stop - attrs["start"] > postprocessing.MAX_BACKFILL_SPAN:
            raise serializers.ValidationError(
                {"start": f"A backfill covers at most {postprocessing.MAX_BACKFILL_SPAN.days} days. Split it"}
            )
        attrs["stop"] = stop
        return attrs


class BackfillClaimSerializer(PostprocessingBackfillSerializer):
    """Details the quality worker needs to run a claimed backfill."""

    mesh_id = serializers.UUIDField(source="device_postprocessing.device.mesh_id", read_only=True)
    node_id = serializers.IntegerField(source="device_postprocessing.device.device_id", read_only=True)
    plans = serializers.SerializerMethodField()

    class Meta(PostprocessingBackfillSerializer.Meta):
        fields = PostprocessingBackfillSerializer.Meta.fields + ["mesh_id", "node_id", "plans"]

    def get_plans(self, obj) -> list[dict]:
        return [
            plan.to_dict()
            for plan in postprocessing.backfill_plans(obj.device_postprocessing, obj.include_dependants)
        ]


class BackfillResultSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["done", "failed"])
    points_published = serializers.IntegerField(min_value=0, required=False, default=0)
    error = serializers.CharField(required=False, allow_null=True, allow_blank=True)



class RfLinkEndSerializer(serializers.Serializer):
    """The registered device at one end of a link."""

    uuid = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    label = serializers.CharField(allow_null=True)
    short_name = serializers.CharField(allow_null=True)
    latitude = serializers.FloatField(allow_null=True)
    longitude = serializers.FloatField(allow_null=True)


_LINK_END_HELP = (
    "Null when the node is not registered on the mesh, or is a rejected registration and the caller "
    "is not the mesh's owner."
)


class RfLinkSerializer(serializers.Serializer):
    from_node = serializers.IntegerField(help_text="The node that transmitted.")
    to_node = serializers.IntegerField(help_text="The node that heard it and measured the SNR.")
    from_device = RfLinkEndSerializer(allow_null=True, help_text=f"The device that transmitted. {_LINK_END_HELP}")
    to_device = RfLinkEndSerializer(allow_null=True, help_text=f"The device that heard it. {_LINK_END_HELP}")
    source = serializers.ChoiceField(
        choices=RfLinkSource.choices,
        help_text="`traceroute` hops, `neighborinfo` reports, or `direct` receptions by a gateway with no hop.",
    )
    samples = serializers.IntegerField()
    snr_mean = serializers.FloatField(help_text="Mean SNR in dB over every sample.")
    last_snr = serializers.FloatField(allow_null=True)
    first_seen = serializers.DateTimeField()
    last_seen = serializers.DateTimeField()
    distance_km = serializers.FloatField(allow_null=True, help_text="Null unless both nodes have a position.")


class TracerouteSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    from_node = serializers.IntegerField(help_text="The node that sent this packet.")
    to_node = serializers.IntegerField()
    packet_id = serializers.IntegerField()
    request_id = serializers.IntegerField(allow_null=True, help_text="Set on a reply, to the request it answers.")
    origin = serializers.IntegerField(help_text="The node that started the traceroute.")
    target = serializers.IntegerField()
    towards = serializers.ListField(child=serializers.IntegerField(), help_text="Nodes from origin towards target.")
    snr_towards = serializers.ListField(child=serializers.FloatField(allow_null=True))
    back = serializers.ListField(child=serializers.IntegerField(), help_text="Nodes from target back to origin.")
    snr_back = serializers.ListField(child=serializers.FloatField(allow_null=True))
    complete = serializers.BooleanField(help_text="Whether the route reached the target.")
    gateway_ids = serializers.ListField(child=serializers.IntegerField())
    heard_at = serializers.DateTimeField()
    distance_km = serializers.FloatField(
        allow_null=True, help_text="Length of the route towards the target, when every node on it has a position."
    )


class ProtocolSerializer(serializers.Serializer):
    """One Meshtastic protocol version this instance decodes."""

    version = serializers.CharField(help_text="The value to give a mesh's protocol, for example `2.8`.")
    status = serializers.ChoiceField(
        choices=protocols.STATUSES,
        help_text=(
            "current: the newest version. supported: decoded with no end date. deprecated: still "
            "decoded, but owners are reminded to move. sunset: still decoded for meshes on it, but "
            "it can no longer be chosen."
        ),
    )
    sunset = serializers.DateField(
        allow_null=True, help_text="Date from which the version can no longer be chosen, or null."
    )
    source_ref = serializers.CharField(help_text="The Meshtastic protobufs release the version is decoded with.")
    is_default = serializers.BooleanField(help_text="Whether a new mesh is declared on this version.")



class GatewayBrokerSerializer(serializers.Serializer):
    host = serializers.CharField(help_text="Broker host name, for the gateway's MQTT server address.")
    port = serializers.IntegerField(help_text="Broker port.")
    tls = serializers.BooleanField(help_text="Whether the gateway must connect with TLS.")
    username = serializers.CharField(help_text="Login shared by every gateway.")
    password = serializers.CharField(help_text="Password of the shared login.")
