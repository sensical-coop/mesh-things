"""Plans: what each account may hold, and the checks that hold it there.

With `PLAN_LIMITS_ENABLED`, every owner is held to the plan a superuser granted them, or to
Free without one: a number of meshes, active devices, sources and sinks, each of which the
grant can override for that account alone. Superusers are never limited, nor is anything a
superuser does for another account. Off, nothing is limited.

An active device is an allowed one heard, or registered, within `ACTIVE_DEVICE_DAYS`, so a
node that stops transmitting frees its place without anyone deleting it.
"""
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from .models import AccountPlan, Device, Mesh, Owner, Plan, Sink, Source

FREE = "free"
LIMITS = ("meshes", "active_devices", "sources", "sinks")
LIMIT_NAMES = {"meshes": "meshes", "active_devices": "active devices", "sources": "sources", "sinks": "sinks"}
DEVICE_NOTICE_KEY = "plans:device-limit-notice:{owner_id}"
DEVICE_NOTICE_SECONDS = 24 * 3600


class PlanLimitReached(APIException):
    """The account's plan does not allow one more of something."""

    status_code = status.HTTP_403_FORBIDDEN
    default_code = "plan_limit"

    def __init__(self, kind: str, limit: int, plan: Plan):
        super().__init__()
        # Set as is, since APIException would turn every value into a string, the limit included.
        self.detail = {
            "detail": f"Your {plan.name} plan allows {limit} {LIMIT_NAMES[kind]}. "
            "Ask for a higher plan, or remove one you no longer need.",
            "code": "plan_limit",
            "limit": kind,
            "max": limit,
            "plan": plan.code,
        }


def limits_enabled() -> bool:
    return settings.PLAN_LIMITS_ENABLED


def plan_of(owner: Owner) -> tuple[Plan, AccountPlan | None]:
    """The owner's plan, and their grant if a superuser made one."""
    granted = AccountPlan.objects.select_related("plan").filter(owner=owner).first()
    if granted is not None:
        return granted.plan, granted
    return Plan.objects.get(code=FREE), None


def limits_for(owner: Owner, plan: Plan | None = None, granted: AccountPlan | None = None) -> dict[str, int | None]:
    """Each limit of the owner's plan, with the grant's overrides applied; None is unlimited.

    Pass the `plan` and `granted` already read from `plan_of`, so both describe the same moment.
    """
    if plan is None:
        plan, granted = plan_of(owner)
    limits = {}
    for kind in LIMITS:
        override = getattr(granted, f"max_{kind}", None) if granted else None
        limits[kind] = override if override is not None else getattr(plan, f"max_{kind}")
    return limits


def active_devices(owner: Owner):
    since = timezone.now() - timedelta(days=settings.ACTIVE_DEVICE_DAYS)
    return Device.objects.filter(mesh__owner=owner, is_allowed=True).filter(
        Q(last_seen__gte=since) | Q(last_seen__isnull=True, created_at__gte=since)
    )


def usage(owner: Owner, kind: str) -> int:
    if kind == "meshes":
        return Mesh.objects.filter(owner=owner).count()
    if kind == "active_devices":
        return active_devices(owner).count()
    if kind == "sources":
        return Source.objects.filter(created_by=owner).count()
    return Sink.objects.filter(created_by=owner).count()


def usage_for(owner: Owner) -> dict[str, int]:
    return {kind: usage(owner, kind) for kind in LIMITS}


def is_limited(owner: Owner) -> bool:
    return limits_enabled() and not owner.is_superuser


def has_room(owner: Owner, kind: str, adding: int = 1) -> bool:
    """Whether the owner's plan allows `adding` more of `kind`."""
    if not is_limited(owner):
        return True
    limit = limits_for(owner)[kind]
    return limit is None or usage(owner, kind) + adding <= limit


def check(owner: Owner, kind: str, actor: Owner | None = None, adding: int = 1) -> None:
    """Refuse one more of `kind` beyond the owner's plan, unless a superuser is acting.

    Raises:
        PlanLimitReached: The plan does not allow it.
    """
    if actor is not None and actor.is_superuser:
        return
    if not has_room(owner, kind, adding):
        plan, _ = plan_of(owner)
        raise PlanLimitReached(kind, limits_for(owner)[kind], plan)


def note_device_limit(owner: Owner, mesh: Mesh, device_id: int) -> bool:
    """Email the owner that a node was registered rejected for lack of room, at most once a day.

    Returns:
        Whether the email was sent.
    """
    from .emailing import send_plan_device_limit_email

    if not cache.add(DEVICE_NOTICE_KEY.format(owner_id=owner.id), "1", timeout=DEVICE_NOTICE_SECONDS):
        return False
    try:
        send_plan_device_limit_email(owner, mesh, device_id, limits_for(owner)["active_devices"])
    except Exception:
        # Tried again on the next node over the limit.
        cache.delete(DEVICE_NOTICE_KEY.format(owner_id=owner.id))
        raise
    return True
