"""Data-quality checks on each reading: flat_value and range, per (mesh_id, device_id, channel).

  - flat_value  - the channel has reported one value for as long as the rule says
  - range       - several readings in a row fell outside the rule's limits

A channel can have several rules, each followed on its own. A condition raises one alarm when it starts, then at most one per
PATTERN_DETECTION__ALARM_REPEAT_HOURS while it holds, by the readings' own time.
Those later ones are marked `repeat`, which registry does not email on its own.

The rules come from the registry over mesh.quality_config.v1, only the enabled ones.

Alarms carry the reading's own time, so a replayed reading rewrites the alarm already
stored for it. Each alarm is held briefly before it is sent: if its channel turns out to
be arriving at a rate no device reports at, the history is being replayed and the alarm
is marked `replay`, which registry never emails.

Each channel's state is one JSON-serialisable dict, so the consumer can keep it in Redis.
"""
import datetime
import os

from mesh_things import channels, detectors, timestamps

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
        # Rule id -> its readings out of range in a row, when it last raised, when its condition
        # last held and cleared, and the settings all that was followed under.
        "rules": {},
        "arrivals": [],
        "pending": [],
        "release_at": None,
        # "<topic>:<partition>" -> the last offset applied to this state, set by the consumer.
        "offsets": {},
    }


def _span(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h" if seconds >= 3600 else f"{seconds / 60:.0f}min"


def _beyond(valid_min: float | None, valid_max: float | None) -> str:
    if valid_min is None:
        return f"above {valid_max:.10g}"
    if valid_max is None:
        return f"below {valid_min:.10g}"
    return f"outside {valid_min:.10g} to {valid_max:.10g}"


class PatternDetector:
    """Runs the checks on one channel's readings, holding each alarm until its release.

    `config` maps the quality config keys the registry publishes to their events:
      "<measurement>.<field>"            -> variant defaults (default_reading_interval_seconds)
      "<mesh_id>:<device_id>"            -> device intervals (reading_interval_seconds)
      "<mesh_id>:<device_id>:<channel>"  -> the channel's alarm rules, most severe first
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
        channel_config = self.config.get(f"{mesh_id}:{device_id}:{channel}") or {}
        reading_time = obs.get("time") or now_ms / 1000
        flat = state["flat"] = detectors.track_flat(state["flat"], value, reading_time)

        alarms, entries = [], {}
        # Rebuilt from the current rules, so a deleted or paused one is forgotten.
        for rule in channel_config.get("rules", []):
            settings = [rule.get("valid_min"), rule.get("valid_max"), rule.get("duration_seconds")]
            entry = state["rules"].get(rule["id"])
            if entry is None or entry["settings"] != settings:
                entry = {"streak": 0, "last_raised": None, "condition": None, "settings": settings}
            entries[rule["id"]] = entry
            if rule["detector"] == detectors.FLAT_VALUE:
                if reading_time < flat["last"]:
                    # An older reading is not part of the stretch, so it cannot raise its alarm.
                    continue
                holds = detectors.flat_value_triggered(flat, rule["duration_seconds"])
                message = f"Value flat at {value} for {_span(flat['last'] - flat['since'])} ({flat['count']} readings)"
            else:
                valid_min, valid_max = rule["valid_min"], rule["valid_max"]
                outside = detectors.range_check_triggered(value, valid_min, valid_max)
                entry["streak"] = entry["streak"] + 1 if outside else 0
                holds = entry["streak"] >= detectors.range_readings_for(interval)
                message = f"{entry['streak']} readings in a row {_beyond(valid_min, valid_max)}, latest {value:.10g}"
            alarms += self._raise(entry, rule, holds, reading_time, obs, message)
        state["rules"] = entries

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
    def _raise(entry: dict, rule: dict, holds: bool, reading_time: float, obs: dict, message: str) -> list[dict]:
        """The alarm for a condition holding at `reading_time`, unless one was raised within the repeat interval."""
        entry["condition"], repeat = detectors.track_condition(
            entry["condition"], holds, reading_time, ALARM_REPEAT_SECONDS
        )
        if not holds or not detectors.alarm_due(entry["last_raised"], reading_time, ALARM_REPEAT_SECONDS):
            return []
        entry["last_raised"] = float(reading_time)
        alarm = {
            "mesh_id": obs["mesh_id"],
            "device_id": obs["device_id"],
            "channel": obs["channel"],
            "detector": rule["detector"],
            "rule_id": rule["id"],
            "severity": rule["severity"],
            "source": SOURCE_STREAM,
            "value": obs["value"],
            "message": message,
            "triggered_at": datetime.datetime.fromtimestamp(reading_time, datetime.timezone.utc).isoformat(),
        }
        if repeat:
            alarm["repeat"] = True
        return [alarm]
