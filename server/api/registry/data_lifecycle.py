"""Terms renewal, pausing on lapse, and scheduled deletion of stored readings.

Mesh terms (a mesh on the default broker), source terms and sink terms follow one workflow. With a
retention period, an acceptance lasts that long; its owner is emailed before it lapses
and renews by accepting again. A lapse stops ingestion first (the mesh's gateways are
deregistered, or the source's bridge removed), then schedules the affected readings for
deletion after `DATA_DELETION_GRACE_DAYS`, during which renewing cancels it. A sink stores
nothing, so its lapse only stops it sending and refuses its consumer. Account
terms never lapse. With terms not enforced (a self-hosted instance) none of this runs,
and anything a lapse paused is resumed. Each step is idempotent, so `run_pass` can
resume after a failure.

Each pass also restores the sinks' broker rules if another writer on the shared broker dropped
them, discards sink consumers' broker sessions that have been offline too long or queued too
much, which the broker's own limits would let grow for weeks, tells operators about sources
that stay disconnected and sinks nobody is connected to, reminds owners of meshes on a
deprecated protocol version, and repairs the decoder's gateway keys and rejected nodes where
a failed publish left them out of step (`decoder_state`). Once a day, while plans are
enforced, it deletes readings older than their plan keeps (six months on Free) from its
accounts' meshes.
"""
from datetime import datetime, timedelta

import structlog
from dateutil.relativedelta import relativedelta
from django.db.models import F
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from mesh_things import protocols
from mesh_things.env import env_str

from .data_store import get_data_store
from .disk_alert import check_disk
from .emailing import (
    send_mesh_terms_lapsed_email,
    send_plan_changed_email,
    send_plan_ending_email,
    send_protocol_retiring_email,
    send_mesh_terms_renewal_email,
    send_sink_terms_lapsed_email,
    send_sink_terms_renewal_email,
    send_source_terms_lapsed_email,
    send_source_terms_renewal_email,
)
from .emqx_client import get_emqx_client
from .kafka_publisher import get_publisher
from .models import (
    AccountPlan,
    DataDeletion,
    DataDeletionReason,
    DataDeletionStatus,
    Mesh,
    Owner,
    Plan,
    Sink,
    Source,
    TermsAcceptance,
    TermsKind,
)
from . import decoder_state, plans, topology
from .status_alerts import (
    check_protocol_mismatches,
    check_silent_sources,
    check_sinks,
    check_source_rates,
    check_sources,
)
from .terms import terms, terms_enforced, text_hash

log = structlog.get_logger()

# Longer than a writer's flush interval or any lag it catches up on.
RECHECK_DONE_DELETIONS_DAYS = 7

PLAN_RETENTION_KEY = "lifecycle:plan-retention-pass"
# A little under a day, so an hourly pass does not slip a day each time.
PLAN_RETENTION_EVERY_SECONDS = 23 * 3600


def acceptance_expiry(kind: str, accepted_at: datetime) -> datetime | None:
    if kind == TermsKind.ACCOUNT or not settings.DATA_RETENTION_DAYS:
        return None
    return accepted_at + timedelta(days=settings.DATA_RETENTION_DAYS)


def record_acceptance(
    kind: str,
    owner: Owner,
    locale: str | None,
    mesh: Mesh | None = None,
    source: Source | None = None,
    sink: Sink | None = None,
) -> TermsAcceptance:
    """Record that `owner` accepted the current terms of `kind`, as served in `locale`.

    Records nothing, and returns None, when terms are not enforced.
    """
    if not terms_enforced():
        return None
    served = terms(kind, locale)
    now = timezone.now()
    return TermsAcceptance.objects.create(
        kind=kind,
        owner=owner,
        mesh=mesh,
        source=source,
        sink=sink,
        acceptor_name=owner.name,
        acceptor_email=owner.email,
        terms_version=served["version"],
        locale=served["locale"],
        text_hash=text_hash(served),
        accepted_at=now,
        expires_at=acceptance_expiry(kind, now),
    )


def _lapsed(acceptance: TermsAcceptance | None, now: datetime) -> bool:
    # No acceptance means nothing to lapse.
    return acceptance is not None and acceptance.expires_at is not None and acceptance.expires_at <= now


def _due_for_notice(acceptance: TermsAcceptance | None, now: datetime) -> bool:
    if acceptance is None or acceptance.expires_at is None or acceptance.renewal_notice_sent_at is not None:
        return False
    return now < acceptance.expires_at <= now + timedelta(days=settings.TERMS_RENEWAL_NOTICE_DAYS)


def schedule_mesh_deletion(
    mesh_id, reason: str, source_id=None, requested_by: Owner | None = None, data_until: datetime | None = None
) -> DataDeletion:
    now = timezone.now()
    deletion = DataDeletion.objects.create(
        mesh_id=mesh_id,
        source_id=source_id,
        reason=reason,
        requested_by=requested_by,
        requested_at=now,
        delete_after=now + timedelta(days=settings.DATA_DELETION_GRACE_DAYS),
        data_until=data_until,
    )
    log.info("Scheduled mesh data deletion", mesh_id=str(mesh_id), reason=reason, delete_after=str(deletion.delete_after))
    return deletion


def cancel_mesh_deletions(mesh_ids, reason: str, source_id) -> int:
    """Cancel pending deletions that are no longer wanted, e.g. after a renewal."""
    return DataDeletion.objects.filter(
        mesh_id__in=list(mesh_ids), reason=reason, source_id=source_id, status=DataDeletionStatus.PENDING
    ).update(status=DataDeletionStatus.CANCELLED, completed_at=timezone.now())


def _publish_mesh_gateways(mesh: Mesh, paused: bool) -> None:
    """Deregister (paused) or re-register the mesh's allowed gateways."""
    publisher = get_publisher()
    for gateway in mesh.devices.filter(is_gateway=True, is_allowed=True):
        if paused:
            publisher.publish_gateway_delete(gateway)
        else:
            publisher.publish_gateway_upsert(gateway, mesh)


def resume_source(source: Source) -> None:
    """Re-create a paused source's bridge and cancel the deletions its lapse scheduled.

    Raises if the bridge cannot be re-created; the source then stays paused.
    """
    if source.paused_at is None:
        return
    get_emqx_client().apply_source(source)
    with transaction.atomic():
        source.paused_at = None
        source.save(update_fields=["paused_at"])
        cancel_mesh_deletions(
            source.meshes.values_list("id", flat=True), DataDeletionReason.TERMS_LAPSED, source.id
        )


def restart_source(source: Source) -> None:
    """Re-apply a source's bridge, re-creating anything missing, then make it subscribe again.

    Raises if the broker refuses either step.
    """
    client = get_emqx_client()
    client.apply_source(source)
    client.restart_source(str(source.id))


def resume_sink(sink: Sink) -> None:
    """Let a paused sink's consumer back in and start sending again.

    Raises if the broker or the pipeline cannot be told; the sink then stays paused.
    """
    if sink.paused_at is None:
        return
    get_emqx_client().apply_sink(str(sink.id))
    get_publisher().publish_sink(sink.id, sink.streams)
    sink.paused_at = None
    sink.save(update_fields=["paused_at"])


def resume_mesh(mesh: Mesh) -> None:
    """Re-register a paused mesh's gateways and cancel the deletion its lapse scheduled.

    Raises if a gateway cannot be republished; the mesh then stays paused.
    """
    if mesh.paused_at is None:
        return
    paused_at = mesh.paused_at
    # Cleared first, so the upserts carry the resumed mesh.
    mesh.paused_at = None
    try:
        _publish_mesh_gateways(mesh, paused=False)
    except Exception:
        mesh.paused_at = paused_at
        raise
    with transaction.atomic():
        mesh.save(update_fields=["paused_at"])
        cancel_mesh_deletions([mesh.id], DataDeletionReason.TERMS_LAPSED, None)


def send_renewal_notices(now: datetime) -> int:
    """Email the owner of every mesh or source whose acceptance lapses within the notice window."""
    if not terms_enforced() or not settings.DATA_RETENTION_DAYS:
        return 0
    sent = 0
    for source in Source.objects.filter(paused_at__isnull=True, created_by__isnull=False).select_related("created_by"):
        acceptance = source.current_terms_acceptance
        if _due_for_notice(acceptance, now) and _notify(send_source_terms_renewal_email, source, acceptance):
            sent += _mark_notified(acceptance, now)
    for mesh in Mesh.objects.filter(source__isnull=True, paused_at__isnull=True).select_related("owner"):
        acceptance = mesh.current_terms_acceptance
        if _due_for_notice(acceptance, now) and _notify(send_mesh_terms_renewal_email, mesh, acceptance):
            sent += _mark_notified(acceptance, now)
    for sink in Sink.objects.filter(paused_at__isnull=True, created_by__isnull=False).select_related("created_by"):
        acceptance = sink.current_terms_acceptance
        if _due_for_notice(acceptance, now) and _notify(send_sink_terms_renewal_email, sink, acceptance):
            sent += _mark_notified(acceptance, now)
    return sent


def send_protocol_notices(now: datetime) -> int:
    """Email the owner of every mesh on a deprecated protocol version, once within the notice
    window before its sunset, and once more when the sunset passes."""
    today = now.date()
    notice = timedelta(days=settings.PROTOCOL_SUNSET_NOTICE_DAYS)
    retiring = [
        p.version for p in protocols.PROTOCOLS.values()
        if protocols.status(p.version, today) in (protocols.DEPRECATED, protocols.SUNSET)
    ]
    sent = 0
    for mesh in Mesh.objects.filter(protocol__in=retiring).select_related("owner"):
        status = protocols.status(mesh.protocol, today)
        if status == protocols.DEPRECATED and mesh.protocol_sunset and today < mesh.protocol_sunset - notice:
            continue
        key = f"{mesh.protocol}:{status}"
        if mesh.protocol_notice == key or not _notify(send_protocol_retiring_email, mesh, status):
            continue
        mesh.protocol_notice = key
        mesh.save(update_fields=["protocol_notice"])
        sent += 1
    return sent


def _notify(send, *args) -> bool:
    try:
        send(*args)
    except Exception as e:
        log.warning("terms_email_failed", email=send.__name__, error=str(e))
        return False
    return True


def _mark_notified(acceptance: TermsAcceptance, now: datetime) -> int:
    acceptance.renewal_notice_sent_at = now
    acceptance.save(update_fields=["renewal_notice_sent_at"])
    return 1


def pause_lapsed_sources(now: datetime) -> int:
    """Remove the bridge of every source whose acceptance lapsed, and schedule its meshes' readings."""
    if not terms_enforced():
        return 0
    paused = 0
    for source in Source.objects.filter(paused_at__isnull=True).select_related("created_by"):
        if not _lapsed(source.current_terms_acceptance, now):
            continue
        try:
            get_emqx_client().delete_source(str(source.id))
        except Exception as e:
            log.warning("source_pause_failed", source_id=str(source.id), error=str(e))
            continue
        with transaction.atomic():
            source.paused_at = now
            source.save(update_fields=["paused_at"])
            for mesh in source.meshes.all():
                schedule_mesh_deletion(mesh.id, DataDeletionReason.TERMS_LAPSED, source_id=source.id, data_until=now)
        if source.created_by is not None:
            _notify(send_source_terms_lapsed_email, source)
        paused += 1
    return paused


def pause_lapsed_meshes(now: datetime) -> int:
    """Deregister the gateways of every default-broker mesh whose terms lapsed, and schedule its readings."""
    if not terms_enforced():
        return 0
    paused = 0
    for mesh in Mesh.objects.filter(source__isnull=True, paused_at__isnull=True).select_related("owner"):
        if not _lapsed(mesh.current_terms_acceptance, now):
            continue
        try:
            _publish_mesh_gateways(mesh, paused=True)
        except Exception as e:
            log.warning("mesh_pause_failed", mesh_id=str(mesh.id), error=str(e))
            continue
        with transaction.atomic():
            mesh.paused_at = now
            mesh.save(update_fields=["paused_at"])
            schedule_mesh_deletion(mesh.id, DataDeletionReason.TERMS_LAPSED, data_until=now)
        _notify(send_mesh_terms_lapsed_email, mesh)
        paused += 1
    return paused


def pause_lapsed_sinks(now: datetime) -> int:
    """Stop sending for every sink whose acceptance lapsed, and refuse its consumer."""
    if not terms_enforced():
        return 0
    paused = 0
    for sink in Sink.objects.filter(paused_at__isnull=True).select_related("created_by"):
        if not _lapsed(sink.current_terms_acceptance, now):
            continue
        try:
            get_publisher().publish_sink(sink.id, None)
            get_emqx_client().pause_sink(str(sink.id))
        except Exception as e:
            log.warning("sink_pause_failed", sink_id=str(sink.id), error=str(e))
            continue
        sink.paused_at = now
        sink.save(update_fields=["paused_at"])
        if sink.created_by is not None:
            _notify(send_sink_terms_lapsed_email, sink)
        paused += 1
    return paused


def _stale_session_reason(session: dict, now: datetime) -> str | None:
    queued = session.get("mqueue_len") or 0
    if settings.SINKS_MAX_QUEUED and queued > settings.SINKS_MAX_QUEUED:
        return f"{queued} messages queued"
    disconnected_at = session.get("disconnected_at")
    if session.get("connected") or not disconnected_at or not settings.SINKS_MAX_OFFLINE_HOURS:
        return None
    offline = now - datetime.fromisoformat(disconnected_at)
    if offline > timedelta(hours=settings.SINKS_MAX_OFFLINE_HOURS):
        return f"offline for {offline}"
    return None


def restore_sink_rules() -> int:
    """Write the sinks' broker rules back when another writer on the shared broker dropped them.

    Returns:
        1 when a rule was missing and restored, else 0.
    """
    if not env_str("REGISTRY__EMQX_API_URL") or not Sink.objects.exists():
        return 0
    try:
        restored = get_emqx_client().apply_sink_namespace()
    except Exception as e:
        log.warning("sink_rules_check_failed", error=str(e))
        return 0
    if restored:
        # While it was missing, any client the broker's other rules let in could read or publish sink topics.
        log.warning("sink_rules_restored")
    return int(restored)


def discard_stale_sink_sessions(now: datetime) -> int:
    """Drop sink consumers' sessions offline past SINKS_MAX_OFFLINE_HOURS or queueing past SINKS_MAX_QUEUED.

    A consumer still connected with too much queued is disconnected too: it is not keeping up.
    """
    if not env_str("REGISTRY__EMQX_API_URL"):
        return 0
    client = get_emqx_client()
    try:
        sessions = client.sink_sessions()
    except Exception as e:
        log.warning("sink_sessions_unavailable", error=str(e))
        return 0
    discarded = 0
    for session in sessions:
        reason = _stale_session_reason(session, now)
        if reason is None:
            continue
        try:
            client.discard_session(session["clientid"])
        except Exception as e:
            log.warning("sink_session_discard_failed", clientid=session["clientid"], error=str(e))
            continue
        log.info("sink_session_discarded", clientid=session["clientid"], reason=reason)
        discarded += 1
    return discarded


def purge_due_deletions(now: datetime) -> int:
    """Delete the readings of every deletion past its grace period. Failures are retried next pass."""
    due = DataDeletion.objects.filter(status=DataDeletionStatus.PENDING, delete_after__lte=now)
    return sum(run_deletion(deletion, now) for deletion in due)


def run_deletion(deletion: DataDeletion, now: datetime) -> bool:
    """Delete one deletion's readings and record the outcome; a failure leaves it pending, with its error.

    Only the lifecycle worker runs deletions, so two never run at once. A renewal can still
    cancel one in between, so its status is read again first, and the outcome is only
    written while it is still pending. A plan retention deletion holds its owner's row, then
    their plan's, in the order grants take them, so neither a grant nor an edit of the plan's
    retention can land between the check that the plan still drops the readings and their deletion.
    """
    if deletion.reason != DataDeletionReason.PLAN_RETENTION:
        return _run_deletion(deletion, now)
    with transaction.atomic():
        _lock_plan_of(deletion)
        return _run_deletion(deletion, now)


def _lock_plan_of(deletion: DataDeletion) -> None:
    """Hold the deletion's owner, then their plan, until the transaction ends."""
    owner_id = Mesh.objects.filter(pk=deletion.mesh_id).values_list("owner_id", flat=True).first()
    owner = Owner.objects.select_for_update().filter(pk=owner_id).first()
    if owner is not None:
        Plan.objects.select_for_update().get(pk=plans.plan_of(owner)[0].pk)


def _run_deletion(deletion: DataDeletion, now: datetime) -> bool:
    deletion.refresh_from_db()
    if deletion.status != DataDeletionStatus.PENDING:
        return False
    still_pending = DataDeletion.objects.filter(pk=deletion.pk, status=DataDeletionStatus.PENDING)
    if deletion.reason == DataDeletionReason.PLAN_RETENTION and not _plan_retention_still_due(deletion):
        still_pending.update(status=DataDeletionStatus.CANCELLED, completed_at=timezone.now())
        log.info("Plan retention deletion cancelled, the plan now keeps the readings", deletion_id=str(deletion.id))
        return False
    try:
        get_data_store().delete_mesh_readings(str(deletion.mesh_id), deletion.data_until or now)
    except Exception as e:
        still_pending.update(attempts=F("attempts") + 1, last_error=str(e)[:2000])
        log.warning("data_deletion_failed", deletion_id=str(deletion.id), error=str(e))
        return False
    done = still_pending.update(
        status=DataDeletionStatus.DONE, attempts=F("attempts") + 1, last_error="", completed_at=timezone.now()
    )
    log.info("Data deletion done", deletion_id=str(deletion.id), mesh_id=str(deletion.mesh_id), reason=deletion.reason)
    return bool(done)


def recheck_done_deletions(now: datetime) -> int:
    """Repeat each deletion done in the last week, so readings that reached the stores after it ran go too.

    Writers can still hold a mesh's readings when its deletion runs: the archive writer buffers
    them until its next flush, and either writer can lag behind Kafka. A deletion is repeated up
    to its own cutoff, or up to `now` for a mesh that no longer exists. A plan retention deletion
    is left alone once the owner's plan keeps the readings again, or a later downgrade's grace
    period covers them. It stays done either way; a failure is logged and tried again the next day.
    """
    since = now - timedelta(days=RECHECK_DONE_DELETIONS_DAYS)
    store = get_data_store()
    rechecked = 0
    for deletion in DataDeletion.objects.filter(status=DataDeletionStatus.DONE, completed_at__gte=since):
        try:
            with transaction.atomic():
                if deletion.reason == DataDeletionReason.PLAN_RETENTION:
                    _lock_plan_of(deletion)
                    if _in_retention_grace(deletion.mesh_id) or not _plan_retention_still_due(deletion):
                        continue
                if Mesh.objects.filter(pk=deletion.mesh_id).exists():
                    until = deletion.data_until or deletion.completed_at
                else:
                    until = now
                store.delete_mesh_readings(str(deletion.mesh_id), until)
        except Exception as e:
            log.warning("data_deletion_recheck_failed", deletion_id=str(deletion.id), error=str(e))
            continue
        rechecked += 1
    return rechecked


def _in_retention_grace(mesh_id) -> bool:
    """Whether a move to a plan that keeps less has a deletion of the mesh's readings still pending."""
    return DataDeletion.objects.filter(
        mesh_id=mesh_id, reason=DataDeletionReason.PLAN_RETENTION, status=DataDeletionStatus.PENDING
    ).exists()


def _plan_retention_still_due(deletion: DataDeletion) -> bool:
    """Whether the owner's plan, as it is now, still drops what a `plan_retention` deletion deletes.

    Checked when it runs, so a deletion scheduled by a change that something later undid,
    such as a plan edit racing a grant, deletes nothing the account's plan now keeps.
    """
    mesh = Mesh.objects.select_related("owner").filter(pk=deletion.mesh_id).first()
    if mesh is None:
        # A deleted mesh's readings go with its own deletion; this one changes nothing.
        return True
    if not plans.limits_enabled() or mesh.owner.is_superuser:
        return False
    days = plans.plan_of(mesh.owner)[0].retention_days
    return days is not None and retention_cutoff(deletion.delete_after, days) >= deletion.data_until


def resume_paused() -> int:
    """With terms no longer enforced, resume every mesh, source and sink a lapse paused.

    Their `terms_lapsed` deletions are cancelled; a failure is retried next pass.
    """
    if terms_enforced():
        return 0
    resumed = 0
    for mesh in Mesh.objects.filter(paused_at__isnull=False).select_related("owner"):
        try:
            resume_mesh(mesh)
            resumed += 1
        except Exception as e:
            log.warning("mesh_resume_failed", mesh_id=str(mesh.id), error=str(e))
    for source in Source.objects.filter(paused_at__isnull=False):
        try:
            resume_source(source)
            resumed += 1
        except Exception as e:
            log.warning("source_resume_failed", source_id=str(source.id), error=str(e))
    for sink in Sink.objects.filter(paused_at__isnull=False):
        try:
            resume_sink(sink)
            resumed += 1
        except Exception as e:
            log.warning("sink_resume_failed", sink_id=str(sink.id), error=str(e))
    return resumed


def enforce_plan_retention(now: datetime) -> int:
    """Once a day, delete readings older than their plan keeps from the meshes of accounts on it.

    Only while plans are enforced, and only for plans with a `retention_days`: Free, as
    seeded. Readings go from the time-series store and the archive alike; superusers' meshes
    are never trimmed, nor are meshes whose move to the plan is still in its grace period.
    A failure is logged and the pass is tried again on the next run.

    Returns:
        How many meshes were trimmed.
    """
    if not plans.limits_enabled():
        return 0
    try:
        if not cache.add(PLAN_RETENTION_KEY, "1", timeout=PLAN_RETENTION_EVERY_SECONDS):
            return 0
    except Exception as e:
        log.warning("plan_retention_skipped", error=str(e))
        return 0
    trimmed = failed = 0
    try:
        store = get_data_store()
        in_grace = DataDeletion.objects.filter(
            reason=DataDeletionReason.PLAN_RETENTION, status=DataDeletionStatus.PENDING
        ).values("mesh_id")
        for plan in Plan.objects.filter(retention_days__isnull=False):
            meshes = Mesh.objects.filter(owner__in=plans.owners_on(plan)).exclude(id__in=in_grace)
            for mesh_id, owner_id in meshes.values_list("id", "owner_id"):
                try:
                    if _trim_mesh(store, mesh_id, owner_id, plan, now):
                        trimmed += 1
                except Exception as e:
                    failed += 1
                    log.warning("plan_retention_failed", mesh_id=str(mesh_id), plan=plan.code, error=str(e))
    except Exception:
        # Not done, so the next pass tries again instead of waiting a day.
        cache.delete(PLAN_RETENTION_KEY)
        raise
    if failed:
        cache.delete(PLAN_RETENTION_KEY)
    return trimmed


def _trim_mesh(store, mesh_id, owner_id, plan: Plan, now: datetime) -> bool:
    """Delete one mesh's readings older than `plan` keeps, if its owner is still on it and no downgrade is pending.

    Holds the owner's row, then the plan's, in the order grants take them, for the mesh's
    deletion: a plan granted, or a plan's retention edited, meanwhile is seen before anything
    it keeps is deleted.
    """
    with transaction.atomic():
        owner = Owner.objects.select_for_update().filter(pk=owner_id).first()
        if owner is None or owner.is_superuser or plans.plan_of(owner)[0].pk != plan.pk:
            return False
        current = Plan.objects.select_for_update().get(pk=plan.pk)
        if current.retention_days is None:
            return False
        if _in_retention_grace(mesh_id):
            return False
        store.delete_mesh_readings(str(mesh_id), retention_cutoff(now, current.retention_days))
    return True


def bring_forward(deletion: DataDeletion, now: datetime) -> None:
    """Make a pending deletion due now.

    A plan retention deletion is cut to what the plan already drops today: its cutoff was
    set for the end of the grace period, and readings between the two are still kept. The
    daily trim deletes them once they age past it.
    """
    deletion.delete_after = now
    fields = ["delete_after"]
    if deletion.reason == DataDeletionReason.PLAN_RETENTION and deletion.data_until is not None:
        mesh = Mesh.objects.select_related("owner").filter(pk=deletion.mesh_id).first()
        days = plans.plan_of(mesh.owner)[0].retention_days if mesh else None
        if days is not None:
            deletion.data_until = min(deletion.data_until, retention_cutoff(now, days))
            fields.append("data_until")
    deletion.save(update_fields=fields)


def retention_cutoff(at: datetime, days: int) -> datetime:
    """The start of the hour `days` before `at`: the archive is deleted by whole hours, so this
    keeps every reading still inside the period in both stores."""
    return (at - timedelta(days=days)).replace(minute=0, second=0, microsecond=0)


def reschedule_plan_retention(owner: Owner, old_days: int | None, new_days: int | None) -> int:
    """After an account's retention goes from `old_days` to `new_days`, schedule or cancel what it deletes.

    A plan that keeps less schedules a deletion per mesh, like any other: the readings older
    than the new period go after the grace period, and the daily pass leaves those meshes
    alone until then. Moving back to a plan that keeps every reading cancels any still pending;
    one that keeps more, but not every reading, leaves them their date and deletes only what it
    drops then. Nothing happens while plans are not enforced, nor for superusers.

    Returns:
        How many deletions were scheduled.
    """
    # The same retention again (a repeated revocation, a grant of the same plan) keeps any
    # pending deletion and its grace period as they are.
    if owner.is_superuser or not plans.limits_enabled() or new_days == old_days:
        return 0
    mesh_ids = list(Mesh.objects.filter(owner=owner).values_list("id", flat=True))
    if new_days is not None and not plans.keeps_less(new_days, old_days):
        # Cancelled, the next daily pass would delete what is past the new period without its grace.
        for deletion in DataDeletion.objects.filter(
            mesh_id__in=mesh_ids, reason=DataDeletionReason.PLAN_RETENTION, status=DataDeletionStatus.PENDING
        ):
            deletion.data_until = retention_cutoff(deletion.delete_after, new_days)
            deletion.save(update_fields=["data_until"])
        return 0
    cancel_mesh_deletions(mesh_ids, DataDeletionReason.PLAN_RETENTION, None)
    if new_days is None:
        return 0
    # The readings the new period would no longer keep on the day the deletion runs.
    data_until = retention_cutoff(timezone.now() + timedelta(days=settings.DATA_DELETION_GRACE_DAYS), new_days)
    for mesh_id in mesh_ids:
        schedule_mesh_deletion(mesh_id, DataDeletionReason.PLAN_RETENTION, data_until=data_until)
    return len(mesh_ids)


def pending_plan_deletion(owner: Owner) -> DataDeletion | None:
    """The first pending deletion a move to a plan that keeps less scheduled for the owner's meshes."""
    mesh_ids = Mesh.objects.filter(owner=owner).values("id")
    return (
        DataDeletion.objects.filter(
            mesh_id__in=mesh_ids, reason=DataDeletionReason.PLAN_RETENTION, status=DataDeletionStatus.PENDING
        )
        .order_by("delete_after")
        .first()
    )


NO_OVERRIDES = {"max_meshes": None, "max_active_devices": None, "max_sources": None, "max_sinks": None}


def plan_change(owner: Owner) -> dict:
    """What the owner is told about a change of plan, read inside the change's own transaction."""
    plan, granted = plans.plan_of(owner)
    return {
        "plan": plan,
        "limits": plans.limits_for(owner, plan, granted),
        "deletion": pending_plan_deletion(owner),
        "enforced": plans.is_limited(owner),
        "ends_at": granted.ends_at if granted else None,
    }


def grant_plan(owner: Owner, plan: Plan, *, by: Owner | None, note: str = "", months: int | None = None,
               limits: dict | None = None) -> dict:
    """Put the owner on `plan` from now, for `months` or until revoked, replacing any earlier grant.

    Returns:
        What the owner is told, from plan_change().
    """
    # One transaction, so a plan change never stands without the deletions it schedules.
    with transaction.atomic():
        # Locked first, as the retention pass and other grants lock it, so each reads the
        # retention the last of them left; the plan is reloaded under the lock plan edits take.
        Owner.objects.select_for_update().filter(pk=owner.pk).first()
        plans.lock_plans()
        plan = Plan.objects.get(pk=plan.pk)
        old_retention = plans.plan_of(owner)[0].retention_days
        _end_started_request(owner)
        AccountPlan.objects.update_or_create(
            owner=owner,
            defaults={
                **NO_OVERRIDES,
                **(limits or {}),
                "plan": plan,
                "note": note,
                "granted_by": by,
                "ends_at": timezone.now() + relativedelta(months=months) if months else None,
                "end_notice_sent_at": None,
            },
        )
        reschedule_plan_retention(owner, old_retention, plan.retention_days)
        return plan_change(owner)


def _end_started_request(owner: Owner) -> None:
    """Record that the plan the owner started from a request, if any, stops now."""
    owner.plan_requests.filter(started_at__isnull=False, ended_at__isnull=True).update(ended_at=timezone.now())


def revoke_plan(owner: Owner, ended_by: datetime | None = None) -> dict | None:
    """Return the owner to Free, or only when their plan ends by `ended_by`.

    Returns:
        What the owner is told, or None when there was no grant to revoke.
    """
    with transaction.atomic():
        Owner.objects.select_for_update().filter(pk=owner.pk).first()
        plans.lock_plans()
        grants = AccountPlan.objects.filter(owner=owner)
        if ended_by is not None:
            # Read again under the lock: a superuser may have granted a new plan since.
            grants = grants.filter(ends_at__lte=ended_by)
        old_retention = plans.plan_of(owner)[0].retention_days
        revoked, _ = grants.delete()
        if not revoked:
            return None
        _end_started_request(owner)
        reschedule_plan_retention(owner, old_retention, plans.plan_of(owner)[0].retention_days)
        return plan_change(owner)


def email_plan_change(owner: Owner, change: dict, cause: str, note: str = "", ended_plan: str | None = None) -> None:
    """Email the owner a change of plan once it has committed; `cause` is granted, started, revoked or ended."""
    try:
        send_plan_changed_email(
            owner, change["plan"], change["limits"], note, cause, change["deletion"], change["enforced"],
            change["ends_at"], ended_plan,
        )
    except Exception as e:
        # The change stands; the owner sees it on their plan page.
        log.warning("plan_changed_email_failed", owner_id=str(owner.id), error=str(e))


def send_plan_end_notices(now: datetime) -> int:
    """Email every owner whose plan ends within the notice window, once per grant."""
    notice = timedelta(days=settings.PLAN_END_NOTICE_DAYS)
    sent = 0
    due = AccountPlan.objects.filter(ends_at__gt=now, ends_at__lte=now + notice, end_notice_sent_at__isnull=True)
    for granted in due.select_related("owner", "plan"):
        if _notify(send_plan_ending_email, granted.owner, granted.plan, granted.ends_at, plans.is_limited(granted.owner)):
            # A grant replacing this one while the email went out keeps its own notice to come.
            AccountPlan.objects.filter(
                owner_id=granted.owner_id, granted_at=granted.granted_at, end_notice_sent_at__isnull=True
            ).update(end_notice_sent_at=now)
            sent += 1
    return sent


def expire_plans(now: datetime) -> int:
    """Return every account whose plan has ended to Free, as a revocation does, and email its owner."""
    expired = 0
    for granted in AccountPlan.objects.filter(ends_at__lte=now).select_related("owner", "plan"):
        ended = granted.plan.name
        change = revoke_plan(granted.owner, ended_by=now)
        if change is None:
            continue
        log.info("Plan ended", owner_id=str(granted.owner_id), plan=granted.plan_id)
        email_plan_change(granted.owner, change, "ended", ended_plan=ended)
        expired += 1
    return expired


def reschedule_plan_retention_for(plan: Plan, old_days: int | None) -> int:
    """`reschedule_plan_retention` for every account on `plan`, after its `retention_days` changed."""
    return sum(reschedule_plan_retention(owner, old_days, plan.retention_days) for owner in plans.owners_on(plan))


def run_pass(now: datetime | None = None) -> dict:
    now = now or timezone.now()
    return {
        "renewal_notices": send_renewal_notices(now),
        "protocol_notices": send_protocol_notices(now),
        "paused_sources": pause_lapsed_sources(now),
        "paused_meshes": pause_lapsed_meshes(now),
        "paused_sinks": pause_lapsed_sinks(now),
        "resumed": resume_paused(),
        "deletions_done": purge_due_deletions(now),
        "plan_end_notices": send_plan_end_notices(now),
        "plans_expired": expire_plans(now),
        "plan_retention_trimmed": enforce_plan_retention(now),
        "sink_sessions_discarded": discard_stale_sink_sessions(now),
        "sink_rules_restored": restore_sink_rules(),
        "source_alerts": check_sources(now),
        "source_rate_alerts": check_source_rates(now),
        "source_silent_alerts": check_silent_sources(now),
        "sink_alerts": check_sinks(now),
        "protocol_mismatch_alerts": check_protocol_mismatches(now),
        "disk_alerts": int(check_disk()),
        "topology_pruned": topology.prune(now),
        "decoder_state_repairs": decoder_state.reconcile_quietly(),
    }
