"""Plans: what each account may hold, and the checks that hold it there.

With `PLAN_LIMITS_ENABLED`, every owner is held to the plan a superuser granted them, or to
Free without one: a number of meshes, active devices, sources and sinks, each of which the
grant can override for that account alone. Superusers are never limited, nor is anything a
superuser does for another account. Off, nothing is limited.

An active device is an allowed one heard, or registered, within `ACTIVE_DEVICE_DAYS`, so a
node that stops transmitting frees its place without anyone deleting it.

Each time an account is held to a limit, a `PlanLimitHit` records it, and the first time on
a plan the owner is emailed an offer of a higher one.
"""
from datetime import timedelta

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db.models import F, Q
from django.db.models.functions import Greatest
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from .models import AccountPlan, Device, Mesh, Owner, Plan, PlanLimitHit, Sink, Source

log = structlog.get_logger()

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


def lock_plans() -> None:
    """Hold every plan until the transaction ends, as each grant, revocation and plan edit does.

    One at a time, none compares retentions with a plan another is changing. A caller that
    also locks an owner locks it first.
    """
    list(Plan.objects.select_for_update().order_by("code"))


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


def owners_on(plan: Plan):
    """The accounts a plan applies to: those granted it, and for Free those granted nothing. Never superusers."""
    owners = Owner.objects.filter(is_superuser=False)
    if plan.code == FREE:
        return owners.filter(Q(account_plan__isnull=True) | Q(account_plan__plan=plan))
    return owners.filter(account_plan__plan=plan)


def keeps_less(new_days: int | None, old_days: int | None) -> bool:
    """Whether a retention of `new_days` keeps less than one of `old_days`; None keeps as long as the terms."""
    return new_days is not None and (old_days is None or new_days < old_days)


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
        plan, granted = plan_of(owner)
        record_limit_hit(owner, kind, plan, granted)
        raise PlanLimitReached(kind, limits_for(owner, plan, granted)[kind], plan)


def record_limit_hit(owner: Owner, kind: str, plan: Plan | None = None, granted: AccountPlan | None = None) -> bool:
    """Record that the owner was held to the `kind` limit of their plan, and offer a higher plan the first time.

    The offer goes out once per owner, plan and limit. Neither a failed record nor a failed
    email is raised, so the caller goes on refusing as it would have; a failed offer is tried
    again on the next hit.

    Returns:
        Whether the offer email was sent now.
    """
    from .emailing import send_plan_limit_offer_email

    try:
        if plan is None:
            plan, granted = plan_of(owner)
        now = timezone.now()
        hit, created = PlanLimitHit.objects.get_or_create(
            owner=owner, plan=plan, kind=kind, defaults={"first_at": now, "last_at": now}
        )
        if not created:
            # Greatest, so a slower hit saved after a newer one does not move last_at back.
            PlanLimitHit.objects.filter(pk=hit.pk).update(count=F("count") + 1, last_at=Greatest(F("last_at"), now))
        # Claimed before sending, so two hits at once send one offer.
        if not PlanLimitHit.objects.filter(pk=hit.pk, offer_sent_at__isnull=True).update(offer_sent_at=now):
            return False
    except Exception as e:
        log.warning("plan_limit_hit_not_recorded", owner_id=str(owner.id), kind=kind, error=str(e))
        return False
    try:
        limit = limits_for(owner, plan, granted)[kind]
        send_plan_limit_offer_email(owner, plan, kind, limit, LIMIT_NAMES[kind])
    except Exception as e:
        log.warning("plan_limit_offer_failed", owner_id=str(owner.id), kind=kind, error=str(e))
        try:
            PlanLimitHit.objects.filter(pk=hit.pk).update(offer_sent_at=None)
        except Exception as reset_error:
            log.warning("plan_limit_offer_claim_not_reset", owner_id=str(owner.id), kind=kind, error=str(reset_error))
        return False
    if kind == "active_devices":
        # The offer tells of the limit too, so no device notice follows it that day.
        try:
            cache.set(DEVICE_NOTICE_KEY.format(owner_id=owner.id), "1", timeout=DEVICE_NOTICE_SECONDS)
        except Exception as e:
            log.warning("plan_device_notice_cooldown_not_set", owner_id=str(owner.id), error=str(e))
    return True


def note_device_limit(owner: Owner, mesh: Mesh, device_id: int) -> bool:
    """Record a node registered rejected for lack of room, and email the owner about it at most once a day.

    The first time, the offer of a higher plan is that email.

    Returns:
        Whether an email was sent.
    """
    from .emailing import send_plan_device_limit_email

    if record_limit_hit(owner, "active_devices"):
        return True
    if not cache.add(DEVICE_NOTICE_KEY.format(owner_id=owner.id), "1", timeout=DEVICE_NOTICE_SECONDS):
        return False
    try:
        send_plan_device_limit_email(owner, mesh, device_id, limits_for(owner)["active_devices"])
    except Exception:
        # Tried again on the next node over the limit.
        cache.delete(DEVICE_NOTICE_KEY.format(owner_id=owner.id))
        raise
    return True
