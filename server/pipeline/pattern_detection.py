"""Data-quality checks on each reading: flat_value and range, per (mesh_id, device_id, channel).

  - flat_value  - the channel has reported one value for a configured span of time
  - range       - several readings in a row fell outside the device's configured range

A condition raises one alarm when it starts, then at most one per
PATTERN_DETECTION__ALARM_REPEAT_HOURS while it holds, by the readings' own time.
Those later ones are marked `repeat`, which registry does not email on its own.

Config comes from the registry over mesh.quality_config.v1. flat_value's default
enabled/disabled state comes from the catalog (TelemetryVariantMeasurement); range has
no catalog default, its bounds only ever come from a device's own Measurement row.

Alarms carry the reading's own time, so a replayed reading rewrites the alarm already
stored for it. Each alarm is held briefly before it is sent: if its channel turns out to
be arriving at a rate no device reports at, the history is being replayed and the alarm
is marked `replay`, which registry never emails.

Each channel's state is one JSON-serialisable dict, so the consumer can keep it in Redis.
"""
import datetime
import os

from mesh_things import channels, detectors, timestamps

FLAT_VALUE_HOURS = float(os.environ.get("PATTERN_DETECTION__FLAT_VALUE_HOURS", "12"))
ALARM_REPEAT_SECONDS = float(os.environ.get("PATTERN_DETECTION__ALARM_REPEAT_HOURS", "1")) * 3600
SOURCE_STREAM = "stream"


def observations_from_event(event: dict) -> list[dict]:
    """One observation per numeric channel of a decoded or derived event.

    mesh_id travels with every observation because device_id alone is only unique among
    currently allowed devices.
    """
    if event.get("backfill"):
        # Recomputed history: alarming on it now would report long-past faults as new.
        return []
    try:
        reading_time, _ = timestamps.resolve_timestamp(event)
    except KeyError:
        reading_time = None
    return [
        {
            "mesh_id": event.get("mesh_id"),
            "device_id": event.get("node_id"),
            "channel": channel,
            "value": value,
            "time": reading_time,
        }
        for channel, value in channels.channels_in(event.get("payload_kind"), event.get("payload") or {})
    ]


def channel_key(obs: dict) -> str:
    """The finest grain these checks act on."""
    return f"{obs['mesh_id']}:{obs['device_id']}:{obs['channel']}"


def new_state() -> dict:
    return {
        "flat": None,
        "range_streak": 0,
        # Detector -> reading time of its last alarm.
        "last_raised": {},
        # Detector -> when its condition last held and last cleared.
        "conditions": {},
        "arrivals": [],
        "pending": [],
        "release_at": None,
        # "<topic>:<partition>" -> the last offset applied to this state, set by the consumer.
        "offsets": {},
    }


class PatternDetector:
    """Runs the checks on one channel's readings, holding each alarm until its release.

    `config` maps the quality config keys the registry publishes to their events:
      "<measurement>.<field>"            -> variant defaults (default_reading_interval_seconds, default_enabled_detectors)
      "<mesh_id>:<device_id>"            -> device intervals (reading_interval_seconds)
      "<mesh_id>:<device_id>:<channel>"  -> the device's own override (enabled_detectors, valid_min, valid_max)
    """

    def __init__(self, config: dict):
        self.config = config

    def observe(self, obs: dict, state: dict, now_ms: int) -> list[dict]:
        """Check one reading, updating `state`. Returns the alarms to send now.

        Alarms are held in `state["pending"]` until `state["release_at"]`. A replay burst
        sends them at once, marked `replay`.
        """
        value = obs.get("value")
        if value is None:
            return []
        mesh_id, device_id, channel = obs["mesh_id"], obs["device_id"], obs["channel"]
        state["arrivals"], replay = detectors.track_arrival(state["arrivals"], now_ms / 1000)

        variant = self.config.get(channel) or {}
        intervals = self.config.get(f"{mesh_id}:{device_id}") or {}
        # A device's own reading interval overrides the variant default.
        interval = intervals.get("reading_interval_seconds") or variant.get("default_reading_interval_seconds")
        # No override entry is the common case, not a miss: it means "inherit".
        override = self.config.get(f"{mesh_id}:{device_id}:{channel}") or {}
        enabled = detectors.enabled_detectors_for(
            override.get("enabled_detectors") if override else None,
            variant.get("default_enabled_detectors") if variant else None,
        )
        reading_time = obs.get("time") or now_ms / 1000

        alarms = []
        flat = detectors.track_flat(state["flat"], value, reading_time)
        state["flat"] = flat
        # An older reading is not part of the stretch, so it cannot raise its alarm.
        if detectors.FLAT_VALUE in enabled and reading_time >= flat["last"]:
            hours = (flat["last"] - flat["since"]) / 3600
            alarms += self._raise(
                state, detectors.FLAT_VALUE, detectors.flat_value_triggered(flat, hours=FLAT_VALUE_HOURS),
                reading_time, obs, f"Value flat at {value} for {hours:.1f}h ({flat['count']} readings)",
            )

        valid_min, valid_max = override.get("valid_min"), override.get("valid_max")
        out_of_range = detectors.range_check_triggered(value, valid_min, valid_max)
        state["range_streak"] = state["range_streak"] + 1 if out_of_range else 0
        if detectors.RANGE in enabled:
            streak = state["range_streak"]
            alarms += self._raise(
                state, detectors.RANGE, streak >= detectors.range_readings_for(interval),
                reading_time, obs,
                f"{streak} readings in a row outside the configured range [{valid_min}, {valid_max}], latest {value}",
            )

        if replay:
            return self.release(state, replay=True, extra=alarms)
        if alarms:
            if state["release_at"] is None:
                state["release_at"] = now_ms + int(detectors.REPLAY_HOLD_SECONDS * 1000)
            state["pending"] += alarms
        return []

    @staticmethod
    def release(state: dict, replay: bool = False, extra: list | None = None) -> list[dict]:
        """The held alarms and `extra`, marked as a replay when one was detected, clearing the hold."""
        alarms = [dict(alarm, replay=True) if replay else alarm for alarm in state["pending"] + list(extra or [])]
        state["pending"], state["release_at"] = [], None
        return alarms

    @staticmethod
    def _raise(state: dict, detector: str, holds: bool, reading_time: float, obs: dict, message: str) -> list[dict]:
        """The alarm for a condition holding at `reading_time`, unless one was raised within the repeat interval."""
        condition, repeat = detectors.track_condition(
            state["conditions"].get(detector), holds, reading_time, ALARM_REPEAT_SECONDS
        )
        state["conditions"][detector] = condition
        if not holds or not detectors.alarm_due(state["last_raised"].get(detector), reading_time, ALARM_REPEAT_SECONDS):
            return []
        state["last_raised"][detector] = float(reading_time)
        alarm = {
            "mesh_id": obs["mesh_id"],
            "device_id": obs["device_id"],
            "channel": obs["channel"],
            "detector": detector,
            "source": SOURCE_STREAM,
            "value": obs["value"],
            "message": message,
            "triggered_at": datetime.datetime.fromtimestamp(reading_time, datetime.timezone.utc).isoformat(),
        }
        if repeat:
            alarm["repeat"] = True
        return [alarm]
