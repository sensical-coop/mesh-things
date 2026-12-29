"""Alarms for devices that stop publishing telemetry.

An `absence` rule alarms once its device has sent no telemetry for the rule's duration. It
alarms once per silence, and again only after the device has published. A silence that
begins within REPEAT_FACTOR durations of the previous alarm, a day at most, is held until
that much has passed.
"""
import datetime
import os
from dataclasses import dataclass

from mesh_things import detectors

REPEAT_FACTOR = float(os.environ.get("ABSENCE_DETECTION__REPEAT_FACTOR", "3"))
SOURCE_STREAM = "stream"


# After a restart, a rule waits its duration before judging, so telemetry the restart delayed
# can arrive first. An hour is enough for that, or one interval on a slower device.
MIN_GRACE_SECONDS = 3600
MAX_HOLD_SECONDS = 24 * 3600


@dataclass
class Watched:
    """An `absence` rule, and when its device last sent telemetry (epoch ms)."""

    rule_id: str
    severity: str
    mesh_id: str
    device_id: int
    limit_seconds: int
    last_seen_ms: int | None
    interval_seconds: int | None = None

    @property
    def key(self) -> str:
        """The device's, which its other `absence` rules share."""
        return f"{self.mesh_id}:{self.device_id}"


def due_alarms(rules: list[Watched], now_ms: int, started_ms: int, memory: dict) -> list[dict]:
    """The alarms due at `now_ms`, recording each in `memory`.

    `memory` maps a rule's id to {"last_alarm": ms, "alarmed_for": last_seen_ms}, so a
    silence alarms once and repeats are held.
    """
    alarms = []
    for rule in rules:
        if rule.last_seen_ms is None:
            continue
        limit = rule.limit_seconds
        grace = min(limit, max(MIN_GRACE_SECONDS, rule.interval_seconds or 0))
        if now_ms - rule.last_seen_ms < limit * 1000 or now_ms - started_ms < grace * 1000:
            continue
        previous = memory.get(rule.rule_id, {})
        if previous.get("alarmed_for") == rule.last_seen_ms:
            continue
        hold = min(limit * REPEAT_FACTOR, MAX_HOLD_SECONDS)
        if not detectors.alarm_due(previous.get("last_alarm"), now_ms, hold * 1000):
            continue
        memory[rule.rule_id] = {"last_alarm": now_ms, "alarmed_for": rule.last_seen_ms}
        alarms.append(_alarm(rule, now_ms))
    return alarms


def silences(rules: list[Watched], now_ms: int) -> dict:
    """Mark every current silence as already alarmed, without alarming.

    Used the first time detection runs, so devices silent since long before do not all
    alarm at once.
    """
    return {
        rule.rule_id: {"last_alarm": None, "alarmed_for": rule.last_seen_ms}
        for rule in rules
        if rule.last_seen_ms is not None and now_ms - rule.last_seen_ms >= rule.limit_seconds * 1000
    }


def _alarm(rule: Watched, now_ms: int) -> dict:
    silent_for = int((now_ms - rule.last_seen_ms) / 1000)
    return {
        "mesh_id": rule.mesh_id,
        "device_id": rule.device_id,
        # Device-wide, not channel-specific.
        "channel": None,
        "detector": detectors.ABSENCE,
        "rule_id": rule.rule_id,
        "severity": rule.severity,
        "source": SOURCE_STREAM,
        "value": silent_for,
        "message": (
            f"No telemetry received for {silent_for}s (limit {rule.limit_seconds}s). "
            "Note this is a publishing fault, not necessarily a reading fault - "
            "a batching device may still deliver this window later."
        ),
        "triggered_at": datetime.datetime.fromtimestamp(now_ms / 1000, datetime.timezone.utc).isoformat(),
    }
