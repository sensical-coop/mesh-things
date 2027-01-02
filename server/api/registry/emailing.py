import os
from datetime import datetime, timezone
from email.mime.image import MIMEImage
from functools import cache
from pathlib import Path
from urllib.parse import urlencode

import redis
import structlog
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string

from mesh_things import protocols

from . import email_health
from .alarm_text import when
from .models import Device, OperatorRequestStatus, Owner

log = structlog.get_logger()

ALARM_EMAIL_COOLDOWN_MIN_SECONDS = 0
ALARM_EMAIL_COOLDOWN_MAX_SECONDS = 30 * 24 * 3600  # 30 days

EMAIL_ASSETS = Path(__file__).parent / "email_assets"
# Shown by the HTML layout as `cid:<name>`.
LOGOS = ("mesh-things-logo", "snscl-logo")

# The plain-text form of the HTML layout's last line.
SIGNATURE = "--\nMesh Things is a project by Sensical SCCL in Barcelona.\nhttps://sensical.es\n"


@cache
def _logo_png(name: str) -> bytes:
    return (EMAIL_ASSETS / f"{name}.png").read_bytes()


class HtmlEmail(EmailMultiAlternatives):
    """An email with a signed plain-text body and, once `attach_html` adds it, an HTML part showing the logos."""

    def __init__(self, subject: str, body: str, *args, **kwargs):
        super().__init__(subject, f"{body.rstrip()}\n\n{SIGNATURE}", *args, **kwargs)

    def attach_html(self, html: str) -> None:
        """Add `html` as the HTML alternative, with the logos its layout shows."""
        self.attach_alternative(html, "text/html")
        # Sent inline rather than linked: Gmail and Outlook do not show SVG, and many clients
        # hold back remote images until the reader allows them.
        self.mixed_subtype = "related"
        for name in LOGOS:
            logo = MIMEImage(_logo_png(name), "png")
            logo.add_header("Content-ID", f"<{name}>")
            logo.add_header("Content-Disposition", "inline", filename=f"{name}.png")
            self.attach(logo)

    def message(self):
        message = super().message()
        # RFC 2387: a multipart/related names the type of its root part, here the text and HTML alternatives.
        if message.get_content_type() == "multipart/related":
            message.set_param("type", "multipart/alternative")
        return message



class EmailPaused(Exception):
    """A throttled email was not tried: the mail server is down, or its recipient reached the daily limit."""

    def __init__(self, until: float, reason: str = "while the mail server keeps failing"):
        super().__init__(f"Alarm emails are paused until {until:.0f} {reason}")
        self.until = until


def alarm_email_limits() -> tuple[int, int]:
    """How many alarm emails a recipient gets in 24 hours, and how many before only critical ones are sent."""
    limit = int(os.environ.get("REGISTRY__ALARM_EMAIL_MAX_PER_RECIPIENT_PER_DAY", 20))
    return limit, limit - limit // 4


def _limit_note(to_email: str) -> str | None:
    """What an alarm email says when it is the last one for a while, or None."""
    limit, before_critical = alarm_email_limits()
    if until := email_health.recipient_full_until(to_email, limit, adding=1):
        what = f"This is alarm email number {limit} in 24 hours, the most we send. We will not send you more until {_utc(until)}."
    elif until := email_health.recipient_full_until(to_email, before_critical, adding=1):
        what = f"You have received many alarm emails in 24 hours. Until {_utc(until)}, we will only email you about critical alarms."
    else:
        return None
    return f"{what} You can see every alarm in the console."


def _utc(timestamp: float) -> str:
    return when(datetime.fromtimestamp(timestamp, timezone.utc))


def default_alarm_email_cooldown_seconds() -> int:
    """Server-wide fallback cooldown, used when an owner hasn't set their own."""
    return int(os.environ.get("REGISTRY__ALARM_EMAIL_COOLDOWN_SECONDS", 3600))


def frontend_url(*segments) -> str:
    """A page of the frontend app, e.g. frontend_url("verify-email")."""
    parts = [settings.PUBLIC_FRONTEND_URL.rstrip("/")]
    parts += [str(segment).strip("/") for segment in segments if str(segment).strip("/")]
    return "/".join(parts)


def console_url(*segments) -> str:
    """A page in the frontend's console, e.g. console_url("meshes", mesh.id)."""
    return frontend_url(settings.FRONTEND_CONSOLE_PATH, *segments)


def send_templated_email(
    to_email: str,
    subject: str,
    template_name: str,
    context: dict,
    message_id: str | None = None,
    throttled: bool = False,
    urgent: bool = False,
) -> None:
    """Render registry/emails/<template_name>.txt and send it, with an HTML part when
    registry/emails/<template_name>.html exists, recording whether the mail server took it.

    Args:
        message_id: Message-ID header to send with. Defaults to a new one.
        throttled: Hold back while the mail server keeps failing, and count the email
            against its recipient's daily limit. Only for callers that keep what was not
            sent and try again later, as the alarm emails do. The one that reaches the
            limit says so, in place of the context's `note`.
        urgent: With `throttled`, use the part of the limit kept for critical alarms.

    Raises:
        EmailPaused: With `throttled`, the email was not tried.
    """
    if throttled:
        try:
            limit, before_critical = alarm_email_limits()
            paused = email_health.paused_until()
            full = email_health.recipient_full_until(to_email, limit if urgent else before_critical)
            if note := _limit_note(to_email):
                context = {**context, "note": note}
        except redis.RedisError as e:
            # Throttling guards the mail server; without Redis, sending is still worth a try.
            log.warning("Email throttling unavailable, sending anyway", template=template_name, error=str(e))
            paused = full = None
        if paused is not None:
            raise EmailPaused(paused)
        if full is not None:
            raise EmailPaused(full, f"for {to_email}, who reached the daily limit")
    # Names can hold line breaks, which a subject cannot.
    subject = " ".join(subject.split())
    context = {"subject": subject, **context}
    message = HtmlEmail(
        subject,
        render_to_string(f"registry/emails/{template_name}.txt", context),
        settings.DEFAULT_FROM_EMAIL,
        [to_email],
        headers={"Message-ID": message_id} if message_id else None,
    )
    try:
        html = render_to_string(f"registry/emails/{template_name}.html", context)
    except TemplateDoesNotExist:
        html = None
    if html:
        message.attach_html(html)
    try:
        message.send(fail_silently=False)
    except Exception as e:
        email_health.record_failed(template_name, e)
        raise
    try:
        email_health.record_sent(template_name)
        if throttled:
            email_health.record_recipient(to_email)
    except redis.RedisError as e:
        # The email went out, and callers would send it again if this were raised.
        log.warning("Sent email not recorded", template=template_name, error=str(e))


def send_verification_email(owner, token: str, next_path: str | None = None) -> None:
    """Email the owner a verification link, which sends them on to `next_path` once verified."""
    query = {"next": next_path, "token": token} if next_path else {"token": token}
    verify_link = f"{frontend_url('verify-email')}?{urlencode(query)}"
    send_templated_email(
        to_email=owner.email,
        subject="Verify your email - Mesh Things",
        template_name="verify_email",
        context={"name": owner.name, "verify_link": verify_link, "ttl_hours": settings.EMAIL_VERIFICATION_TTL_HOURS},
    )


def send_password_reset_email(owner, token: str) -> None:

    reset_link = f"{frontend_url('reset-password')}?token={token}"
    send_templated_email(
        to_email=owner.email,
        subject="Reset your password - Mesh Things",
        template_name="password_reset",
        context={"name": owner.name, "reset_link": reset_link, "ttl_hours": settings.PASSWORD_RESET_TTL_HOURS},
    )


def send_operator_request_email(operator_request) -> None:
    """Notify every active superuser with an email address of a new operator request."""
    requester = operator_request.owner
    recipients = Owner.objects.filter(is_superuser=True, is_active=True).exclude(email="")
    for superuser in recipients:
        send_templated_email(
            to_email=superuser.email,
            subject="Operator role requested - Mesh Things",
            template_name="operator_request_received",
            context={
                "name": superuser.name,
                "requester_name": requester.name,
                "requester_email": requester.email,
                "reason": operator_request.reason,
                "request_link": console_url("operator-requests", operator_request.id),
            },
        )


def send_plan_request_email(plan_request) -> None:
    """Notify every active superuser with an email address of a new plan request.

    A failure for one does not stop the others: it is logged, and the last one raised once
    all were tried.
    """
    requester = plan_request.owner
    failed = None
    for superuser in Owner.objects.filter(is_superuser=True, is_active=True).exclude(email=""):
        try:
            send_templated_email(
                to_email=superuser.email,
                subject=f"{plan_request.plan.name} plan requested - Mesh Things",
                template_name="plan_request_received",
                context={
                    "name": superuser.name,
                    "requester_name": requester.name,
                    "requester_email": requester.email,
                    "plan": plan_request.plan.name,
                    "reason": plan_request.reason,
                    "request_link": console_url("plan-requests", plan_request.id),
                },
            )
        except Exception as e:
            log.warning("plan_request_email_failed", to_owner_id=str(superuser.id), error=str(e))
            failed = e
    if failed is not None:
        raise failed


def _blocked_devices(owner) -> int:
    """Count the owner's devices that are not allowed, which no plan change allows for them."""
    return Device.objects.filter(mesh__owner=owner, is_allowed=False).count()


def send_plan_request_decided_email(plan_request) -> None:
    owner = plan_request.owner
    send_templated_email(
        to_email=owner.email,
        subject=f"{plan_request.plan.name} plan request {plan_request.status} - Mesh Things",
        template_name="plan_request_decided",
        context={
            "name": owner.name,
            "plan": plan_request.plan.name,
            "approved": plan_request.status == OperatorRequestStatus.APPROVED,
            "months": plan_request.months,
            "note": plan_request.decision_note,
            "blocked_devices": _blocked_devices(owner),
            "plan_link": console_url("plan"),
        },
    )


PLAN_CHANGE_SUBJECTS = {
    "granted": "You are now on the {plan} plan - Mesh Things",
    "started": "Your {plan} plan has started - Mesh Things",
    "revoked": "Your account is back on the Free plan - Mesh Things",
    "ended": "Your {ended_plan} plan has ended - Mesh Things",
}


def send_plan_changed_email(
    owner, plan, limits: dict, note: str, cause: str, deletion=None, enforced: bool = True, ends_at=None,
    ended_plan: str | None = None,
) -> None:
    """Tell an owner their account is now on `plan`.

    Args:
        limits: The account's limits on the plan, None for unlimited.
        cause: `granted` or `revoked` by a superuser, `started` by the owner from an approved
            request, or `ended` when the months of `ended_plan` ran out, which returns it to Free.
        deletion: The pending deletion of the readings the plan no longer keeps, if the move
            scheduled one.
        enforced: Whether the instance holds this account to its plan now; when not, the
            email says the limits apply once it does. A superuser is told it is never held to them.
        ends_at: When the plan ends and the account returns to Free; None while it has no end.
    """
    names = {"meshes": "Meshes", "active_devices": "Active devices", "sources": "Sources", "sinks": "Sinks"}
    details = [{"label": label, "value": "Unlimited" if limits[kind] is None else limits[kind]} for kind, label in names.items()]
    details.append({
        "label": "Readings kept",
        "value": f"{plan.retention_days} days" if plan.retention_days else "For as long as your terms are valid",
    })
    send_templated_email(
        to_email=owner.email,
        subject=PLAN_CHANGE_SUBJECTS[cause].format(plan=plan.name, ended_plan=ended_plan),
        template_name="plan_changed",
        context={
            "name": owner.name,
            "plan": plan.name,
            "cause": cause,
            "revoked": cause in ("revoked", "ended"),
            "ended_plan": ended_plan,
            "ends_on": ends_at.date().isoformat() if ends_at else None,
            "enforced": enforced,
            "exempt": owner.is_superuser,
            "details": details,
            "note": note,
            "retention_days": plan.retention_days,
            "deletion_date": deletion.delete_after.date().isoformat() if deletion else None,
            "blocked_devices": _blocked_devices(owner) if cause in ("granted", "started") else 0,
            "devices_link": console_url("devices"),
            "plan_link": console_url("plan"),
        },
    )


def send_plan_ending_email(owner, plan, ends_at, enforced: bool) -> None:
    """Tell an owner their plan ends soon, and their account returns to Free then.

    Args:
        enforced: Whether the instance holds this account to its plan, so Free's limits and
            retention will apply; otherwise the email only says when the plan ends.
    """
    send_templated_email(
        to_email=owner.email,
        subject=f"Your {plan.name} plan ends on {ends_at.date().isoformat()} - Mesh Things",
        template_name="plan_ending",
        context={
            "name": owner.name,
            "plan": plan.name,
            "ends_on": ends_at.date().isoformat(),
            "enforced": enforced,
            "requestable": plan.is_public,
            "plan_link": console_url("plan"),
        },
    )


def send_plan_device_limit_email(owner, mesh, device_id: int, limit: int) -> None:
    """Tell an owner a node was registered rejected because their plan has no room for it."""
    send_templated_email(
        to_email=owner.email,
        subject="A device was not added: your plan's device limit - Mesh Things",
        template_name="plan_device_limit",
        context={
            "name": owner.name,
            "mesh": str(mesh),
            "device_id": device_id,
            "limit": limit,
            "devices_link": console_url("devices"),
            "plan_link": console_url("plan"),
        },
    )


PLAN_LIMIT_OFFERS = {
    "meshes": ("You reached your mesh limit", "A new mesh could not be created on your account."),
    "active_devices": ("You reached your device limit", "A new device could not be added to your account."),
    "sources": ("You reached your source limit", "A new source could not be created on your account."),
    "sinks": ("You reached your sink limit", "A new sink could not be created on your account."),
}


def send_plan_limit_offer_email(owner, plan, kind: str, limit: int, limit_name: str) -> None:
    """Offer an owner a higher plan, the first time they reach a limit of their plan."""
    title, what_happened = PLAN_LIMIT_OFFERS[kind]
    send_templated_email(
        to_email=owner.email,
        subject=f"{title} - Mesh Things",
        template_name="plan_limit_offer",
        context={
            "name": owner.name,
            "title": title,
            "what_happened": what_happened,
            "plan": plan.name,
            "limit": limit,
            "limit_name": limit_name,
            "request_link": console_url("plan", "request"),
        },
    )


def send_operator_request_decided_email(operator_request) -> None:
    owner = operator_request.owner
    send_templated_email(
        to_email=owner.email,
        subject=f"Operator request {operator_request.status} - Mesh Things",
        template_name="operator_request_decided",
        context={
            "name": owner.name,
            "approved": operator_request.status == OperatorRequestStatus.APPROVED,
            "note": operator_request.decision_note,
            "sources_link": console_url("sources"),
        },
    )


def send_source_terms_renewal_email(source, acceptance) -> None:
    operator = source.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Renew the terms for your source - Mesh Things",
        template_name="source_terms_renewal",
        context={
            "name": operator.name,
            "source": str(source),
            "expires_at": acceptance.expires_at,
            "grace_days": settings.DATA_DELETION_GRACE_DAYS,
            "source_link": console_url("sources", source.id),
        },
    )


def send_source_terms_lapsed_email(source) -> None:
    operator = source.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Your source has been paused - Mesh Things",
        template_name="source_terms_lapsed",
        context={
            "name": operator.name,
            "source": str(source),
            "grace_days": settings.DATA_DELETION_GRACE_DAYS,
            "source_link": console_url("sources", source.id),
        },
    )


def send_sink_terms_renewal_email(sink, acceptance) -> None:
    operator = sink.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Renew the terms for your sink - Mesh Things",
        template_name="sink_terms_renewal",
        context={
            "name": operator.name,
            "sink": str(sink),
            "expires_at": acceptance.expires_at,
            "sink_link": console_url("sinks", sink.id),
        },
    )


def send_sink_terms_lapsed_email(sink) -> None:
    operator = sink.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Your sink has been paused - Mesh Things",
        template_name="sink_terms_lapsed",
        context={"name": operator.name, "sink": str(sink), "sink_link": console_url("sinks", sink.id)},
    )


def send_source_disconnected_email(source, status: str, since) -> None:
    operator = source.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Your source is not connected - Mesh Things",
        template_name="source_disconnected",
        context={
            "name": operator.name,
            "source": str(source),
            "server": source.server,
            "status": status,
            "since": since,
            "source_link": console_url("sources", source.id),
        },
    )


def _superusers_and_operator(source, operator_opted_in: bool) -> list:
    """Every active superuser, plus the source's operator when they opted in, once each."""
    recipients = {
        owner.email: owner for owner in Owner.objects.filter(is_superuser=True, is_active=True).exclude(email="")
    }
    operator = source.created_by
    if operator and operator.is_active and operator.email and operator_opted_in:
        recipients.setdefault(operator.email, operator)
    return list(recipients.values())


def send_source_busy_email(source, rate: float) -> None:
    """Tell every active superuser, and the source's operator if they opted in, that a source is busy."""
    operator = source.created_by
    for owner in _superusers_and_operator(source, bool(operator and operator.source_rate_alerts_enabled)):
        send_templated_email(
            to_email=owner.email,
            subject="A source is unusually busy - Mesh Things",
            template_name="source_busy",
            context={
                "name": owner.name,
                "source": str(source),
                "server": source.server,
                "topic": source.topic,
                "rate": f"{rate:.1f}",
                "threshold": settings.SOURCE_RATE_ALERT_MSGS_PER_S,
                "source_link": console_url("sources", source.id),
            },
        )


def send_source_silent_email(source, status: str, since) -> None:
    """Tell every active superuser, and the source's operator if they opted in, that a source has gone silent."""
    operator = source.created_by
    for owner in _superusers_and_operator(source, bool(operator and operator.status_alerts_enabled)):
        send_templated_email(
            to_email=owner.email,
            subject="A source has stopped receiving messages - Mesh Things",
            template_name="source_silent",
            context={
                "name": owner.name,
                "source": str(source),
                "server": source.server,
                "topic": source.topic,
                "status": status,
                "since": since,
                "source_link": console_url("sources", source.id),
            },
        )


def send_sink_unused_email(sink, since) -> None:
    operator = sink.created_by
    send_templated_email(
        to_email=operator.email,
        subject="Nobody is connected to your sink - Mesh Things",
        template_name="sink_unused",
        context={
            "name": operator.name,
            "sink": str(sink),
            "since": since,
            "max_offline_hours": settings.SINKS_MAX_OFFLINE_HOURS,
            "sink_link": console_url("sinks", sink.id),
        },
    )


def send_protocol_mismatch_email(mesh, devices: list) -> None:
    """Tell a mesh's owner which devices send readings the mesh's protocol version loses or misreads."""
    owner = mesh.owner
    ahead = [device for device in devices if device.protocol_ahead]
    behind = [device for device in devices if not device.protocol_ahead]
    needed = (
        protocols.newest(
            version
            for device in ahead
            for version in (device.observed_protocol, device.firmware_protocol)
            if protocols.is_newer(version, mesh.protocol)
        )
        if ahead
        else None
    )
    send_templated_email(
        to_email=owner.email,
        subject="Some devices do not match your mesh's protocol - Mesh Things",
        template_name="protocol_mismatch",
        context={
            "name": owner.name,
            "mesh": str(mesh),
            "protocol": mesh.protocol,
            "needed": needed,
            "unsupported": protocols.UNSUPPORTED,
            "ahead": [str(device) for device in ahead],
            "behind": [f"{device} (firmware {device.firmware_version})" for device in behind],
            "mesh_link": console_url("meshes", mesh.id),
        },
    )


def send_protocol_retiring_email(mesh, status: str) -> None:
    """Tell a mesh's owner that its protocol version is deprecated or past its sunset."""
    owner = mesh.owner
    standing = "past its sunset" if status == protocols.SUNSET else "deprecated"
    send_templated_email(
        to_email=owner.email,
        subject=f"Meshtastic protocol {mesh.protocol} is {standing} - Mesh Things",
        template_name="protocol_retiring",
        context={
            "name": owner.name,
            "mesh": str(mesh),
            "protocol": mesh.protocol,
            "status": status,
            "sunset": mesh.protocol_sunset,
            "suggested": protocols.DEFAULT,
            "mesh_link": console_url("meshes", mesh.id),
        },
    )


def send_mesh_terms_renewal_email(mesh, acceptance) -> None:
    owner = mesh.owner
    send_templated_email(
        to_email=owner.email,
        subject="Renew the terms for your mesh - Mesh Things",
        template_name="mesh_terms_renewal",
        context={
            "name": owner.name,
            "mesh": str(mesh),
            "expires_at": acceptance.expires_at,
            "grace_days": settings.DATA_DELETION_GRACE_DAYS,
            "mesh_link": console_url("meshes", mesh.id),
        },
    )


def send_mesh_terms_lapsed_email(mesh) -> None:
    owner = mesh.owner
    send_templated_email(
        to_email=owner.email,
        subject="Your mesh has stopped storing data - Mesh Things",
        template_name="mesh_terms_lapsed",
        context={
            "name": owner.name,
            "mesh": str(mesh),
            "grace_days": settings.DATA_DELETION_GRACE_DAYS,
            "mesh_link": console_url("meshes", mesh.id),
        },
    )


def send_disk_space_email(percent: float, free_bytes: int) -> None:
    """Warn every active superuser with an email address that the disk is nearly full."""
    recipients = Owner.objects.filter(is_superuser=True, is_active=True).exclude(email="")
    for superuser in recipients:
        send_templated_email(
            to_email=superuser.email,
            subject=f"Disk {percent:.0f}% full - Mesh Things",
            template_name="disk_space",
            context={
                "name": superuser.name,
                "percent": round(percent),
                "free_gb": round(free_bytes / 1e9, 1),
                "threshold": settings.DISK_ALERT_PERCENT,
                "instance": getattr(settings, "PUBLIC_FRONTEND_URL", "") or "this instance",
            },
        )
