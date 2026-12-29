"""How an alarm reads in an email: its title, and one sentence with the reading, the limit and the time."""
import re
from datetime import datetime, timedelta, timezone

from mesh_things.detectors import ABSENCE, COMPLETENESS, FLAT_VALUE, RANGE
from registry.models import AlarmRule

# Catalogue spellings in ASCII, by token, as the console shows them.
UNIT_TOKENS = {
    "deg": "°", "degC": "°C", "um": "µm", "ug": "µg", "uR": "µR", "MOhm": "MΩ", "m2": "m²", "m3": "m³",
}
# These read better as a bare number.
UNITLESS = {"count", "ratio", "pH", "1/100"}


def alarm_title(rule: AlarmRule, value: float | None = None, at: str | None = None) -> str:
    """The alarm's name, or what happened when it has none, for an alarm triggered at `at`."""
    if rule.name:
        return rule.name
    if rule.detector == ABSENCE:
        return f"No readings for {duration(value or rule.duration_seconds)}"
    channel = _channel_name(rule)
    if rule.detector == RANGE:
        side, limit = _crossed(rule, value, at)
        return f"{channel} {side} {_amount(rule, limit)}" if side else f"{channel} outside its limits"
    if rule.detector == FLAT_VALUE:
        return f"{channel} stuck" if value is None else f"{channel} stuck at {_amount(rule, value)}"
    return f"Missing {_mid_sentence(channel)} readings"


def alarm_sentence(
    rule: AlarmRule, value: float | None, at: str | None, *,
    window_seconds: int | None = None, dated: bool = True, still: bool = False,
) -> str:
    """What happened, in one or two sentences.

    Args:
        value: The event's value: the reading, the seconds of silence, or the share of readings that arrived.
        at: When the alarm was triggered, as an ISO time.
        window_seconds: The time a share of readings was measured over.
        dated: Include that time, for an email that does not show it elsewhere.
        still: The condition was reported before and has not ended.
    """
    if rule.detector == ABSENCE:
        # In a summary the device may be back already.
        said = "We have not received any readings" if dated else "No readings arrived"
        silent = value or rule.duration_seconds
        moment = _time(at)
        since = f", since {when(moment - timedelta(seconds=silent))}" if moment else ""
        return f"{said} for {duration(silent)}{since}."

    channel = _mid_sentence(_channel_name(rule))
    moment = when(_time(at)) if dated else None
    if rule.detector == COMPLETENESS:
        # Checked every so often, so this is not when the readings went missing.
        noticed = f" We noticed on {moment}." if moment else ""
        if value is None:
            return f"Some {channel} readings are missing.{noticed}"
        # A low share of the readings, or the seconds one gap lasted.
        if value <= 1:
            window = f" in the last {duration(window_seconds)}" if window_seconds else ""
            return f"Only {value * 100:.0f} % of the {channel} readings expected{window} arrived.{noticed}"
        return f"No {channel} readings arrived for {duration(value)}.{noticed}"

    if value is None:
        return f"The {channel} set off this alarm{f' on {moment}' if moment else ''}."
    reading = _amount(rule, value)
    if rule.detector == FLAT_VALUE:
        until = f", until {moment}" if moment else ""
        lasted = "" if _changed_since(rule, at) else f" for at least {duration(rule.duration_seconds)}"
        return f"The {channel} stayed at exactly {reading}{lasted}{until}."
    side, limit = _crossed(rule, value, at)
    boundary = _amount(rule, limit) if side else ""
    if side and reading == boundary:
        reading, boundary = _amount(rule, value, digits=9), _amount(rule, limit, digits=9)
    verb = "was still" if still else {"above": "reached", "below": "fell to"}.get(side, "was")
    sentence = f"The {channel} {verb} {reading}{f' on {moment}' if moment else ''}."
    return f"{sentence} Your limit is {boundary}." if side else sentence


def duration(seconds: float) -> str:
    """`15 minutes`, `5 hours and 56 minutes`, `3 days`: the two largest units, rounded down."""
    minutes = max(1, int(seconds) // 60)
    if minutes < 48 * 60:
        parts = [(minutes // 60, "hour"), (minutes % 60, "minute")]
    else:
        parts = [(minutes // 1440, "day"), (minutes % 1440 // 60, "hour")]
    return " and ".join(f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in parts if n)


def when(value: datetime | str | None) -> str | None:
    """`28 December at 10:21 UTC`, or None for a time that cannot be read."""
    moment = _time(value)
    return f"{moment:%-d %B} at {moment:%H:%M} UTC" if moment else None


def when_between(first: str | None, last: str | None) -> str | None:
    """The time of one alarm, or the first and the last time of one that was triggered again."""
    start, end = _time(first), _time(last)
    if start is None or end is None or when(start) == when(end):
        return when(end or start)
    if start.date() == end.date():
        return f"{start:%-d %B}, from {start:%H:%M} to {end:%H:%M} UTC"
    return f"{start:%-d %B} at {start:%H:%M} to {when(end)}"


def _time(value: datetime | str | None) -> datetime | None:
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment.astimezone(timezone.utc)


def _changed_since(rule: AlarmRule, at: str | None) -> bool:
    """Whether the rule was edited after the alarm, so its settings may not be the ones that raised it."""
    raised = _time(at)
    return bool(raised and rule.updated_at and rule.updated_at > raised)


def _crossed(rule: AlarmRule, value: float | None, at: str | None) -> tuple[str | None, float | None]:
    """The limit a reading was past, as (`above` or `below`, the limit), or (None, None) when it is not known."""
    if _changed_since(rule, at):
        return None, None
    if value is not None and rule.valid_max is not None and value > rule.valid_max:
        return "above", rule.valid_max
    if value is not None and rule.valid_min is not None and value < rule.valid_min:
        return "below", rule.valid_min
    return None, None


def _channel_name(rule: AlarmRule) -> str:
    kind = rule.measurement.measurement_type
    return kind.display_name or kind.field_name.replace("_", " ").capitalize()


def _mid_sentence(name: str) -> str:
    """The name without its capital, unless it is an abbreviation such as PM2.5 or SpO2."""
    word = name.split(" ")[0]
    return name[:1].lower() + name[1:] if word[1:].islower() else name


def _amount(rule: AlarmRule, value: float, digits: int = 6) -> str:
    # Six digits hide the noise of 32-bit readings (42.79999923706055), and nine tell any two of them apart.
    number = f"{value:.0f}" if abs(value) >= 10 ** (digits - 1) else f"{value:.{digits}g}"
    unit = rule.measurement.measurement_type.native_unit
    if not unit or unit in UNITLESS:
        return number
    symbol = re.sub(r"[A-Za-z0-9]+", lambda token: UNIT_TOKENS.get(token[0], token[0]), unit)
    return f"{number}{'' if symbol == '°' else ' '}{symbol}"
