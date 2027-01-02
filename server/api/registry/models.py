import uuid
from datetime import timedelta

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Case, ExpressionWrapper, F, Value, When
from django.db.models.functions import Now
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import cached_property

from mesh_things import detectors, node_ids, protocols
from mesh_things.channels import DERIVED_KIND, channel_name

from .auth import generate_api_key, hash_api_key


class OwnerManager(BaseUserManager):
    """Owners authenticate via bearer API key"""

    def create_user(self, email: str, name: str, password: str | None = None, **extra_fields):
        if not email:
            raise ValueError("Owners must have an email")
        owner = self.model(email=self.normalize_email(email), name=name, **extra_fields)
        if password:
            owner.set_password(password)
        else:
            owner.set_unusable_password()
        owner.save(using=self._db)
        return owner

    def create_superuser(self, email: str, name: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        return self.create_user(email, name, password, **extra_fields)


class OwnerRole(models.TextChoices):
    MEMBER = "member", "Member"
    # Manages shared ingest infrastructure such as sources, without being a superuser.
    OPERATOR = "operator", "Operator"


class Owner(AbstractBaseUser, PermissionsMixin):
    """A registered account"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=255)
    # shortcut: unused, ApiKey holds the keys. Kept so the previous release still runs after
    # going back to it. Drop it, and the two places clearing it, one release later.
    api_key_hash = models.CharField(max_length=64, unique=True, db_index=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    # is_active means "email-verified"
    email_verified_at = models.DateTimeField(null=True, blank=True)
    email_verification_token_hash = models.CharField(max_length=64, unique=True, db_index=True, null=True, blank=True)
    email_verification_sent_at = models.DateTimeField(null=True, blank=True)
    password_reset_token_hash = models.CharField(max_length=64, unique=True, db_index=True, null=True, blank=True)
    password_reset_sent_at = models.DateTimeField(null=True, blank=True)
    # Length of a device's alarm-email window, in seconds. Null uses the server default.
    alarm_email_cooldown_seconds = models.PositiveIntegerField(null=True, blank=True)
    # Emails about the sources and sinks this owner created that stay disconnected or unused,
    # and about devices on their meshes that run a newer protocol than the mesh declares.
    status_alerts_enabled = models.BooleanField(default=False)
    # Emails about the sources this owner created that stay busier than the instance allows.
    source_rate_alerts_enabled = models.BooleanField(default=False)
    role = models.CharField(max_length=16, choices=OwnerRole.choices, default=OwnerRole.MEMBER)

    objects = OwnerManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    class Meta:
        db_table = "owners"

    def __str__(self) -> str:
        return self.email

    @property
    def is_operator(self) -> bool:
        return self.is_superuser or self.role == OwnerRole.OPERATOR

    @property
    def visible_meshes(self):
        """Meshes this owner may read: their own and public ones. Every mesh for a
        superuser. The single definition of that rule."""
        if self.is_superuser:
            return Mesh.objects.all()
        return Mesh.objects.filter(models.Q(owner_id=self.id) | models.Q(is_public=True))

    @property
    def visible_devices(self):
        """Devices this owner may see: those on meshes they may read."""
        if self.is_superuser:
            return Device.objects.all()
        return Device.objects.filter(mesh__in=self.visible_meshes)

    @property
    def current_account_acceptance(self):
        return self.terms_acceptances.filter(kind="account").order_by("-accepted_at").first()

    @property
    def visible_sources(self):
        """Sources this owner may see: every one for a superuser, their own for an
        operator, none otherwise."""
        if self.is_superuser:
            return Source.objects.all()
        if self.role == OwnerRole.OPERATOR:
            return Source.objects.filter(created_by_id=self.id)
        return Source.objects.none()

    @property
    def visible_sinks(self):
        """Sinks this owner may see: every one for a superuser, their own for an
        operator, none otherwise."""
        if self.is_superuser:
            return Sink.objects.all()
        if self.role == OwnerRole.OPERATOR:
            return Sink.objects.filter(created_by_id=self.id)
        return Sink.objects.none()

    def can_view_mesh(self, mesh) -> bool:
        """Reads."""
        return self.is_superuser or mesh.owner_id == self.id or mesh.is_public

    def can_edit_mesh(self, mesh) -> bool:
        """Writes, which `is_public` never widens."""
        return self.is_superuser or mesh.owner_id == self.id

    def _device_addresses(self):
        """Only the three columns the readings role is granted."""
        return self.visible_devices.values_list("id", "mesh_id", "device_id")

    @cached_property
    def devices_by_uuid(self) -> dict[str, tuple[str, int]]:
        """Registration ID to the store-native address it resolves to."""
        return {
            str(pk): (str(mesh_id), device_id) for pk, mesh_id, device_id in self._device_addresses()
        }


class ApiKey(models.Model):
    """A key that signs requests in as its owner. Only its hash is stored."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    # sha256 hex digest
    key_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    # Null never expires.
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "api_keys"

    def __str__(self) -> str:
        return self.name

    @classmethod
    def issue(cls, owner: Owner, name: str, lifetime: timedelta | None = None) -> tuple["ApiKey", str]:
        """Create a key and return it with its plaintext, which is not kept anywhere."""
        plaintext = generate_api_key()
        expires_at = None if lifetime is None else timezone.now() + lifetime
        return cls.objects.create(owner=owner, name=name, key_hash=hash_api_key(plaintext), expires_at=expires_at), plaintext

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= timezone.now()


def visible_meshes_for(user):
    """Meshes the caller may read; only public ones for an anonymous caller."""
    if user.is_authenticated:
        return user.visible_meshes
    return Mesh.objects.filter(is_public=True)


# A device is live while heard within this many of its publish intervals, as the console
# shows it; one without an interval is taken to publish every LIVE_DEFAULT_INTERVAL_SECONDS.
LIVE_MISSED_INTERVALS = 5
LIVE_DEFAULT_INTERVAL_SECONDS = 300


def with_device_counts(meshes, viewer_id=None, viewer_is_superuser=False):
    """Annotate each mesh with `device_count`, `live_device_count` and `archived_device_count`.

    `device_count` follows the device listing: rejected registrations count only
    for the mesh's owner and superusers. `live_device_count` is the allowed devices
    heard within LIVE_MISSED_INTERVALS of their publish interval, as the console
    shows them live.
    """
    visible = None if viewer_is_superuser else models.Q(devices__is_allowed=True) | models.Q(owner_id=viewer_id)
    interval = Case(
        When(devices__publish_interval_seconds__gt=0, then=F("devices__publish_interval_seconds")),
        default=Value(LIVE_DEFAULT_INTERVAL_SECONDS),
    )
    window = ExpressionWrapper(interval * Value(timedelta(seconds=LIVE_MISSED_INTERVALS)), output_field=models.DurationField())
    live_since = ExpressionWrapper(Now() - window, output_field=models.DateTimeField())
    live = models.Q(devices__is_allowed=True, devices__last_seen__gte=live_since)
    return meshes.annotate(
        device_count=models.Count("devices", filter=visible, distinct=True),
        live_device_count=models.Count("devices", filter=live, distinct=True),
        archived_device_count=models.Count("devices", filter=models.Q(devices__archive_enabled=True), distinct=True),
    )


MESH_TERMS_PREFETCH = "prefetched_mesh_terms"


def with_mesh_terms(meshes, viewer_id=None, viewer_is_superuser=False):
    """Prefetch the newest terms acceptance of each mesh the viewer gets in full, for `current_terms_acceptance`.

    Other meshes are shown without terms fields, so their acceptances are not loaded.
    """
    acceptances = TermsAcceptance.objects.filter(kind=TermsKind.MESH)
    if not viewer_is_superuser:
        acceptances = acceptances.filter(mesh__owner_id=viewer_id)
    newest = acceptances.order_by("mesh_id", "-accepted_at").distinct("mesh_id")
    return meshes.prefetch_related(models.Prefetch("terms_acceptances", queryset=newest, to_attr=MESH_TERMS_PREFETCH))


def can_view_mesh(user, mesh) -> bool:
    """Whether the caller may read the mesh; anonymous callers read public meshes only."""
    return mesh.is_public or (user.is_authenticated and user.can_view_mesh(mesh))


def can_edit_mesh(user, mesh) -> bool:
    return user.is_authenticated and user.can_edit_mesh(mesh)


class OperatorRequestStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class Plan(models.Model):
    """A plan's limits per account and its prices. A null limit means unlimited. Billing happens outside the platform."""

    code = models.SlugField(max_length=32, primary_key=True)
    name = models.CharField(max_length=64)
    description = models.TextField(blank=True, default="")
    max_meshes = models.PositiveIntegerField(null=True, blank=True)
    max_active_devices = models.PositiveIntegerField(null=True, blank=True)
    max_sources = models.PositiveIntegerField(null=True, blank=True)
    max_sinks = models.PositiveIntegerField(null=True, blank=True)
    # Readings older than this are deleted from its accounts' meshes; null keeps them for as
    # long as the terms do.
    retention_days = models.PositiveIntegerField(null=True, blank=True)
    # In euros, without VAT; null is a price agreed with each account.
    monthly_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    yearly_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    # What the operator role adds each month; null where the plan does not offer it at a set price.
    operator_monthly_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    # Shown in the public plan list, and open to requests; a plan kept for grants only is not.
    is_public = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "plans"
        ordering = ["sort_order", "code"]

    def __str__(self) -> str:
        return self.name


class AccountPlan(models.Model):
    """The plan granted to an owner, with limits of its own where agreed. Owners without one are on Free."""

    owner = models.OneToOneField(Owner, on_delete=models.CASCADE, primary_key=True, related_name="account_plan")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="accounts")
    # Override the plan's limit for this account alone; null keeps the plan's.
    max_meshes = models.PositiveIntegerField(null=True, blank=True)
    max_active_devices = models.PositiveIntegerField(null=True, blank=True)
    max_sources = models.PositiveIntegerField(null=True, blank=True)
    max_sinks = models.PositiveIntegerField(null=True, blank=True)
    note = models.TextField(blank=True, default="")
    granted_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="granted_account_plans"
    )
    granted_at = models.DateTimeField(auto_now=True)
    # When the account returns to Free; null keeps the plan until a superuser revokes it.
    ends_at = models.DateTimeField(null=True, blank=True)
    end_notice_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "account_plans"


PLAN_MONTHS_MAX = 36


class PlanRequest(models.Model):
    """An owner's request for a plan for some months, decided by a superuser and started by the owner."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE, related_name="plan_requests")
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="requests")
    reason = models.TextField(max_length=2000)
    # Asked for by the owner; the superuser approving it may change it.
    months = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(PLAN_MONTHS_MAX)])
    status = models.CharField(
        max_length=16, choices=OperatorRequestStatus.choices, default=OperatorRequestStatus.PENDING
    )
    decided_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="decided_plan_requests"
    )
    decision_note = models.TextField(blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    # Set once the owner starts an approved request; its months count from then and cannot be paused.
    started_at = models.DateTimeField(null=True, blank=True)
    # Set once the plan it started stops: its months ran out, it was revoked, or another plan replaced it.
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "plan_requests"
        constraints = [
            # One open request per owner: pending, or approved and not started yet.
            models.UniqueConstraint(
                fields=["owner"],
                condition=models.Q(status="pending") | models.Q(status="approved", started_at__isnull=True),
                name="uq_plan_request_open_per_owner",
            )
        ]

    @property
    def awaiting_start(self) -> bool:
        return self.status == OperatorRequestStatus.APPROVED and self.started_at is None


class PlanLimitKind(models.TextChoices):
    MESHES = "meshes", "Meshes"
    ACTIVE_DEVICES = "active_devices", "Active devices"
    SOURCES = "sources", "Sources"
    SINKS = "sinks", "Sinks"


class PlanLimitHit(models.Model):
    """An owner held to a limit of their plan: refused a create, or a device heard with no room for it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE, related_name="plan_limit_hits")
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="limit_hits")
    kind = models.CharField(max_length=16, choices=PlanLimitKind.choices)
    first_at = models.DateTimeField()
    last_at = models.DateTimeField()
    count = models.PositiveIntegerField(default=1)
    # The one email offering a higher plan, sent on the first hit of this limit on this plan.
    offer_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "plan_limit_hits"
        ordering = ["-last_at"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "plan", "kind"], name="uq_plan_limit_hit_per_owner_plan_kind")
        ]


class OperatorRequest(models.Model):
    """An owner's request for the operator role, decided by a superuser."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE, related_name="operator_requests")
    reason = models.TextField(max_length=2000)
    status = models.CharField(
        max_length=16, choices=OperatorRequestStatus.choices, default=OperatorRequestStatus.PENDING
    )
    decided_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="decided_operator_requests"
    )
    decision_note = models.TextField(blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "operator_requests"
        constraints = [
            models.UniqueConstraint(
                fields=["owner"],
                condition=models.Q(status="pending"),
                name="uq_operator_request_pending_per_owner",
            )
        ]

    def __str__(self) -> str:
        return f"{self.owner.email} ({self.status})"


class Source(models.Model):
    """A remote MQTT broker and topic filter, bridged into this instance by EMQX."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=255, null=True, blank=True)
    # host:port
    server = models.CharField(max_length=255)
    ssl = models.BooleanField(default=True)
    username = models.CharField(max_length=255, null=True, blank=True)
    # Write-only over the API, never returned to anyone.
    password = models.TextField(null=True, blank=True)
    topic = models.CharField(max_length=1024)
    qos = models.PositiveSmallIntegerField(default=1)
    created_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_sources"
    )
    # Set when its terms acceptance lapsed: the EMQX bridge is removed until renewed.
    paused_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sources"

    def __str__(self) -> str:
        return self.label or f"{self.server} {self.topic}"

    @property
    def current_terms_acceptance(self):
        return self.terms_acceptances.order_by("-accepted_at").first()


class TermsKind(models.TextChoices):
    # Accepted at signup; covers the account only, which stores no mesh data. Never lapses.
    ACCOUNT = "account", "Account"
    # Accepted per mesh on the default broker by its owner, as controller of its traffic.
    MESH = "mesh", "Mesh"
    # Accepted per source by the operator, as controller of the bridged traffic.
    SOURCE = "source", "Source"
    # Accepted per sink by the operator, as controller of the readings it sends to a third party.
    SINK = "sink", "Sink"


class TermsAcceptance(models.Model):
    """Append-only proof that an owner accepted a version of the terms (GDPR Art. 5(2)).

    Kept after the source or owner is deleted, so the acceptor is snapshotted.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=16, choices=TermsKind.choices)
    owner = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="terms_acceptances"
    )
    # Set for mesh, source and sink terms respectively.
    mesh = models.ForeignKey(
        "Mesh", on_delete=models.SET_NULL, null=True, blank=True, related_name="terms_acceptances"
    )
    source = models.ForeignKey(
        Source, on_delete=models.SET_NULL, null=True, blank=True, related_name="terms_acceptances"
    )
    sink = models.ForeignKey(
        "Sink", on_delete=models.SET_NULL, null=True, blank=True, related_name="terms_acceptances"
    )
    acceptor_name = models.CharField(max_length=255)
    acceptor_email = models.EmailField()
    terms_version = models.CharField(max_length=64)
    locale = models.CharField(max_length=8)
    # sha256 of the exact text served for this version and locale.
    text_hash = models.CharField(max_length=64)
    accepted_at = models.DateTimeField(default=timezone.now)
    # Null when no retention period is configured.
    expires_at = models.DateTimeField(null=True, blank=True)
    renewal_notice_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "terms_acceptances"
        indexes = [models.Index(fields=["kind", "owner", "accepted_at"])]

    def __str__(self) -> str:
        return f"{self.acceptor_email} {self.terms_version} ({self.accepted_at:%Y-%m-%d})"


class DataDeletionReason(models.TextChoices):
    MESH_DELETED = "mesh_deleted", "Mesh deleted"
    SOURCE_DETACHED = "source_detached", "Mesh moved off its source"
    TERMS_LAPSED = "terms_lapsed", "Source terms lapsed"
    PLAN_RETENTION = "plan_retention", "Moved to a plan that keeps less"


class DataDeletionStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CANCELLED = "cancelled", "Cancelled"
    DONE = "done", "Done"


class DataDeletion(models.Model):
    """A mesh's stored readings, scheduled for deletion after a grace period.

    Holds ids rather than foreign keys, since the mesh is often gone by the time it runs.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    mesh_id = models.UUIDField()
    source_id = models.UUIDField(null=True, blank=True)
    reason = models.CharField(max_length=32, choices=DataDeletionReason.choices)
    requested_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="requested_data_deletions"
    )
    requested_at = models.DateTimeField(default=timezone.now)
    delete_after = models.DateTimeField()
    # Readings up to here are deleted. Null deletes every reading of the mesh.
    data_until = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=16, choices=DataDeletionStatus.choices, default=DataDeletionStatus.PENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "data_deletions"
        indexes = [models.Index(fields=["status", "delete_after"])]

    def __str__(self) -> str:
        return f"{self.mesh_id} {self.reason} ({self.status})"


class Mesh(models.Model):
    """Physical Meshtastic network"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel_id = models.CharField(max_length=255, db_index=True)
    # PSK is password field: write-only over the API
    psk_b64 = models.TextField()
    label = models.CharField(max_length=255, null=True, blank=True)
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE, related_name="meshes")
    # Readable by anyone, including anonymous callers. Never widens writes.
    is_public = models.BooleanField(default=False)
    # Null means the traffic arrives on this instance's own broker topic.
    source = models.ForeignKey(Source, on_delete=models.PROTECT, null=True, blank=True, related_name="meshes")
    # Set when its mesh terms lapsed (default broker only): its gateways are deregistered until renewed.
    paused_at = models.DateTimeField(null=True, blank=True)
    # Registers gateways whose packets decode with this mesh's channel and PSK, without the owner adding them.
    discover_gateways = models.BooleanField(default=False)
    # Declared rather than detected: a version's unit changes cannot all be told apart on the wire.
    protocol = models.CharField(
        max_length=8, choices=[(v, v) for v in protocols.VERSIONS], default=protocols.DEFAULT
    )
    # The last deprecation reminder sent, as "<version>:<status>", so each goes out once.
    protocol_notice = models.CharField(max_length=32, null=True, blank=True)
    # The mesh's own broker login, null until its owner asks for one. Kept so they can set up another gateway.
    broker_password = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "meshes"

    def __str__(self) -> str:
        if not self.label or self.label == self.channel_id:
            return self.channel_id
        return f"{self.label} ({self.channel_id})"

    @property
    def protocol_status(self) -> str:
        """Where the mesh's protocol version stands: current, supported, deprecated or sunset."""
        return protocols.status(self.protocol)

    @property
    def protocol_sunset(self):
        """The date the mesh's protocol version stops being offered, if one is set."""
        return protocols.PROTOCOLS[self.protocol].sunset

    @property
    def ingest_paused(self) -> bool:
        """Whether lapsed terms stop this mesh's traffic: its source's terms, or its own on the default broker."""
        if self.source_id is not None:
            return self.source.paused_at is not None
        return self.paused_at is not None

    @property
    def current_terms_acceptance(self):
        prefetched = getattr(self, MESH_TERMS_PREFETCH, None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self.terms_acceptances.filter(kind="mesh").order_by("-accepted_at").first()


def _max_three_admin_keys(value: list[str]) -> None:
    from django.core.exceptions import ValidationError

    if value is not None and len(value) > 3:
        raise ValidationError("Meshtastic firmware supports at most 3 admin keys (Config.SecurityConfig.admin_key)")


class PostprocessingBlueprint(models.Model):
    """Reusable recipe for calculating new channels, identified across its versions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    # Null once the owner is deleted while other owners' devices still use it;
    # only superusers edit it from then on.
    owner = models.ForeignKey(Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="blueprints")
    # Attachable to any owner's devices. Existing attachments survive it being unset.
    is_public = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "postprocessing_blueprints"
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="uq_blueprint_owner_name")
        ]

    def __str__(self) -> str:
        return self.name


class BlueprintVersion(models.Model):
    """An immutable set of steps. Editing a blueprint means adding a version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    blueprint = models.ForeignKey(PostprocessingBlueprint, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    # [{"slot": "temperature", "default_channel": "environment_metrics.temperature"}, ...]
    inputs = models.JSONField(default=list)
    notes = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "blueprint_versions"
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["blueprint", "number"], name="uq_blueprint_version_number")
        ]

    def __str__(self) -> str:
        return f"{self.blueprint} v{self.number}"


class PostprocessingStep(models.Model):
    """One step of a blueprint version, run in `order`."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(BlueprintVersion, on_delete=models.CASCADE, related_name="steps")
    # Stable across versions, so a device's calibration carries over.
    key = models.SlugField(max_length=64)
    order = models.PositiveIntegerField()
    function_name = models.CharField(max_length=128)
    # {algorithm input: "slot:<name>" | "step:<key>.<output>"}
    inputs = models.JSONField(default=dict)
    # Configuration only; calibration is per device.
    params = models.JSONField(default=dict, blank=True)
    # {algorithm output: derived field name}
    outputs = models.JSONField(default=dict)

    class Meta:
        db_table = "postprocessing_steps"
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(fields=["version", "order"], name="uq_step_version_order"),
            models.UniqueConstraint(fields=["version", "key"], name="uq_step_version_key"),
        ]

    def __str__(self) -> str:
        return f"{self.order}. {self.key} ({self.function_name})"


class Device(models.Model):
    """A physical Meshtastic device (either gateway or node)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device_id = models.BigIntegerField(db_index=True)
    mesh = models.ForeignKey(Mesh, on_delete=models.CASCADE, related_name="devices")
    label = models.CharField(max_length=255, null=True, blank=True)
    # A Device is either a gateway or a node
    is_gateway = models.BooleanField(default=False)
    is_allowed = models.BooleanField(default=True)
    # DeviceReadSerializer only shows this to the
    # device's actual mesh owner
    admin_keys_b64 = models.JSONField(default=list, blank=True, validators=[_max_three_admin_keys])
    reading_interval_seconds = models.PositiveIntegerField(null=True, blank=True)
    publish_interval_seconds = models.PositiveIntegerField(null=True, blank=True)
    # Unused since alarm rules. Kept one release so the previous version can run; drop it in the next.
    absence_detection_enabled = models.BooleanField(default=False)
    # Opt-in to the Parquet archive, effective only while the mesh owner is an operator.
    archive_enabled = models.BooleanField(default=False)
    # The owner who switched it on, and the time, cleared when switched off. The history is in SinkInstruction.
    archive_enabled_at = models.DateTimeField(null=True, blank=True)
    archive_enabled_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_overridden = models.BooleanField(default=False)
    # Auto-filled from NodeInfo
    name = models.CharField(max_length=255, null=True, blank=True)
    short_name = models.CharField(max_length=32, null=True, blank=True)
    hardware_type = models.CharField(max_length=64, null=True, blank=True)
    role = models.CharField(max_length=32, null=True, blank=True)
    nodeinfo_overridden = models.BooleanField(default=False)
    last_seen = models.DateTimeField(null=True, blank=True)
    # Set when gateway discovery registered it rather than its owner.
    discovered_at = models.DateTimeField(null=True, blank=True)
    # The oldest protocol version that decodes everything the device sent, once its
    # mesh's version left fields unknown. Only moves forward.
    observed_protocol = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        choices=[(v, v) for v in protocols.VERSIONS] + [(protocols.UNSUPPORTED, protocols.UNSUPPORTED)],
    )
    observed_protocol_at = models.DateTimeField(null=True, blank=True)
    # Auto-filled from map reports, which only a node with its own MQTT uplink sends.
    firmware_version = models.CharField(max_length=32, null=True, blank=True)
    region = models.CharField(max_length=32, null=True, blank=True)
    modem_preset = models.CharField(max_length=32, null=True, blank=True)
    firmware_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "devices"
        constraints = [
            # Node numbers may repeat across meshes, e.g. two sources hearing the same node.
            models.UniqueConstraint(
                fields=["mesh", "device_id"],
                condition=models.Q(is_allowed=True),
                name="uq_devices_mesh_device_id_allowed",
            ),
            # Gateways may not: mesh.keys.v1 is keyed by the gateway node number alone.
            models.UniqueConstraint(
                fields=["device_id"],
                condition=models.Q(is_allowed=True, is_gateway=True),
                name="uq_devices_gateway_device_id_allowed",
            ),
        ]

    @property
    def protocol(self) -> str:
        """The protocol version this device's packets are decoded with: its mesh's."""
        return self.mesh.protocol

    @property
    def firmware_protocol(self) -> str | None:
        """The protocol version the device's reported firmware speaks, or None while it has reported none."""
        return protocols.of_firmware(self.firmware_version)

    @property
    def protocol_ahead(self) -> bool:
        """Whether the device runs a newer protocol than its mesh in a way that loses or misreads readings."""
        firmware = self.firmware_protocol
        return protocols.is_newer(self.observed_protocol, self.mesh.protocol) or (
            protocols.is_newer(firmware, self.mesh.protocol) and not protocols.compatible(firmware, self.mesh.protocol)
        )

    @property
    def protocol_behind(self) -> bool:
        """Whether the device's firmware speaks an older protocol than its mesh, which reads some values differently."""
        firmware = self.firmware_protocol
        return (
            firmware is not None
            and protocols.is_newer(self.mesh.protocol, firmware)
            and not protocols.compatible(firmware, self.mesh.protocol)
        )

    @property
    def protocol_mismatch(self) -> bool:
        """Whether readings from the device are lost or misread under its mesh's protocol version."""
        return self.protocol_ahead or self.protocol_behind

    def __str__(self) -> str:
        """Node number in the wire form a Meshtastic client shows, plus whatever
        name is known for it."""
        described = self.label or self.name or self.short_name
        if described:
            return f"{described} ({node_ids.to_hex(self.device_id)})"
        return f"{'gateway' if self.is_gateway else 'node'} {node_ids.to_hex(self.device_id)}"


class Traceroute(models.Model):
    """A traceroute packet, stored once however many gateways heard it.

    `from_node` sent the packet and `to_node` was its destination; for a reply
    (`request_id` set) that is the reverse of the traceroute's own direction.
    Routes are node numbers and SNRs are in dB, null where not measured.
    """

    id = models.BigAutoField(primary_key=True)
    mesh = models.ForeignKey(Mesh, on_delete=models.CASCADE, related_name="traceroutes")
    from_node = models.BigIntegerField()
    to_node = models.BigIntegerField()
    packet_id = models.BigIntegerField()
    request_id = models.BigIntegerField(null=True, blank=True)
    route = models.JSONField(default=list)
    snr_towards = models.JSONField(default=list)
    route_back = models.JSONField(default=list)
    snr_back = models.JSONField(default=list)
    gateway_ids = models.JSONField(default=list)
    heard_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "traceroutes"
        constraints = [
            models.UniqueConstraint(fields=["mesh", "from_node", "packet_id"], name="uq_traceroutes_packet"),
        ]


class RfLinkSource(models.TextChoices):
    TRACEROUTE = "traceroute"
    NEIGHBORINFO = "neighborinfo"
    DIRECT = "direct"


class RfLink(models.Model):
    """One node heard by another over radio, as one source reports it.

    Directional: `from_node` transmitted and `to_node` measured the SNR.
    """

    id = models.BigAutoField(primary_key=True)
    mesh = models.ForeignKey(Mesh, on_delete=models.CASCADE, related_name="rf_links")
    from_node = models.BigIntegerField()
    to_node = models.BigIntegerField()
    source = models.CharField(max_length=16, choices=RfLinkSource.choices)
    samples = models.PositiveIntegerField(default=0)
    snr_sum = models.FloatField(default=0.0)
    last_snr = models.FloatField(null=True, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "rf_links"
        constraints = [
            models.UniqueConstraint(fields=["mesh", "from_node", "to_node", "source"], name="uq_rf_links_pair_source"),
        ]


def _default_streams() -> list[str]:
    return ["decoded"]


class Sink(models.Model):
    """Readings an operator's consumer subscribes to on this instance's EMQX.

    The consumer's password lives only in EMQX, hashed; it is shown once when set.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=255, null=True, blank=True)
    # A non-empty subset of mesh_things.streams.STREAMS.
    streams = models.JSONField(default=_default_streams)
    created_by = models.ForeignKey(
        Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_sinks"
    )
    # Set when its terms acceptance lapsed: nothing is sent and its consumer is refused until renewed.
    paused_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sinks"

    def __str__(self) -> str:
        return self.label or str(self.id)

    @property
    def current_terms_acceptance(self):
        return self.terms_acceptances.order_by("-accepted_at").first()


class MeshSink(models.Model):
    """Every node of a mesh, including those that appear later, goes to the sink."""

    mesh = models.ForeignKey(Mesh, on_delete=models.CASCADE, related_name="sink_links")
    sink = models.ForeignKey(Sink, on_delete=models.CASCADE, related_name="mesh_links")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "mesh_sinks"
        constraints = [models.UniqueConstraint(fields=["mesh", "sink"], name="uq_mesh_sink")]


class DeviceSink(models.Model):
    """One node's readings go to the sink."""

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="sink_links")
    sink = models.ForeignKey(Sink, on_delete=models.CASCADE, related_name="device_links")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "device_sinks"
        constraints = [models.UniqueConstraint(fields=["device", "sink"], name="uq_device_sink")]


class SinkInstruction(models.Model):
    """Append-only record of the controller's instruction to send a device's readings to a
    sink or to stop (GDPR Art. 28(3)(a), Art. 5(2)).

    Kept after the device or owner is deleted, so both are snapshotted.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # "archive", or "sink:<uuid>" for an MQTT sink.
    sink = models.CharField(max_length=64)
    enabled = models.BooleanField()
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    mesh_id = models.UUIDField()
    # Null when the instruction covers the whole mesh.
    node_id = models.BigIntegerField(null=True, blank=True)
    given_by = models.ForeignKey(Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    given_by_name = models.CharField(max_length=255)
    given_by_email = models.EmailField()
    given_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "sink_instructions"
        indexes = [models.Index(fields=["mesh_id", "node_id", "given_at"], name="sink_instr_mesh_node_at")]

    def __str__(self) -> str:
        state = "on" if self.enabled else "off"
        target = f"mesh {self.mesh_id}" if self.node_id is None else node_ids.to_hex(self.node_id)
        return f"{self.sink} {state} for {target} by {self.given_by_email} ({self.given_at:%Y-%m-%d})"


class MeasurementType(models.Model):
    """Definition of one physical quantity"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payload_kind = models.CharField(max_length=64)  # e.g. "telemetry:environment_metrics"
    field_name = models.CharField(max_length=64)  # e.g. "temperature"
    display_name = models.CharField(max_length=255, null=True, blank=True)
    description = models.TextField(null=True, blank=True)  # proto comment
    native_unit = models.CharField(max_length=32, null=True, blank=True)  # "degC", "V", "ug/m3", "%"
    quantity_kind = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        choices=[
            ("physical_property", "Physical property"),
            ("concentration", "Concentration"),
            ("count", "Count"),
            ("ratio", "Ratio/percent"),
            ("other", "Other"),
        ],
    )
    vocabulary_uri = models.URLField(null=True, blank=True)  # QUDT/EIONET concept URI
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "measurement_types"
        constraints = [models.UniqueConstraint(fields=["payload_kind", "field_name"], name="uq_measurement_type")]

    def __str__(self) -> str:
        return channel_name(self.payload_kind, self.field_name)


class TelemetryVariant(models.Model):
    """Meshtastic Telemetry protobuf "variant"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payload_kind = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255, null=True, blank=True)
    model = models.CharField(max_length=255, null=True, blank=True)
    datasheet_url = models.URLField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    default_reading_interval_seconds = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "telemetry_variants"

    def __str__(self) -> str:
        return self.name or self.payload_kind


class TelemetryVariantMeasurement(models.Model):
    """Declares that a TelemetryVariant has a given MeasurementType."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    telemetry_variant = models.ForeignKey(TelemetryVariant, on_delete=models.CASCADE, related_name="measurement_links")
    measurement_type = models.ForeignKey(
        MeasurementType, on_delete=models.CASCADE, related_name="telemetry_variant_links"
    )
    # Unused since alarm rules. Kept one release so the previous version can run; drop it in the next.
    default_enabled_detectors = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "telemetry_variant_measurements"
        constraints = [
            models.UniqueConstraint(
                fields=["telemetry_variant", "measurement_type"], name="uq_telemetry_variant_measurement"
            )
        ]

    def __str__(self) -> str:
        return f"{self.measurement_type} on {self.telemetry_variant}"


class DeviceTelemetryVariant(models.Model):
    """
    Auto-created.
    Read via GET /devices/{uuid}/telemetry-variants.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="telemetry_variants")
    telemetry_variant = models.ForeignKey(TelemetryVariant, on_delete=models.CASCADE, related_name="device_links")
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "device_telemetry_variants"
        constraints = [
            models.UniqueConstraint(fields=["device", "telemetry_variant"], name="uq_device_telemetry_variant")
        ]

    def __str__(self) -> str:
        return f"{self.telemetry_variant} on {self.device}"


class Measurement(models.Model):
    """One measurement channel a DeviceTelemetryVariant produces"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device_telemetry_variant = models.ForeignKey(DeviceTelemetryVariant, on_delete=models.CASCADE, related_name="measurements")
    measurement_type = models.ForeignKey(MeasurementType, on_delete=models.CASCADE, related_name="measurements")
    # Unused since alarm rules. Kept one release so the previous version can run; drop them in the next.
    enabled_detectors = models.JSONField(null=True, blank=True, default=None)
    valid_min = models.FloatField(null=True, blank=True)
    valid_max = models.FloatField(null=True, blank=True)
    # The postprocessing computing this channel; null for anything the device reports.
    produced_by = models.ForeignKey(
        "DevicePostprocessing", on_delete=models.CASCADE, null=True, blank=True, related_name="outputs"
    )
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "measurements"
        constraints = [
            models.UniqueConstraint(
                fields=["device_telemetry_variant", "measurement_type"],
                name="uq_measurement_device_telemetry_variant_type",
            )
        ]

    def __str__(self) -> str:
        return f"{self.measurement_type} on {self.device_telemetry_variant.device}"


class AlarmRule(models.Model):
    """One check on a channel of a device, or on the whole device for `absence`"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="alarm_rules")
    measurement = models.ForeignKey(
        Measurement, on_delete=models.CASCADE, null=True, blank=True, related_name="alarm_rules"
    )
    detector = models.CharField(max_length=32, choices=detectors.DETECTOR_CHOICES)
    name = models.CharField(max_length=80, blank=True, default="")
    severity = models.CharField(max_length=16, choices=detectors.SEVERITY_CHOICES, default=detectors.WARNING)
    is_enabled = models.BooleanField(default=True)
    # range only, at least one of the two
    valid_min = models.FloatField(null=True, blank=True)
    valid_max = models.FloatField(null=True, blank=True)
    # flat_value and absence only
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "alarm_rules"
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(detector=detectors.ABSENCE, measurement__isnull=True)
                | (~models.Q(detector=detectors.ABSENCE) & models.Q(measurement__isnull=False)),
                name="ck_alarm_rules_scope",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(detector=detectors.RANGE)
                    & (models.Q(valid_min__isnull=False) | models.Q(valid_max__isnull=False))
                )
                | (~models.Q(detector=detectors.RANGE) & models.Q(valid_min__isnull=True, valid_max__isnull=True)),
                name="ck_alarm_rules_limits",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    detector__in=[detectors.FLAT_VALUE, detectors.ABSENCE], duration_seconds__isnull=False
                )
                | (
                    ~models.Q(detector__in=[detectors.FLAT_VALUE, detectors.ABSENCE])
                    & models.Q(duration_seconds__isnull=True)
                ),
                name="ck_alarm_rules_duration",
            ),
            # It has no settings, so a second one would only repeat the alarm.
            models.UniqueConstraint(
                fields=["measurement"],
                condition=models.Q(detector=detectors.COMPLETENESS),
                name="uq_alarm_rules_completeness",
            ),
        ]

    @property
    def channel(self) -> str | None:
        return str(self.measurement.measurement_type) if self.measurement_id else None

    def __str__(self) -> str:
        return self.name or f"{self.detector} on {self.channel or self.device}"


@receiver(post_delete, sender=Measurement)
def drop_orphaned_derived_type(sender, instance: Measurement, **kwargs) -> None:
    """Drop a derived channel's catalog type with its last Measurement, so its unit
    cannot refuse a later attach. Fires on cascades too: a device, mesh or owner
    deletion removes outputs without going through postprocessing."""
    MeasurementType.objects.filter(
        pk=instance.measurement_type_id,
        payload_kind=DERIVED_KIND,
        measurements__isnull=True,
        telemetry_variant_links__isnull=True,
    ).delete()


class DevicePostprocessing(models.Model):
    """A blueprint version applied to one device, with its own wiring and calibration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="postprocessings")
    # RESTRICT rather than PROTECT so deleting the owner of both still cascades.
    blueprint_version = models.ForeignKey(BlueprintVersion, on_delete=models.RESTRICT, related_name="attachments")
    # Prepended to every derived field name, so one blueprint can run twice on a device.
    output_prefix = models.CharField(max_length=64, blank=True, default="")
    # Null falls back to half the device's reading interval.
    tolerance_seconds = models.PositiveIntegerField(null=True, blank=True)
    is_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "device_postprocessings"

    def __str__(self) -> str:
        return f"{self.blueprint_version} on {self.device}"


class PostprocessingInputBinding(models.Model):
    """Wires one blueprint input slot to a channel of the device."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device_postprocessing = models.ForeignKey(
        DevicePostprocessing, on_delete=models.CASCADE, related_name="input_bindings"
    )
    slot = models.CharField(max_length=64)
    # RESTRICT keeps a postprocessing from losing an input that another one
    # produces, while still letting a whole device be deleted.
    measurement = models.ForeignKey(Measurement, on_delete=models.RESTRICT, related_name="consumers")

    class Meta:
        db_table = "postprocessing_input_bindings"
        constraints = [
            models.UniqueConstraint(fields=["device_postprocessing", "slot"], name="uq_input_binding_slot")
        ]

    def __str__(self) -> str:
        return f"{self.slot} <- {self.measurement.measurement_type}"


class StepCalibration(models.Model):
    """Calibration of one step on one device, in force from `valid_from`.

    Append-only history, so reprocessing old data applies the calibration that
    was in force at the time.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device_postprocessing = models.ForeignKey(
        DevicePostprocessing, on_delete=models.CASCADE, related_name="calibrations"
    )
    step_key = models.SlugField(max_length=64)
    # A calibration only applies to a step still running the same algorithm.
    function_name = models.CharField(max_length=128)
    params = models.JSONField(default=dict)
    valid_from = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "step_calibrations"
        ordering = ["step_key", "valid_from"]

    def __str__(self) -> str:
        return f"{self.step_key} from {self.valid_from:%Y-%m-%d %H:%M}"


class BackfillStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


class PostprocessingBackfill(models.Model):
    """A request to run a postprocessing over stored history, picked up by the quality worker."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device_postprocessing = models.ForeignKey(
        DevicePostprocessing, on_delete=models.CASCADE, related_name="backfills"
    )
    start = models.DateTimeField()
    stop = models.DateTimeField()
    # Also rerun the postprocessings reading this one's outputs, in order.
    include_dependants = models.BooleanField(default=False)
    status = models.CharField(max_length=16, choices=BackfillStatus.choices, default=BackfillStatus.PENDING)
    requested_by = models.ForeignKey(Owner, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    points_published = models.PositiveIntegerField(default=0)
    error = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "postprocessing_backfills"
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"{self.device_postprocessing} {self.start:%Y-%m-%d}..{self.stop:%Y-%m-%d} ({self.status})"
