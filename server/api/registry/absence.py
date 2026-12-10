"""Alarms for devices that stop publishing telemetry.

A device with absence detection on, and a publish or reading interval, alarms once it has
sent no telemetry for MISSED_INTERVALS of its interval (at least a minute). It alarms once
per silence, and again only after it has published. A silence that begins within
REPEAT_FACTOR silence limits of the previous alarm is held until that much has passed.
"""
import datetime
import os
from dataclasses import dataclass

from mesh_things import detectors

# Number of publish intervals of silence before alarming.
MISSED_INTERVALS = float(os.environ.get("ABSENCE_DETECTION__MISSED_INTERVALS", "3"))
MIN_SILENCE_SECONDS = 60
REPEAT_FACTOR = float(os.environ.get("ABSENCE_DETECTION__REPEAT_FACTOR", "3"))
SOURCE_STREAM = "stream"


def silence_ms(interval_seconds: float) -> int:
    return int(max(MIN_SILENCE_SECONDS, interval_seconds * MISSED_INTERVALS) * 1000)


@dataclass
class Watched:
    """A device with absence detection on, and when it last sent telemetry (epoch ms)."""

    mesh_id: str
    device_id: int
    interval_seconds: float
    last_seen_ms: int | None

    @property
    def key(self) -> str:
        return f"{self.mesh_id}:{self.device_id}"


def due_alarms(devices: list[Watched], now_ms: int, started_ms: int, memory: dict) -> list[dict]:
    """The alarms due at `now_ms`, recording each in `memory`.

    `memory` maps a device's key to {"last_alarm": ms, "alarmed_for": last_seen_ms}, so a
    silence alarms once and repeats are held. A silence is only judged once the process has
    run for one silence limit, so telemetry delayed by a restart can arrive first.
    """
    alarms = []
    for device in devices:
        if device.last_seen_ms is None:
            continue
        limit = silence_ms(device.interval_seconds)
        if now_ms - device.last_seen_ms < limit or now_ms - started_ms < limit:
            continue
        previous = memory.get(device.key, {})
        if previous.get("alarmed_for") == device.last_seen_ms:
            continue
        if not detectors.alarm_due(previous.get("last_alarm"), now_ms, limit * REPEAT_FACTOR):
            continue
        memory[device.key] = {"last_alarm": now_ms, "alarmed_for": device.last_seen_ms}
        alarms.append(_alarm(device, now_ms))
    return alarms


def silences(devices: list[Watched], now_ms: int) -> dict:
    """Mark every current silence as already alarmed, without alarming.

    Used the first time detection runs, so devices silent since long before do not all
    alarm at once.
    """
    return {
        device.key: {"last_alarm": None, "alarmed_for": device.last_seen_ms}
        for device in devices
        if device.last_seen_ms is not None and now_ms - device.last_seen_ms >= silence_ms(device.interval_seconds)
    }


def _alarm(device: Watched, now_ms: int) -> dict:
    silent_for = int((now_ms - device.last_seen_ms) / 1000)
    return {
        "mesh_id": device.mesh_id,
        "device_id": device.device_id,
        # Device-wide, not channel-specific.
        "channel": None,
        "detector": "absence",
        "source": SOURCE_STREAM,
        "value": silent_for,
        "message": (
            f"No telemetry received for {silent_for}s "
            f"(limit {MISSED_INTERVALS:g}x the {device.interval_seconds:g}s publish interval). "
            "Note this is a publishing fault, not necessarily a reading fault - "
            "a batching device may still deliver this window later."
        ),
        "triggered_at": datetime.datetime.fromtimestamp(now_ms / 1000, datetime.timezone.utc).isoformat(),
    }
